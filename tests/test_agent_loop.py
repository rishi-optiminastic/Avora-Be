"""The agent loop, driven by a scripted model.

The model is a stub that returns whatever the test tells it to. That is the
point: the loop's behaviour must be a property of the loop, not of what a
particular model happened to say today, and an agent you can only test by
spending money is an agent nobody tests.

What is pinned here is the dangerous half - what happens when the model asks
for something it may not do, when a write cannot be confirmed, when it is
denied twice, and when it runs out of budget mid-job.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_context import Layer1Profile, Layer3Work, assemble
from app.core.agent_crypto import decrypt_messages
from app.core.agent_policy import PageSignals
from app.core.agent_results import ToolResult, render
from app.core.agent_verify import CheckOutcome, CheckResult, Goal
from app.core.config import Settings
from app.models.agent_run import ApprovalDecision, RunStatus
from app.repositories.agent_run import AgentRunRepository
from app.services.agent_loop_service import (
    AgentLoopService,
    RunState,
    approval_is_live,
    new_run,
)
from app.services.agent_model import ModelTurn, ToolInvocation
from app.services.agent_tool_runtime import Executed
from tests.conftest import _Seed

TODAY = datetime(2026, 12, 10, tzinfo=UTC).date()
A_TASK = "11111111-1111-4111-8111-111111111111"


# --------------------------------------------------------------------------- #
# Stubs
# --------------------------------------------------------------------------- #
class ScriptedModel:
    """Returns the turns it was given, in order, then stops asking for tools."""

    def __init__(self, *turns: ModelTurn) -> None:
        self._turns = list(turns)
        self.calls: list[dict[str, Any]] = []

    async def complete(
        self,
        *,
        system: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
        max_tokens: int,
    ) -> ModelTurn:
        self.calls.append({"system": system, "messages": list(messages), "tools": list(tools)})
        if self._turns:
            return self._turns.pop(0)
        return ModelTurn(text="Nothing more to do.")


def wants(tool: str, **arguments: Any) -> ModelTurn:
    return ModelTurn(
        text=f"I will {tool}.",
        tool_calls=(ToolInvocation(id=f"c-{tool}", tool=tool, arguments=arguments),),
        input_tokens=100,
        output_tokens=20,
    )


@dataclass
class FakeRuntime:
    """A tool runtime that records calls and reports what the test wants."""

    landed: bool = True
    readable: bool = True
    calls: list[tuple[str, Mapping[str, Any]]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self.calls = []

    def signals_for(self, tool: str, arguments: Mapping[str, Any]) -> PageSignals:
        """No browser in these runs, so no page - which denies every page
        action, correctly."""
        return PageSignals()

    async def execute(self, tool: str, arguments: Mapping[str, Any], *, step: int) -> Executed:
        self.calls.append((tool, arguments))
        writes = {"add_task_comment", "set_task_status", "complete_task"}
        if tool not in writes:
            return Executed(render(ToolResult.success({"rows": []})))

        async def check() -> CheckResult:
            if not self.readable:
                return CheckResult(CheckOutcome.UNKNOWN, "Could not read it back.")
            if not self.landed:
                return CheckResult(CheckOutcome.FAILED, "status is still todo.")
            return CheckResult(CheckOutcome.PASSED, "status is done.")

        return Executed(render(ToolResult.success({"ok": True})), check)


def _context() -> Any:
    return assemble(
        profile=Layer1Profile(name="Rashi Chheda", job_title="Ops Lead"),
        memory=[],
        work=Layer3Work(),
        today=TODAY,
    )


async def _service(
    db: AsyncSession, settings: Settings, model: ScriptedModel, runtime: FakeRuntime
) -> tuple[AgentLoopService, AgentRunRepository, Settings]:
    configured = settings.model_copy(
        update={"envsync_fernet_key": "6S1dJ4rQ0bT3xH8kC2wL9mN5pV7yA0zE1gB4uF6sD8c="}
    )
    repo = AgentRunRepository(db)
    config = await repo.settings()
    config.enabled = True
    await repo.flush()
    return AgentLoopService(repo, runtime, model, configured), repo, configured  # type: ignore[arg-type]


async def _run_for(db: AsyncSession, repo: AgentRunRepository, seed: _Seed, prompt: str) -> Any:
    run = repo.add(
        new_run(
            employee_id=seed.report.id,
            prompt=prompt,
            task_id=None,
            idempotency_key=str(uuid.uuid4()),
        )
    )
    run.status = RunStatus.RUNNING
    await repo.flush()
    return run


# --------------------------------------------------------------------------- #
# The ordinary path
# --------------------------------------------------------------------------- #
async def test_a_read_only_run_answers_and_succeeds(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    model = ScriptedModel(wants("search_tasks", query="payroll"), ModelTurn(text="You have none."))
    runtime = FakeRuntime()
    service, repo, _ = await _service(db, settings, model, runtime)
    run = await _run_for(db, repo, seed, "what is on my plate")

    outcome = await service.drive(run, _context(), tools=[])

    assert outcome.status is RunStatus.SUCCEEDED
    assert runtime.calls[0][0] == "search_tasks"
    assert run.step_count == 1


async def test_the_system_prompt_is_identical_on_every_turn(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The cached prefix must not move, or every turn pays full price."""
    model = ScriptedModel(wants("search_tasks", query="a"), wants("search_tasks", query="b"))
    service, repo, _ = await _service(db, settings, model, FakeRuntime())
    run = await _run_for(db, repo, seed, "look twice")

    await service.drive(run, _context(), tools=[])

    systems = {call["system"] for call in model.calls}
    assert len(systems) == 1


