"""Starting runs, reading them, and deciding the approvals they pause on.

The API half of the agent: everything a person does. The loop lives next
door in `agent_loop_service`; this never talks to a model directly.

Scoped to the caller throughout. A run is one person's attempt at their own
work, there is no second party whose work depends on reading it, and the plan
gives admins counts and cost rather than content - so someone else's run
answers 404, not 403, and the endpoint cannot be used to find out what runs
exist.

**Runs are driven inline for now.** The plan has the API hand off to an agent
service through `agent_runs` with `FOR UPDATE SKIP LOCKED`, and the repository
already supports that claim. Until that worker exists, starting a run drives
it to its first pause or its end on the request. That is honest for the Avora
tools, which answer in milliseconds; it stops being acceptable the moment a
browser is involved, which is the same moment the worker becomes necessary.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime

from app.core.agent_context import (
    AssembledContext,
    Layer1Profile,
    Layer3Work,
    MemoryFile,
    OpenTask,
    TaskBrief,
    assemble,
)
from app.core.agent_crypto import decrypt_messages, encrypt_messages
from app.core.agent_policy import ToolCall, action_hash
from app.core.agent_results import Failure, ToolResult, as_text, render
from app.core.agent_verify import Goal
from app.core.config import Settings
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.agent_memory import SCOPE_CHAR_CAP, MemoryScope
from app.models.agent_routine import AgentRoutine
from app.models.agent_run import AgentApproval, AgentRun, ApprovalDecision, RunStatus
from app.models.employee import Employee
from app.models.task import TaskStatus
from app.repositories.agent_memory import AgentMemoryRepository
from app.repositories.agent_routine import AgentRoutineRepository
from app.repositories.agent_run import AgentRunRepository
from app.repositories.employee import EmployeeRepository
from app.schemas.agent_run import (
    AgentApprovalRead,
    AgentHome,
    AgentHomeTask,
    AgentRunCreate,
    AgentRunDetail,
    AgentRunRead,
    AgentStepRead,
)
from app.schemas.auth import CurrentUser
from app.services.agent_budget import AgentBudget
from app.services.agent_loop_service import (
    AgentLoopService,
    LoopOutcome,
    RunState,
    approval_is_live,
    new_run,
)
from app.services.agent_model import TOOL_DESCRIPTIONS, tool_schemas
from app.services.agent_progress import LiveRun, board
from app.services.agent_routine_service import policy_of
from app.services.agent_scheduler import prompt_for
from app.services.agent_tool_runtime import AgentToolRuntime
from app.services.task_service import TaskService

MAX_RUNS = 50

#: How many open tasks Layer 3 carries. The plan caps that layer at 4,000
#: tokens; a title and a date each is what fits.
OPEN_TASK_LIMIT = 25

#: How many tasks the opening screen lists, and how far back it looks for
#: the asks somebody repeats.
HOME_TASKS = 5
HOME_RUN_SAMPLE = 60
HOME_FREQUENT = 4
#: How many past runs a routine's screen lists.
ROUTINE_HISTORY = 14


def frequent_prompts(prompts: list[str]) -> list[str]:
    """The asks a person repeats, most used first, then most recent.

    Compared case- and space-insensitively, so "Open Shopify" and
    "open shopify " are one habit. The wording shown is the latest one used.
    `prompts` arrives newest first.
    """
    seen: dict[str, tuple[int, int, str]] = {}
    for position, prompt in enumerate(prompts):
        text = " ".join(prompt.split())
        key = text.lower()
        if not text or len(text) > 160:
            continue
        count, first, wording = seen.get(key, (0, position, text))
        seen[key] = (count + 1, first, wording)
    ranked = sorted(seen.values(), key=lambda entry: (-entry[0], entry[1]))
    return [wording for _count, _first, wording in ranked[:HOME_FREQUENT]]


#: The tools a run without a routine may use: Avora reads, the three task
#: writes, and the loop's own controls. No browser tools - there is no
#: extension yet, and offering a tool that cannot run teaches the model to
#: keep asking for it.
#: Browser tools, offered only when the run has a browser and an allowlist.
#: Sending them to a run that cannot use them teaches the model to keep
#: asking for them, and wastes a turn each time it does.
BROWSER_TOOLS = (
    "read_page",
    "find",
    "click",
    "type",
    "fill_form",
    "navigate",
    "screenshot",
)

DEFAULT_TOOLS = (
    "get_task",
    "search_tasks",
    "get_attendance",
    "get_leave_balance",
    "get_leaves",
    "get_holidays",
    "get_employee",
    "get_team",
    "add_task_comment",
    "set_task_status",
    "complete_task",
    "update_plan",
    "scratchpad_write",
    "propose_memory",
    "ask_employee",
    "finish",
)

#: Offered only when a provider is configured; a tool that can only answer
#: "not set up" teaches the model to keep asking for it.
INTEGRATION_TOOLS = (
    "list_integrations",
    "integration_tools",
    "integration_read",
    "integration_act",
)


class AgentRunService:
    def __init__(
        self,
        runs: AgentRunRepository,
        employees: EmployeeRepository,
        runtime: AgentToolRuntime,
        loop: AgentLoopService,
        memories: AgentMemoryRepository,
        routines: AgentRoutineRepository,
        tasks: TaskService,
        settings: Settings,
        *,
        budget: AgentBudget | None = None,
    ) -> None:
        self._budget = budget
        self._runs = runs
        self._employees = employees
        self._runtime = runtime
        self._loop = loop
        self._memories = memories
        self._routines = routines
        self._tasks = tasks
        self._settings = settings

    # --- starting ------------------------------------------------------------ #
    async def start(self, caller: CurrentUser, payload: AgentRunCreate) -> AgentRunDetail:
        """Create a run and drive it to its first pause or its end.

        The idempotency key is checked BEFORE anything is created: a repeated
        request returns the run it already made rather than a second attempt
        at the same irreversible work.
        """
        if payload.idempotency_key:
            existing = await self._runs.by_idempotency_key(payload.idempotency_key)
            if existing is not None:
                if existing.employee_id != caller.employee_id:
                    raise NotFoundError()
                return await self.detail(caller, existing.id)

        settings = await self._runs.settings()
        if not settings.enabled:
            raise ConflictError("The agent is switched off for this workspace.")
        if self._budget is not None:
            refusal = await self._budget.refusal(caller.employee_id, settings)
            if refusal:
                raise ConflictError(refusal)

        routine = await self._routine_for(payload.routine_id)
        run = self._runs.add(
            new_run(
                employee_id=caller.employee_id,
                prompt=payload.prompt.strip(),
                task_id=payload.task_id,
                idempotency_key=payload.idempotency_key,
            )
        )
        if routine is not None:
            # The VERSION is pinned, not just the routine: editing it next
            # month must not rewrite what this run is recorded as following.
            run.routine_id = routine.id
            run.routine_version = routine.version
        await self._runs.flush()

        if self._settings.agent_worker_enabled:
            # Left QUEUED for the worker to claim. The API returns at once and
            # never talks to a model, which is the plan's split and also what
            # stops a long browser run holding a web request open.
            return await self.detail(caller, run.id)

        run.status = RunStatus.RUNNING
        run.started_at = datetime.now(UTC)
        await self._runs.flush()
        await self._drive(caller, run)
        return await self.detail(caller, run.id)

    async def resume_queued(self, caller: CurrentUser, run: AgentRun) -> None:
        """Drive a run the worker has just claimed.

        The worker owns the claim (`claim_next` already moved it to RUNNING
        under a row lock); this is only the driving, so the two concerns stay
        on opposite sides of the hand-off.
        """
        await self._drive(caller, run)

    async def _drive(
        self, caller: CurrentUser, run: AgentRun, state: RunState | None = None
    ) -> LoopOutcome:
        context = await self._context(caller, run)
        routine = await self._routine_for(run.routine_id)
        rules = policy_of(routine)
        if routine is None:
            # No routine: the person is driving, so the agent goes where the
            # job takes it - the same places they could go themselves.
            # Routines are for work that REPEATS or runs unattended; making
            # the browser unusable until somebody published one meant the
            # agent could not do most of what it was asked.
            #
            # Safety does not come from a list of sites. It comes from the
            # policy engine, which still refuses passwords, javascript,
            # payment pages and downloads, and still stops for approval on
            # anything irreversible.
            rules = replace(rules, anywhere=True)
        # Browser tools are offered only when the run can actually use them -
        # a browser AND somewhere it is allowed to go. Offering a tool that
        # will be refused teaches the model to keep asking for it.
        offered: tuple[str, ...] = DEFAULT_TOOLS
        if self._runtime.has_integrations:
            offered = offered + INTEGRATION_TOOLS
        if self._runtime.has_browser:
            # The browser enforces where it may go a second time, on its own,
            # so an out-of-date extension cannot widen it. It only learns the
            # answer here, because the routine is not known until the run is.
            self._runtime.allow_sites(rules)
            offered = offered + BROWSER_TOOLS
        board.begin(run.employee_id, run.prompt)
        try:
            return await self._loop.drive(
                run,
                context,
                tools=tool_schemas(offered, TOOL_DESCRIPTIONS),
                routine=rules,
                state=state,
            )
        finally:
            # Paused or finished, the database is the record from here on.
            board.end(run.employee_id)

    async def _routine_for(self, routine_id: uuid.UUID | None) -> AgentRoutine | None:
        return await self._routines.get(routine_id) if routine_id else None

    async def _context(self, caller: CurrentUser, run: AgentRun) -> AssembledContext:
        """The three loaded layers, assembled by `agent_context`.

        Everything is read through the caller's own scope, and `agent_context`
        is the only place that decides what may end up in a prompt - so this
        method gathers, and never filters. A field it fetches that Layer 1 has
        no home for simply does not reach the model.
        """
        employee = await self._employees.get(caller.employee_id)
        department = employee.department if employee else None
        files = await self._memories.for_employee(
            department=department, employee_id=caller.employee_id
        )
        memory = [
            MemoryFile(scope=f.scope.value, content=f.content, cap=SCOPE_CHAR_CAP[f.scope])
            for f in files
        ]
        routine = await self._routine_for(run.routine_id)
        if routine is not None and routine.notes:
            # Site quirks load ONLY with their routine, which is what keeps
            # the memory budget from growing with the library.
            memory.append(
                MemoryFile(
                    scope="routine",
                    content=routine.notes,
                    cap=SCOPE_CHAR_CAP[MemoryScope.ROUTINE],
                )
            )
        return assemble(
            profile=_profile_of(employee),
            memory=memory,
            work=await self._work_of(caller, run, routine),
            today=datetime.now(UTC).date(),
        )

    async def _work_of(
        self, caller: CurrentUser, run: AgentRun, routine: AgentRoutine | None = None
    ) -> Layer3Work:
        """Layer 3: the task this run is for, and what else is on their plate.

        The open list is titles and dates only, so the agent can say "this
        blocks your 3pm" without being handed the task table. The plan caps
        this layer at 4,000 tokens; `OPEN_TASK_LIMIT` is what keeps it there
        for somebody with two hundred open tasks.
        """
        brief: TaskBrief | None = None
        if run.task_id is not None:
            try:
                task = await self._tasks.get_for_caller(caller, run.task_id)
            except NotFoundError:
                task = None
            if task is not None:
                brief = TaskBrief(
                    title=task.title,
                    description=task.description,
                    expected_output=task.expected_output,
                    due_on=task.due_date.date() if task.due_date else None,
                    priority=task.priority.value,
                    status=task.status.value,
                    blocked_reason=task.blocked_reason,
                )
        rows, _total = await self._tasks.list_for_caller(
            caller, offset=0, limit=OPEN_TASK_LIMIT, assignee_id=caller.employee_id
        )
        return Layer3Work(
            routine_name=routine.name if routine else None,
            allowed_domains=tuple(routine.allowed_domains) if routine else (),
            task=brief,
            open_tasks=tuple(
                OpenTask(
                    title=t.title,
                    due_on=t.due_date.date() if t.due_date else None,
                    priority=t.priority.value,
                    status=t.status.value,
                )
                for t in rows
                if t.status is not TaskStatus.DONE
            ),
        )

    # --- reading -------------------------------------------------------------- #
    async def mine(self, caller: CurrentUser) -> list[AgentRunRead]:
        rows = await self._runs.recent(caller.employee_id, limit=MAX_RUNS)
        return [AgentRunRead.model_validate(r) for r in rows]

    async def detail(self, caller: CurrentUser, run_id: uuid.UUID) -> AgentRunDetail:
        return await self.detail_of(await self._owned(caller, run_id))

    async def pending_approvals(self, caller: CurrentUser) -> list[AgentApprovalRead]:
        rows = await self._runs.pending_for(caller.employee_id)
        return [AgentApprovalRead.model_validate(r) for r in rows]

    # --- deciding -------------------------------------------------------------- #
    async def decide(
        self, caller: CurrentUser, approval_id: uuid.UUID, *, granted: bool, note: str | None
    ) -> AgentRunDetail:
        """Grant or decline, then carry the run on.

        The action hash is re-checked here, not only when it was written. An
        approval binds to one exact action; if what is about to happen is no
        longer what the person was shown, the grant is void and the run goes
        back to the model rather than acting on a decision nobody made.
        """
        approval = await self._approval(caller, approval_id)
        run = await self._owned(caller, approval.run_id)
        now = datetime.now(UTC)

        # Both void paths below END the run rather than raising. Raising after
        # marking the approval would roll the marking back with the request's
        # transaction, leaving a grant that was supposed to be dead still
        # pending and still spendable - the opposite of what voiding means.
        if not approval_is_live(approval, now=now):
            return await self._void(
                run,
                approval,
                "Nobody answered this in time, so the run stopped. "
                "Start it again if you still want it.",
            )

        approval.decided_at = now
        approval.decided_by_id = caller.employee_id

        if not granted:
            approval.decision = ApprovalDecision.DECLINED
            await self._runs.flush()
            return await self._resume(
                caller, run, _declined_result(approval, note), label="your decision"
            )

        call = ToolCall(tool=approval.tool, arguments=_arguments(approval))
        if action_hash(call, page_url="", screenshot_hash="") != approval.action_hash:
            # What is about to happen is no longer what the person was shown.
            return await self._void(
                run,
                approval,
                "What the agent was about to do changed before this was approved, "
                "so nothing was done. Start the run again.",
            )

        approval.decision = ApprovalDecision.GRANTED
        await self._runs.flush()
        executed = await self._runtime.execute(
            approval.tool, call.arguments, step=approval.step_number
        )
        state = RunState(wrote_anything=executed.post_condition is not None)
        verified: bool | None = None
        if executed.post_condition is not None:
            state.goals.append(Goal(f"{approval.tool} landed", executed.post_condition))
            verified = (await executed.post_condition()).confirmed
        # The approval row says what was ASKED. Without this the trail never
        # says what happened when the person said yes - which is the half
        # anyone reviewing an irreversible action actually needs.
        await self._loop.record_approved_step(
            run,
            tool=approval.tool,
            arguments=call.arguments,
            reason=approval.summary,
            result=executed.result,
            verified=verified,
        )
        return await self._resume(
            caller, run, as_text(executed.result), state=state, label="approved action"
        )

    async def _void(self, run: AgentRun, approval: AgentApproval, reason: str) -> AgentRunDetail:
        """Kill a grant that may no longer be honoured, and stop the run.

        `expired` is the plan's own run state for this: the approval window
        closed, or the action moved underneath it. Nothing is executed and
        the agent is not asked to carry on from a decision nobody made.
        """
        approval.decision = ApprovalDecision.EXPIRED
        approval.decided_at = datetime.now(UTC)
        run.status = RunStatus.EXPIRED
        run.ended_at = datetime.now(UTC)
        run.failure_reason = reason
        await self._runs.flush()
        return await self.detail_of(run)

    async def detail_of(self, run: AgentRun) -> AgentRunDetail:
        steps = await self._runs.steps(run.id)
        pending = await self._runs.pending_approval(run.id)
        return AgentRunDetail(
            **AgentRunRead.model_validate(run).model_dump(),
            steps=[AgentStepRead.model_validate(s) for s in steps],
            pending_approval=AgentApprovalRead.model_validate(pending) if pending else None,
        )

    async def run_routine(self, caller: CurrentUser, routine_id: uuid.UUID) -> AgentRunDetail:
        """Start a routine by hand, as the caller - the way to try one before
        putting it on a clock, and to see what it asks permission for."""
        routine = await self._routine_for(routine_id)
        if routine is None:
            raise NotFoundError()
        return await self.start(
            caller,
            AgentRunCreate(
                prompt=prompt_for(routine),
                routine_id=routine.id,
                idempotency_key=str(uuid.uuid4()),
            ),
        )

    async def routine_runs(self, caller: CurrentUser, routine_id: uuid.UUID) -> list[AgentRunRead]:
        """A routine's past runs: the caller's own, or all of them for an
        admin. Every version of the routine counts as the same routine."""
        routine = await self._routine_for(routine_id)
        if routine is None:
            raise NotFoundError()
        versions = [r.id for r in await self._routines.all_of(routine.family_id)]
        mine = None if caller.is_admin else caller.employee_id
        rows = await self._runs.of_routine(versions, mine, limit=ROUTINE_HISTORY)
        return [AgentRunRead.model_validate(r) for r in rows]

    async def home(self, caller: CurrentUser) -> AgentHome:
        """The caller's own plate, for the assistant's opening screen.

        Their open tasks - late ones first, then by date - and the asks they
        repeat. Scoped exactly as a run is: `assignee_id` is the caller, taken
        from their verified identity, never from the request.
        """
        rows, _total = await self._tasks.list_for_caller(
            caller, offset=0, limit=OPEN_TASK_LIMIT, assignee_id=caller.employee_id
        )
        today = datetime.now(UTC).date()
        open_rows = [t for t in rows if t.status is not TaskStatus.DONE]
        tasks = sorted(
            (
                AgentHomeTask(
                    id=t.id,
                    title=t.title,
                    due_on=t.due_date.date() if t.due_date else None,
                    priority=t.priority.value,
                    status=t.status.value,
                    overdue=bool(t.due_date and t.due_date.date() < today),
                )
                for t in open_rows
            ),
            key=lambda t: (not t.overdue, t.due_on or date.max),
        )
        runs = await self._runs.recent(caller.employee_id, limit=HOME_RUN_SAMPLE)
        return AgentHome(
            open_count=len(tasks),
            overdue_count=sum(1 for t in tasks if t.overdue),
            tasks=tasks[:HOME_TASKS],
            frequent=frequent_prompts([r.prompt for r in runs]),
        )

    def live(self, caller: CurrentUser) -> LiveRun | None:
        """The caller's own run, mid-flight, if this process is driving one."""
        return board.of(caller.employee_id)

    async def reply(self, caller: CurrentUser, run_id: uuid.UUID, answer: str) -> AgentRunDetail:
        """Answer the question a run stopped to ask.

        `ask_employee` exists so the agent can stop rather than guess. Without
        somewhere to put the answer the tool is a dead end: the run asks, and
        nothing can ever make it go again.
        """
        run = await self._owned(caller, run_id)
        if run.status is not RunStatus.WAITING_INPUT:
            raise ConflictError("That run is not waiting on an answer.")
        text = answer.strip()
        if not text:
            raise ValidationError("Say something - an empty answer tells the agent nothing.")
        return await self._resume(caller, run, text, label="answer to your question")

    async def _resume(
        self,
        caller: CurrentUser,
        run: AgentRun,
        tool_output: str,
        state: RunState | None = None,
        label: str = "approved action",
    ) -> AgentRunDetail:
        """Put the decision into the conversation and keep going.

        The saved messages already end with the assistant's tool call and a
        placeholder saying it is waiting; the real outcome replaces nothing -
        it is appended as the next turn's input, which is what the provider's
        protocol expects.
        """
        messages = decrypt_messages(self._settings, run.messages_encrypted)
        # A `user` turn, not a `tool` one: the paused call already had its
        # tool result (the "waiting for approval" placeholder), and a second
        # result for the same `tool_call_id` is a protocol error.
        messages.append({"role": "user", "content": f"Result of the {label}:\n{tool_output}"})
        run.messages_encrypted = encrypt_messages(self._settings, messages)
        run.status = RunStatus.RUNNING
        await self._runs.flush()
        await self._drive(caller, run, state)
        return await self.detail(caller, run.id)

    # --- plumbing --------------------------------------------------------------- #
    async def _owned(self, caller: CurrentUser, run_id: uuid.UUID) -> AgentRun:
        run = await self._runs.owned(run_id, caller.employee_id)
        if run is None:
            raise NotFoundError()
        return run

    async def _approval(self, caller: CurrentUser, approval_id: uuid.UUID) -> AgentApproval:
        for approval in await self._runs.pending_for(caller.employee_id):
            if approval.id == approval_id:
                return approval
        raise NotFoundError()


def _profile_of(employee: Employee | None) -> Layer1Profile:
    """Layer 1 from the employee's record, and nothing beyond it.

    Deliberately short: `Layer1Profile` is the allowlist, so a field that is
    not set here is a field the model never sees.
    """
    if employee is None:
        return Layer1Profile(name="")
    return Layer1Profile(
        name=employee.full_name,
        job_title=employee.job_title,
        department=employee.department,
        timezone=employee.timezone,
        hire_date=employee.hire_date,
        payroll_manager=bool(getattr(employee, "payroll_manager", False)),
    )


def _arguments(approval: AgentApproval) -> dict[str, object]:
    try:
        parsed = json.loads(approval.arguments_redacted)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _declined_result(approval: AgentApproval, note: str | None) -> str:
    """What the model is told when a person says no.

    The reason matters: without it the agent guesses at what was objected to,
    and its favourite guess is that it used the wrong tool.
    """
    said = f" They said: {note}" if note else ""
    return as_text(
        render(
            ToolResult.failed(Failure.FORBIDDEN, f"The employee declined {approval.tool}.{said}")
        )
    )
