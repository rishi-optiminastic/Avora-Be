"""The agent loop: one run, from claim to report.

The plan's pseudocode, made real. One run is one task attempt, for one
employee. The shape:

    check the stop conditions
    call the model with the tools and the saved messages
    no tool calls -> verify, then finish
    for each tool call:
        classify it in code (never the model)
        deny    -> hand the refusal back and let it choose again
        approve -> save a pending approval, pause the run, stop here
        auto    -> run it, prove it landed, record the step
    append every result in one message, save, continue

Four things are load-bearing and easy to get wrong.

**Nothing is held in memory between pauses.** The conversation is written
encrypted at every pause, so resuming after an approval reads from the
database. A process dying mid-run loses nothing but time.

**Writes run one at a time, in order; reads may go together.** The plan says
so, and the reason is ordering: two writes dispatched concurrently can land
in either order, and the second may depend on the first.

**A refusal is not a dead end, but it is not free either.** The model is told
why and may choose differently. Two refusals in a row ends the run - without
that cap a denied agent spends sixty steps looking for another door.

**A run cannot claim what it cannot prove.** Before `finish` is honoured,
every write's post-condition is re-checked; an unverifiable change ends the
run in `needs_review`, not `succeeded`.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.agent_context import AssembledContext
from app.core.agent_crypto import decrypt_messages, encrypt_messages
from app.core.agent_policy import (
    RoutinePolicy,
    ToolCall,
    Verdict,
    action_hash,
    classify,
    step_key_for,
)
from app.core.agent_results import (
    Failure,
    RunBudget,
    Scratchpad,
    ToolResult,
    as_text,
    budget_note,
    render,
)
from app.core.agent_tools import ToolKind
from app.core.agent_verify import Goal, Verification, ending_for, verify
from app.core.config import Settings
from app.models.agent_run import (
    AgentApproval,
    AgentRun,
    AgentSettings,
    AgentStep,
    ApprovalDecision,
    RunStatus,
)
from app.repositories.agent_run import AgentRunRepository
from app.services.agent_browser import BrowserUnavailable
from app.services.agent_budget import AgentBudget, estimate_cost
from app.services.agent_model import ModelClient, ModelError, ModelTurn, ToolInvocation
from app.services.agent_progress import LiveStep, board
from app.services.agent_tool_runtime import AgentToolRuntime

#: Consecutive refusals before the run is ended. One is a mistake the model
#: can learn from; two in a row means it is hunting for a way round.
MAX_CONSECUTIVE_REFUSALS = 2

#: Tools the loop answers itself. They change the run, not the world, so the
#: tool runtime never sees them.
_CONTROL_TOOLS = frozenset({"update_plan", "scratchpad_write", "ask_employee", "finish"})

#: Run states that mean "parked, waiting on someone or something else".
_WAITING = frozenset(
    {RunStatus.WAITING_APPROVAL, RunStatus.WAITING_INPUT, RunStatus.WAITING_BROWSER}
)


@dataclass
class RunState:
    """Everything a turn needs that is not in the database yet."""

    plan: tuple[str, ...] = ()
    scratchpad: Scratchpad = field(default_factory=Scratchpad)
    goals: list[Goal] = field(default_factory=list)
    wrote_anything: bool = False
    consecutive_refusals: int = 0


@dataclass(frozen=True)
class _ControlVerdict:
    """A control tool's "verdict": it never reaches the policy engine because
    it touches the run, not the world."""

    reason: str
    verdict: Verdict = Verdict.AUTO
    kind: ToolKind = ToolKind.REVERSIBLE


@dataclass(frozen=True)
class _ApprovedVerdict:
    """The decision shape `_step` expects, for a step a person allowed rather
    than one the policy engine waved through."""

    reason: str
    verdict: Verdict = Verdict.APPROVE
    kind: ToolKind = ToolKind.IRREVERSIBLE


@dataclass
class LoopOutcome:
    status: RunStatus
    report: str | None = None
    reason: str | None = None


class AgentLoopService:
    def __init__(
        self,
        runs: AgentRunRepository,
        runtime: AgentToolRuntime,
        model: ModelClient,
        settings: Settings,
        *,
        budget: AgentBudget | None = None,
    ) -> None:
        self._budget = budget
        self._runs = runs
        self._runtime = runtime
        self._model = model
        self._settings = settings

    # --- the loop ------------------------------------------------------------ #
    async def drive(
        self,
        run: AgentRun,
        context: AssembledContext,
        *,
        tools: Sequence[Mapping[str, Any]],
        routine: RoutinePolicy | None = None,
        state: RunState | None = None,
        now: datetime | None = None,
    ) -> LoopOutcome:
        """Run until it finishes, pauses, or is stopped."""
        config = await self._runs.settings()
        live = state or RunState()
        rules = routine or RoutinePolicy()
        started = now or datetime.now(UTC)
        messages = decrypt_messages(self._settings, run.messages_encrypted) or [
            {"role": "user", "content": self._opening(run, context)}
        ]

        while True:
            stop = await self._should_stop(run, config, started=started)
            if stop:
                return await self._end(run, stop)

            messages.append({"role": "system", "content": self._budget_line(run, config, started)})
            try:
                turn = await self._model.complete(
                    system=context.system,
                    messages=messages,
                    tools=tools,
                    max_tokens=2_048,
                )
            except ModelError as exc:
                return await self._end(run, LoopOutcome(RunStatus.FAILED, reason=str(exc)))

            self._record_usage(run, turn)
            messages.append(self._assistant_message(turn))

            if not turn.tool_calls:
                # No tools asked for means it has said its piece. Treat it as
                # a finish so the verification gate still applies.
                return await self._finish(run, live, turn.text or "Done.", messages)

            paused, results = await self._handle_calls(run, turn, live, rules, config)
            if results:
                messages.extend(results)
            await self._save(run, messages)
            if paused is not None:
                # A waiting outcome has to be written down; anything else has
                # already ended itself on the way out of `_handle_calls`.
                return await self._pause(run, paused) if paused.status in _WAITING else paused
            if live.consecutive_refusals >= MAX_CONSECUTIVE_REFUSALS:
                return await self._end(
                    run,
                    LoopOutcome(
                        RunStatus.FAILED,
                        reason=(
                            "Stopped after two refused actions in a row. "
                            "The agent could not reach the goal within what it is allowed to do."
                        ),
                    ),
                )

    async def _handle_calls(
        self,
        run: AgentRun,
        turn: ModelTurn,
        live: RunState,
        rules: RoutinePolicy,
        config: AgentSettings,
    ) -> tuple[LoopOutcome | None, list[dict[str, Any]]]:
        """Classify and run one turn's tool calls, in order.

        Sequential on purpose. The plan allows reads to go together, but a
        write must not race another write, and interleaving the two is how a
        comment lands on a task that a later call has already closed.
        """
        results: list[dict[str, Any]] = []
        for index, invocation in enumerate(turn.tool_calls):
            remaining = turn.tool_calls[index + 1 :]
            if invocation.tool in _CONTROL_TOOLS:
                outcome, message = await self._control(run, invocation, live, turn)
                # `update_plan` is meant to be WATCHED - the plan says the
                # employee sees what the agent is about to do - so leaving
                # these out of the trail hides the one thing it is for. Record
                # what the tool actually said rather than a bare ok: a trail
                # that reads `{"ok": true}` for a question, a plan and a
                # finish alike carries none of what it exists to carry.
                await self._step(
                    run,
                    invocation,
                    _ControlVerdict(f"{invocation.tool} steers the run."),
                    ToolResult.success(str(message.get("content", "")) or "Ran."),
                    intent=turn.text,
                )
                results.append(message)
                if outcome is not None:
                    results.extend(self._not_run(remaining))
                    return outcome, results
                continue

            call = ToolCall(
                tool=invocation.tool,
                arguments=invocation.arguments,
                step_key=step_key_for(invocation.tool, invocation.arguments),
            )
            # The page the browser is ACTUALLY on, not where the run meant to
            # be: a redirect must not be invisible to the policy engine.
            decision = classify(
                call,
                signals=self._runtime.signals_for(invocation.tool, invocation.arguments),
                routine=rules,
            )

            if decision.verdict is Verdict.DENY:
                live.consecutive_refusals += 1
                refusal = render(ToolResult.failed(Failure.FORBIDDEN, decision.reason))
                await self._step(run, invocation, decision, refusal, intent=turn.text)
                results.append(self._tool_message(invocation, as_text(refusal)))
                continue

            if decision.verdict is Verdict.APPROVE:
                approval = await self._pause_for_approval(run, invocation, decision, config)
                # The pause is a step. Without this the trail jumps from 2 to
                # 4 with nothing saying why it stopped, and the one kind of
                # action that needed a human leaves the smallest trace.
                await self._step(
                    run,
                    invocation,
                    decision,
                    render(ToolResult.success({"waiting_for": "approval"})),
                    intent=turn.text,
                    number=approval.step_number,
                )
                results.append(
                    self._tool_message(invocation, f"Waiting for approval: {approval.summary}")
                )
                # Every tool call the model made MUST come back with a result,
                # including the ones after this pause that will never run. The
                # provider matches results to `tool_call_id`s; an assistant
                # message with three calls and one answer is rejected outright,
                # so a paused run would fail the moment it resumed.
                results.extend(self._not_run(remaining))
                return LoopOutcome(RunStatus.WAITING_APPROVAL), results

            live.consecutive_refusals = 0
            try:
                executed = await self._runtime.execute(
                    invocation.tool, invocation.arguments, step=run.step_count + 1
                )
            except BrowserUnavailable:
                # Somebody closed their laptop. The plan parks the run; it is
                # not a mistake by the agent, and failing would throw away
                # everything it had already done.
                results.extend(self._not_run(turn.tool_calls[index:]))
                # The pause has to be ON the run, not only in the return
                # value: the next read of this run must show it waiting, or
                # the worker will claim it again and the UI will call it live.
                run.status = RunStatus.WAITING_BROWSER
                run.failure_reason = "Waiting for the browser to come back."
                await self._runs.flush()
                return LoopOutcome(
                    RunStatus.WAITING_BROWSER,
                    reason="Waiting for the browser to come back.",
                ), results
            verified: bool | None = None
            if executed.post_condition is not None:
                live.wrote_anything = True
                live.goals.append(Goal(f"{invocation.tool} landed", executed.post_condition))
                verified = (await executed.post_condition()).confirmed
            await self._step(
                run, invocation, decision, executed.result, intent=turn.text, verified=verified
            )
            results.append(self._tool_message(invocation, as_text(executed.result)))
        return None, results

    # --- control tools ------------------------------------------------------- #
    async def _control(
        self, run: AgentRun, invocation: ToolInvocation, live: RunState, turn: ModelTurn
    ) -> tuple[LoopOutcome | None, dict[str, Any]]:
        """The four tools that steer the run rather than touch the world."""
        arguments = invocation.arguments
        if invocation.tool == "update_plan":
            steps = [str(s) for s in arguments.get("steps", []) if str(s).strip()]
            live.plan = tuple(steps)
            return None, self._tool_message(invocation, f"Plan set ({len(steps)} steps).")
        if invocation.tool == "scratchpad_write":
            live.scratchpad.write(str(arguments.get("key", "")), str(arguments.get("value", "")))
            return None, self._tool_message(invocation, "Noted.")
        if invocation.tool == "ask_employee":
            question = str(arguments.get("question", "")).strip()
            run.failure_reason = question
            return (
                LoopOutcome(RunStatus.WAITING_INPUT, reason=question),
                self._tool_message(invocation, "Asked; the run is paused for an answer."),
            )
        report = str(arguments.get("report", "")).strip() or turn.text
        return (
            await self._finish(run, live, report, None),
            self._tool_message(invocation, "Finishing."),
        )

    async def _finish(
        self,
        run: AgentRun,
        live: RunState,
        report: str,
        messages: list[dict[str, Any]] | None,
    ) -> LoopOutcome:
        """The verification gate. A report is not evidence.

        Every write's post-condition is re-run here rather than trusted from
        when it was first checked: the agent may have changed the same record
        again afterwards, and what matters is the state at the end.
        """
        verification: Verification = await verify(live.goals) if live.goals else await verify([])
        status = RunStatus(ending_for(verification, wrote_anything=live.wrote_anything))
        run.report = (
            report if status is RunStatus.SUCCEEDED else f"{report}\n\n{verification.report()}"
        )
        if messages is not None:
            await self._save(run, messages)
        return await self._end(
            run,
            LoopOutcome(
                status,
                report=run.report,
                reason=None if status is RunStatus.SUCCEEDED else verification.report(),
            ),
        )

    # --- stopping ------------------------------------------------------------ #
    async def _should_stop(
        self, run: AgentRun, config: AgentSettings, *, started: datetime
    ) -> LoopOutcome | None:
        """Checked before every model call, as the plan requires."""
        if not config.enabled:
            return LoopOutcome(
                RunStatus.CANCELLED, reason="The agent is switched off for this workspace."
            )
        if run.status is RunStatus.CANCELLED:
            return LoopOutcome(RunStatus.CANCELLED, reason="Cancelled.")
        if run.step_count >= config.max_steps:
            return LoopOutcome(RunStatus.FAILED, reason=f"Hit the {config.max_steps}-step limit.")
        elapsed = (datetime.now(UTC) - started).total_seconds()
        if elapsed >= config.max_wall_clock_seconds:
            return LoopOutcome(RunStatus.FAILED, reason="Ran out of time.")
        if float(run.cost_usd) >= float(config.max_run_cost_usd):
            return LoopOutcome(RunStatus.FAILED, reason="Hit this run's cost limit.")
        if self._budget is not None:
            # Chat and jobs together, against this person's own cap.
            refusal = await self._budget.refusal(run.employee_id, config)
            if refusal:
                return LoopOutcome(RunStatus.FAILED, reason=refusal)
            return None
        month_start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        spent = await self._runs.spend_this_month(run.employee_id, since=month_start)
        if spent >= float(config.monthly_employee_cost_usd):
            return LoopOutcome(RunStatus.FAILED, reason="This month's agent budget is used up.")
        return None

    async def _pause(self, run: AgentRun, outcome: LoopOutcome) -> LoopOutcome:
        """Park a run that is waiting on something outside itself.

        Every pause goes through here. They used to each set their own status
        and `ask_employee` simply forgot, so a run that had asked a question
        sat in `running` forever: invisible to the UI as a question, and
        re-claimable by the worker as though it were still going.

        Unlike `_end` this leaves `ended_at` alone. A paused run has not
        finished, and stamping it would make its duration a lie.
        """
        run.status = outcome.status
        if outcome.reason:
            run.failure_reason = outcome.reason
        await self._runs.flush()
        return outcome

    async def _end(self, run: AgentRun, outcome: LoopOutcome) -> LoopOutcome:
        run.status = outcome.status
        run.ended_at = datetime.now(UTC)
        if outcome.reason:
            run.failure_reason = outcome.reason
        await self._runs.flush()
        return outcome

    # --- writing it down ------------------------------------------------------ #
    async def _pause_for_approval(
        self,
        run: AgentRun,
        invocation: ToolInvocation,
        decision: Any,
        config: AgentSettings,
    ) -> AgentApproval:
        call = ToolCall(
            tool=invocation.tool,
            arguments=invocation.arguments,
            step_key=step_key_for(invocation.tool, invocation.arguments),
        )
        run.step_count += 1
        approval = AgentApproval(
            run_id=run.id,
            step_number=run.step_count,
            tool=invocation.tool,
            arguments_redacted=_redact(invocation.arguments),
            summary=f"{call.step_key or invocation.tool}: {decision.reason}",
            action_hash=action_hash(call, page_url="", screenshot_hash=""),
            expires_at=datetime.now(UTC) + timedelta(minutes=config.approval_expiry_minutes),
        )
        self._runs.add_approval(approval)
        run.status = RunStatus.WAITING_APPROVAL
        await self._runs.flush()
        return approval

    def _not_run(self, invocations: Sequence[ToolInvocation]) -> list[dict[str, Any]]:
        """Placeholder results for calls abandoned by a pause or a finish."""
        return [
            self._tool_message(call, "Not run: the run paused before reaching this.")
            for call in invocations
        ]

    async def record_approved_step(
        self,
        run: AgentRun,
        *,
        tool: str,
        arguments: Mapping[str, Any],
        reason: str,
        result: ToolResult,
        verified: bool | None,
    ) -> AgentStep:
        """Write the trail row for an action a person allowed.

        The approval row says what was asked; without this the trail never
        says what actually happened when they said yes - which is the half
        anyone reviewing an irreversible action needs.
        """
        return await self._step(
            run,
            ToolInvocation(id=tool, tool=tool, arguments=arguments),
            _ApprovedVerdict(reason),
            result,
            intent="Approved by the employee.",
            verified=verified,
        )

    async def _step(
        self,
        run: AgentRun,
        invocation: ToolInvocation,
        decision: Any,
        result: ToolResult,
        *,
        intent: str = "",
        verified: bool | None = None,
        number: int | None = None,
    ) -> AgentStep:
        # A pause has already claimed its number, so it passes one in rather
        # than taking a second and leaving a gap in the trail.
        if number is None:
            run.step_count += 1
            number = run.step_count
        step = AgentStep(
            run_id=run.id,
            number=number,
            tool=invocation.tool,
            arguments_redacted=_redact(invocation.arguments),
            verdict=decision.verdict.value,
            policy_class=decision.kind.value,
            policy_reason=decision.reason,
            intent=(intent or "").strip()[:2_000] or None,
            result_summary=as_text(result)[:2_000],
            result_tokens=result.tokens,
            truncated=result.truncated,
            verified=verified,
        )
        self._runs.add_step(step)
        await self._runs.flush()
        board.note(
            run.employee_id,
            LiveStep(
                number=step.number,
                tool=step.tool,
                verdict=step.verdict,
                intent=step.intent,
                result_summary=step.result_summary,
            ),
        )
        return step

    async def _save(self, run: AgentRun, messages: list[dict[str, Any]]) -> None:
        run.messages_encrypted = encrypt_messages(self._settings, messages)
        await self._runs.flush()

    def _record_usage(self, run: AgentRun, turn: ModelTurn) -> None:
        run.input_tokens += turn.input_tokens
        run.output_tokens += turn.output_tokens
        run.cost_usd = float(run.cost_usd) + (
            turn.cost_usd if turn.cost_usd is not None else _price(turn)
        )

    # --- small helpers --------------------------------------------------------- #
    @staticmethod
    def _opening(run: AgentRun, context: AssembledContext) -> str:
        return f"{context.run_context}\n\n## What to do\n{run.prompt}".strip()

    def _budget_line(self, run: AgentRun, config: AgentSettings, started: datetime) -> str:
        left = config.max_wall_clock_seconds - int((datetime.now(UTC) - started).total_seconds())
        return budget_note(
            RunBudget(
                steps_used=run.step_count,
                max_steps=config.max_steps,
                seconds_left=max(0, left),
                usd_spent=float(run.cost_usd),
                max_usd=float(config.max_run_cost_usd),
            )
        )

    @staticmethod
    def _assistant_message(turn: ModelTurn) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": turn.text or ""}
        if turn.tool_calls:
            message["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.tool, "arguments": json.dumps(dict(c.arguments))},
                }
                for c in turn.tool_calls
            ]
        return message

    @staticmethod
    def _tool_message(invocation: ToolInvocation, content: str) -> dict[str, Any]:
        return {"role": "tool", "tool_call_id": invocation.id, "content": content}


#: Argument names whose value never reaches a step row or a log, whatever
#: tool they arrive on (CLAUDE.md 5.6).
_SECRET_ARGUMENTS = frozenset({"password", "token", "secret", "api_key", "otp", "pin", "cvv"})


def _redact(arguments: Mapping[str, Any]) -> str:
    safe = {
        key: ("[redacted]" if key.lower() in _SECRET_ARGUMENTS else value)
        for key, value in arguments.items()
    }
    return json.dumps(safe, default=str)[:4_000]


#: USD per million tokens for the default model. Approximate and only used
#: for the in-run budget; the real figure comes from the provider's usage.
def _price(turn: ModelTurn) -> float:
    return estimate_cost(turn.input_tokens, turn.output_tokens, turn.cached_tokens)


def new_run(
    *, employee_id: uuid.UUID, prompt: str, task_id: uuid.UUID | None, idempotency_key: str | None
) -> AgentRun:
    return AgentRun(
        employee_id=employee_id,
        task_id=task_id,
        prompt=prompt,
        status=RunStatus.QUEUED,
        idempotency_key=idempotency_key,
    )


def as_utc(moment: datetime) -> datetime:
    """Treat a naive timestamp as UTC.

    Postgres hands back timezone-aware values for `DateTime(timezone=True)`;
    SQLite, which the test suite uses, drops the offset. Comparing the two
    raises, so an expiry check that works in production would blow up under
    test - or worse, the other way round on some future backend. Everything
    in Avora is stored UTC (CLAUDE.md 6), so assuming it is safe.
    """
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def approval_is_live(approval: AgentApproval, *, now: datetime) -> bool:
    """Whether an approval may still be spent.

    Expiry is the plan's 30-minute window. A grant nobody answered is not a
    grant, and the run pauses rather than acting on a decision that was never
    made.
    """
    return approval.decision is ApprovalDecision.PENDING and as_utc(approval.expires_at) > as_utc(
        now
    )