async def test_the_budget_is_told_to_the_model_each_turn(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    model = ScriptedModel(wants("search_tasks", query="a"))
    service, repo, _ = await _service(db, settings, model, FakeRuntime())
    run = await _run_for(db, repo, seed, "go")

    await service.drive(run, _context(), tools=[])

    notes = [m for m in model.calls[-1]["messages"] if m.get("role") == "system"]
    assert any("steps left" in str(m.get("content")) for m in notes)


# --------------------------------------------------------------------------- #
# Approvals
# --------------------------------------------------------------------------- #
async def test_a_write_pauses_the_run_and_is_not_executed(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The whole point of the approval: the action has NOT happened yet."""
    model = ScriptedModel(wants("complete_task", task_id=A_TASK))
    runtime = FakeRuntime()
    service, repo, _ = await _service(db, settings, model, runtime)
    run = await _run_for(db, repo, seed, "close it")

    outcome = await service.drive(run, _context(), tools=[])

    assert outcome.status is RunStatus.WAITING_APPROVAL
    assert run.status is RunStatus.WAITING_APPROVAL
    assert runtime.calls == []  # nothing ran
    approval = await repo.pending_approval(run.id)
    assert approval is not None
    assert approval.decision is ApprovalDecision.PENDING
    assert approval_is_live(approval, now=datetime.now(UTC))


async def test_the_pause_is_saved_so_a_crash_loses_nothing(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """Resuming reads the conversation from the database, so the process that
    started the run does not have to still exist."""
    model = ScriptedModel(wants("complete_task", task_id=A_TASK))
    service, repo, configured = await _service(db, settings, model, FakeRuntime())
    run = await _run_for(db, repo, seed, "close it")

    await service.drive(run, _context(), tools=[])

    saved = decrypt_messages(configured, run.messages_encrypted)
    assert saved and saved[0]["role"] == "user"
    assert any(m.get("role") == "assistant" for m in saved)


async def test_the_saved_conversation_is_not_readable_in_the_column(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """It holds the employee's words. A database dump must not be a transcript."""
    model = ScriptedModel(wants("complete_task", task_id=A_TASK))
    service, repo, _ = await _service(db, settings, model, FakeRuntime())
    run = await _run_for(db, repo, seed, "something private about the Elvora account")

    await service.drive(run, _context(), tools=[])

    assert "Elvora" not in (run.messages_encrypted or "")


# --------------------------------------------------------------------------- #
# Refusals
# --------------------------------------------------------------------------- #
async def test_a_refusal_goes_back_to_the_model_rather_than_ending_the_run(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    model = ScriptedModel(
        wants("run_javascript", code="x"),
        ModelTurn(text="Understood, I cannot do that."),
    )
    runtime = FakeRuntime()
    service, repo, _ = await _service(db, settings, model, runtime)
    run = await _run_for(db, repo, seed, "try something forbidden")

    outcome = await service.drive(run, _context(), tools=[])

    assert outcome.status is RunStatus.SUCCEEDED
    assert runtime.calls == []
    steps = await repo.steps(run.id)
    assert steps[0].verdict == "deny"
    assert "never allowed" in steps[0].policy_reason


async def test_two_refusals_in_a_row_end_the_run(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """Without the cap a denied agent spends sixty steps looking for another
    door, and bills for every one of them."""
    model = ScriptedModel(
        wants("run_javascript", code="x"),
        wants("read_cookies"),
        wants("read_storage"),
    )
    service, repo, _ = await _service(db, settings, model, FakeRuntime())
    run = await _run_for(db, repo, seed, "keep trying")

    outcome = await service.drive(run, _context(), tools=[])

    assert outcome.status is RunStatus.FAILED
    assert "two refused actions" in (run.failure_reason or "")
    assert run.step_count == 2


# --------------------------------------------------------------------------- #
# Verification
# --------------------------------------------------------------------------- #
async def test_a_write_that_cannot_be_confirmed_ends_in_needs_review(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The failure this exists to stop: reporting success because nothing
    contradicted it."""
    model = ScriptedModel(ModelTurn(text="done", tool_calls=()))
    runtime = FakeRuntime(readable=False)
    service, repo, _ = await _service(db, settings, model, runtime)
    run = await _run_for(db, repo, seed, "close it")
    # A run that already wrote something, whose post-condition cannot be read
    # back - the state the loop inherits when it resumes after an approval.
    executed = await runtime.execute("complete_task", {"task_id": A_TASK}, step=1)
    assert executed.post_condition is not None
    state = RunState(wrote_anything=True)
    state.goals.append(Goal("the write landed", executed.post_condition))

    outcome = await service.drive(run, _context(), tools=[], state=state)

    assert outcome.status is RunStatus.NEEDS_REVIEW
    assert run.status is RunStatus.NEEDS_REVIEW


async def test_a_run_that_changed_nothing_needs_no_proof(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    model = ScriptedModel(ModelTurn(text="You have three open tasks."))
    service, repo, _ = await _service(db, settings, model, FakeRuntime())
    run = await _run_for(db, repo, seed, "what is open")

    assert (await service.drive(run, _context(), tools=[])).status is RunStatus.SUCCEEDED


# --------------------------------------------------------------------------- #
# Stop conditions
# --------------------------------------------------------------------------- #
async def test_the_kill_switch_stops_a_run_before_the_model_is_called(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    model = ScriptedModel(wants("search_tasks", query="a"))
    service, repo, _ = await _service(db, settings, model, FakeRuntime())
    config = await repo.settings()
    config.enabled = False
    await repo.flush()
    run = await _run_for(db, repo, seed, "go")

    outcome = await service.drive(run, _context(), tools=[])

    assert outcome.status is RunStatus.CANCELLED
    assert model.calls == []  # not a single token spent


async def test_the_step_limit_stops_the_run(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    model = ScriptedModel(*[wants("search_tasks", query=str(i)) for i in range(10)])
    service, repo, _ = await _service(db, settings, model, FakeRuntime())
    config = await repo.settings()
    config.max_steps = 3
    await repo.flush()
    run = await _run_for(db, repo, seed, "keep going")

    outcome = await service.drive(run, _context(), tools=[])

    assert outcome.status is RunStatus.FAILED
    assert run.step_count == 3


async def test_a_run_out_of_time_stops(db: AsyncSession, settings: Settings, seed: _Seed) -> None:
    model = ScriptedModel(wants("search_tasks", query="a"))
    service, repo, _ = await _service(db, settings, model, FakeRuntime())
    run = await _run_for(db, repo, seed, "go")

    outcome = await service.drive(
        run, _context(), tools=[], now=datetime.now(UTC) - timedelta(hours=2)
    )

    assert outcome.status is RunStatus.FAILED
    assert "time" in (run.failure_reason or "").lower()
    assert model.calls == []


# --------------------------------------------------------------------------- #
# The trail
# --------------------------------------------------------------------------- #
async def test_a_secret_argument_never_reaches_the_step_row(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """CLAUDE.md 5.6. The step trail is read by people and shipped to logs."""
    model = ScriptedModel(
        ModelTurn(
            text="typing",
            tool_calls=(
                ToolInvocation(
                    id="c1", tool="search_tasks", arguments={"query": "a", "password": "hunter2"}
                ),
            ),
        )
    )
    service, repo, _ = await _service(db, settings, model, FakeRuntime())
    run = await _run_for(db, repo, seed, "go")

    await service.drive(run, _context(), tools=[])

    step = (await repo.steps(run.id))[0]
    assert "hunter2" not in step.arguments_redacted
    assert "[redacted]" in step.arguments_redacted


async def test_the_step_records_what_the_model_thought_it_was_doing(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """Without the intent a failed run is four clicks and no reason."""
    model = ScriptedModel(wants("search_tasks", query="payroll"))
    service, repo, _ = await _service(db, settings, model, FakeRuntime())
    run = await _run_for(db, repo, seed, "go")

    await service.drive(run, _context(), tools=[])

    step = (await repo.steps(run.id))[0]
    assert step.intent and "search_tasks" in step.intent
    assert step.result_tokens > 0


async def test_usage_is_added_up_across_turns(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """Cost per successful run is the plan's headline metric; it is only real
    if every call is counted."""
    model = ScriptedModel(wants("search_tasks", query="a"), wants("search_tasks", query="b"))
    service, repo, _ = await _service(db, settings, model, FakeRuntime())
    run = await _run_for(db, repo, seed, "go")

    await service.drive(run, _context(), tools=[])

    assert run.input_tokens == 200
    assert run.output_tokens == 40
    assert float(run.cost_usd) > 0


# --------------------------------------------------------------------------- #
# Claiming
# --------------------------------------------------------------------------- #
async def test_a_queued_run_is_claimed_once(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    repo = AgentRunRepository(db)
    repo.add(new_run(employee_id=seed.report.id, prompt="go", task_id=None, idempotency_key="k1"))
    await repo.flush()

    first = await repo.claim_next()
    second = await repo.claim_next()

    assert first is not None and first.status is RunStatus.RUNNING
    assert second is None


async def test_the_same_click_twice_is_one_run(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    repo = AgentRunRepository(db)
    repo.add(new_run(employee_id=seed.report.id, prompt="go", task_id=None, idempotency_key="k2"))
    await repo.flush()

    assert await repo.by_idempotency_key("k2") is not None


@pytest.mark.parametrize("tool", ["update_plan", "scratchpad_write"])
async def test_control_tools_do_not_reach_the_runtime(
    db: AsyncSession, settings: Settings, seed: _Seed, tool: str
) -> None:
    """They steer the run, not the world."""
    arguments = {"steps": ["one"]} if tool == "update_plan" else {"key": "k", "value": "v"}
    model = ScriptedModel(
        ModelTurn(
            text="planning", tool_calls=(ToolInvocation(id="c1", tool=tool, arguments=arguments),)
        ),
        ModelTurn(text="done"),
    )
    runtime = FakeRuntime()
    service, repo, _ = await _service(db, settings, model, runtime)
    run = await _run_for(db, repo, seed, "go")

    await service.drive(run, _context(), tools=[])

    assert runtime.calls == []


def test_the_assistant_message_carries_the_tool_calls_back() -> None:
    """Dropping them breaks the provider's tool protocol on the next turn."""
    message = AgentLoopService._assistant_message(wants("search_tasks", query="a"))
    assert message["tool_calls"][0]["function"]["name"] == "search_tasks"
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"query": "a"}


# --------------------------------------------------------------------------- #
# The protocol: every declared tool call comes back with a result
# --------------------------------------------------------------------------- #
def _multi(*tools: tuple[str, dict[str, Any]]) -> ModelTurn:
    return ModelTurn(
        text="doing several things",
        tool_calls=tuple(
            ToolInvocation(id=f"c{i}", tool=tool, arguments=args)
            for i, (tool, args) in enumerate(tools)
        ),
        input_tokens=50,
        output_tokens=10,
    )


def _answered_ids(messages: list[dict[str, Any]]) -> set[str]:
    return {str(m["tool_call_id"]) for m in messages if m.get("role") == "tool"}


def _declared_ids(messages: list[dict[str, Any]]) -> set[str]:
    return {
        str(call["id"])
        for m in messages
        if m.get("role") == "assistant"
        for call in m.get("tool_calls", [])
    }


async def test_a_pause_still_answers_every_tool_call_it_was_given(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The provider matches results to `tool_call_id`s. An assistant message
    with three calls and one answer is rejected outright - so a run that
    paused on the first call would fail the moment somebody approved it.
    """
    model = ScriptedModel(
        _multi(
            ("complete_task", {"task_id": A_TASK}),
            ("search_tasks", {"query": "later"}),
            ("get_task", {"task_id": A_TASK}),
        )
    )
    service, repo, configured = await _service(db, settings, model, FakeRuntime())
    run = await _run_for(db, repo, seed, "do three things")

    outcome = await service.drive(run, _context(), tools=[])

    assert outcome.status is RunStatus.WAITING_APPROVAL
    saved = decrypt_messages(configured, run.messages_encrypted)
    assert _declared_ids(saved) == _answered_ids(saved)
    assert any("Not run" in str(m.get("content")) for m in saved if m.get("role") == "tool")


async def test_finishing_mid_turn_also_answers_the_rest(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    model = ScriptedModel(
        _multi(("finish", {"report": "all done"}), ("search_tasks", {"query": "x"}))
    )
    runtime = FakeRuntime()
    service, repo, _ = await _service(db, settings, model, runtime)
    run = await _run_for(db, repo, seed, "finish early")

    outcome = await service.drive(run, _context(), tools=[])

    assert outcome.status is RunStatus.SUCCEEDED
    assert runtime.calls == []  # the abandoned call never ran


async def test_calls_after_a_pause_are_not_executed(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The point of pausing: nothing later in the turn happens either."""
    model = ScriptedModel(
        _multi(("complete_task", {"task_id": A_TASK}), ("add_task_comment", {"task_id": A_TASK}))
    )
    runtime = FakeRuntime()
    service, repo, _ = await _service(db, settings, model, runtime)
    run = await _run_for(db, repo, seed, "two writes")

    await service.drive(run, _context(), tools=[])

    assert runtime.calls == []
