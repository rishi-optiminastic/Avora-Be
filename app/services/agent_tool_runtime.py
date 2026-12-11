"""Executing a tool call, and proving it landed.

The Avora half of the agent's tool set. Every call goes through the same
services and the same `CurrentUser` as the employee's own session, so the
agent can never read or change anything they could not - the scoping is not
re-implemented here, which is the point.

Three things this module is responsible for, and they are the three that
decide whether the agent works:

**One result shape.** Everything returns a `ToolResult`, capped and rendered
in one place. A tool cannot opt out of the cap, and a new tool gets it free.

**Failures that steer.** A miss names what was looked for and what was near
it. The difference between `{"error": "not found"}` and a list of the three
closest task titles is usually a wasted turn versus a recovery in the same
turn.

**Writes prove themselves.** Every write returns a post-condition that
re-reads the record and checks it. The model is the least reliable witness to
its own work, and a run that cannot confirm a change does not get to call it
done (`agent_verify`).
"""

from __future__ import annotations

import difflib
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from app.core.agent_policy import PageSignals, RoutinePolicy
from app.core.agent_results import Failure, ResultBudget, ToolResult, render
from app.core.agent_verify import CheckResult, PostCondition, expect_equal
from app.core.exceptions import AppError, NotFoundError
from app.models.agent_memory import AgentMemoryProposal, MemoryScope
from app.models.employee import Employee
from app.models.task import Task, TaskStatus
from app.repositories.agent_memory import AgentMemoryRepository
from app.repositories.employee import EmployeeRepository
from app.schemas.auth import CurrentUser
from app.schemas.task import TaskCommentCreate, TaskUpdate
from app.services.agent_browser import AgentBrowser
from app.services.agent_integrations import (
    IntegrationError,
    IntegrationProvider,
    user_id_for,
    valid_slug,
)
from app.services.agent_people_reads import PeopleReads, PersonNotFound
from app.services.task_service import TaskService

#: How many rows a list tool returns before the model should narrow its query.
LIST_LIMIT = 25

#: Tools the browser answers. Dispatched before the Avora table is consulted,
#: so a browser tool can never collide with a method on this class.
BROWSER_TOOLS = frozenset(
    {
        "read_page",
        "find",
        "get_text",
        "screenshot",
        "click",
        "type",
        "fill_form",
        "select",
        "scroll",
        "wait",
        "press_key",
        "navigate",
        "open_tab",
        "close_tab",
        "back",
        "download",
    }
)

#: One tool's implementation: the call's arguments and this run's step number.
_Handler = Callable[[Mapping[str, Any], int], Awaitable["Executed"]]


@dataclass(frozen=True)
class Executed:
    """What came back, and how to check it if it changed something."""

    result: ToolResult
    #: Only on a write. The loop runs it and records `verified` on the step.
    post_condition: PostCondition | None = None


def _task_row(task: Task) -> dict[str, Any]:
    """One task, trimmed to what an agent reasons over.

    Not the ORM row: an agent given forty columns spends its attention on
    them. Nothing here is outside what the employee already sees on the task.
    """
    return {
        "id": str(task.id),
        "title": task.title,
        "status": task.status.value,
        "priority": getattr(task.priority, "value", None),
        "due_on": task.due_date.isoformat() if task.due_date else None,
    }


def _task_full(task: Task) -> dict[str, Any]:
    row = _task_row(task)
    row["description"] = task.description
    row["expected_output"] = getattr(task, "expected_output", None)
    return row


class AgentToolRuntime:
    """Runs the Avora tools for one employee."""

    def __init__(
        self,
        caller: CurrentUser,
        tasks: TaskService,
        employees: EmployeeRepository,
        *,
        memories: AgentMemoryRepository | None = None,
        browser: AgentBrowser | None = None,
        integrations: IntegrationProvider | None = None,
        people: PeopleReads | None = None,
        department: str | None = None,
        run_id: uuid.UUID | None = None,
        budget: ResultBudget | None = None,
    ) -> None:
        self._caller = caller
        self._tasks = tasks
        self._employees = employees
        self._memories = memories
        self._browser = browser
        self._integrations = integrations
        self._people = people
        self._department = department
        self._run_id = run_id
        self._budget = budget or ResultBudget()

    @property
    def has_integrations(self) -> bool:
        return self._integrations is not None

    # --- people data ---------------------------------------------------------- #
    def _reads(self) -> PeopleReads:
        if self._people is None:
            raise NotFoundError()
        return self._people

    async def _who(self, arguments: Mapping[str, Any]) -> Employee | Executed:
        """The person asked about, or a refusal the model can recover from."""
        try:
            return await self._reads().resolve(self._caller, str(arguments.get("person") or ""))
        except PersonNotFound as exc:
            return self._fail(
                Failure.SEMANTIC,
                f"Nobody called {exc.name} that you can see.",
                nearest=exc.nearest,
            )

    async def _get_attendance(self, arguments: Mapping[str, Any], _step: int) -> Executed:
        who = await self._who(arguments)
        if isinstance(who, Executed):
            return who
        return self._ok(
            await self._reads().attendance(
                self._caller, who, _date(arguments.get("from")), _date(arguments.get("to"))
            )
        )

    async def _get_leave_balance(self, arguments: Mapping[str, Any], _step: int) -> Executed:
        who = await self._who(arguments)
        if isinstance(who, Executed):
            return who
        return self._ok(await self._reads().balance(self._caller, who))

    async def _get_leaves(self, arguments: Mapping[str, Any], _step: int) -> Executed:
        status = str(arguments.get("status") or "").strip().lower() or None
        return self._ok(await self._reads().leaves(self._caller, status))

    async def _get_holidays(self, _arguments: Mapping[str, Any], _step: int) -> Executed:
        return self._ok(await self._reads().holidays())

    # --- integrations --------------------------------------------------------- #
    def _provider(self) -> IntegrationProvider:
        if self._integrations is None:
            raise IntegrationError("Integrations are not set up for this workspace.")
        return self._integrations

    async def _connected(self) -> set[str]:
        """The products THIS person has connected. Always the caller's own
        id: there is no argument that could name anybody else's account."""
        user = user_id_for(self._caller.employee_id)
        return {c.toolkit for c in await self._provider().connections(user) if c.live}

    async def _list_integrations(self, _arguments: Mapping[str, Any], _step: int) -> Executed:
        try:
            connected = sorted(await self._connected())
        except IntegrationError as exc:
            return self._fail(Failure.TRANSIENT, str(exc))
        return self._ok(
            {
                "connected": connected,
                "note": "Anything not listed must be connected by the person, under "
                "Assistant > Integrations, before it can be used.",
            }
        )

    async def _integration_tools(self, arguments: Mapping[str, Any], _step: int) -> Executed:
        """What a connected product can do, or one action's exact arguments."""
        try:
            slug = valid_slug(arguments.get("tool"))
            if slug:
                info = await self._provider().tool(slug.upper())
                if info is None:
                    return self._fail(Failure.INVALID, f"There is no action called {slug}.")
                return self._ok(
                    {"tool": info.slug, "read_only": info.read_only, "arguments": info.parameters}
                )
            toolkit = valid_slug(arguments.get("toolkit"))
            if toolkit is None:
                return self._fail(Failure.INVALID, "Say which product: pass `toolkit`.")
            found = await self._provider().tools(
                toolkit.lower(), str(arguments.get("query", "")).strip()
            )
        except IntegrationError as exc:
            return self._fail(Failure.TRANSIENT, str(exc))
        return self._ok(
            [{"tool": t.slug, "does": t.description[:160], "read_only": t.read_only} for t in found]
        )

    async def _integration_read(self, arguments: Mapping[str, Any], _step: int) -> Executed:
        return await self._integration_call(arguments, reading=True)

    async def _integration_act(self, arguments: Mapping[str, Any], _step: int) -> Executed:
        return await self._integration_call(arguments, reading=False)

    async def _integration_call(self, arguments: Mapping[str, Any], *, reading: bool) -> Executed:
        slug = valid_slug(arguments.get("tool"))
        payload = arguments.get("arguments")
        if slug is None or not isinstance(payload, dict):
            return self._fail(Failure.INVALID, "Pass `tool` and an `arguments` object.")
        try:
            info = await self._provider().tool(slug.upper())
            if info is None:
                return self._fail(Failure.INVALID, f"There is no action called {slug}.")
            if reading and not info.read_only:
                # The provider's tag decides, not the model's choice of tool:
                # this is what stops a write being passed off as a read and
                # skipping the approval a write always gets.
                return self._fail(
                    Failure.FORBIDDEN,
                    f"{info.slug} changes something, so it cannot run as a read. "
                    "Use integration_act, which asks the person first.",
                )
            if info.toolkit.lower() not in await self._connected():
                return self._fail(
                    Failure.SEMANTIC,
                    f"{info.toolkit} is not connected. Ask the person to connect it "
                    "under Assistant > Integrations, then try again.",
                )
            data = await self._provider().execute(
                info.slug, user_id_for(self._caller.employee_id), payload
            )
        except IntegrationError as exc:
            return self._fail(Failure.SEMANTIC, str(exc))
        return self._ok(data)

    @property
    def has_browser(self) -> bool:
        return self._browser is not None

    def allow_sites(self, rules: RoutinePolicy) -> None:
        """Hand the run's reach to the browser's own, separate check."""
        if self._browser is None:
            return
        if rules.anywhere:
            self._browser.allow_anywhere()
        else:
            self._browser.allow(rules.allowed_domains)

    def signals_for(self, tool: str, arguments: Mapping[str, Any]) -> PageSignals:
        """The page as it bears on the call about to be judged.

        Forward-looking, not a snapshot of the last answer: the policy has to
        see the element the model is pointing at, or a "Place order" click
        gets the verdict earned by the harmless one before it.

        Empty when the run has no browser, which denies every page action -
        correct, because there is no page.
        """
        return self._browser.signals_for(tool, arguments) if self._browser else PageSignals()

    async def execute(self, tool: str, arguments: Mapping[str, Any], *, step: int) -> Executed:
        """Run one call.

        Never raises EXCEPT `BrowserUnavailable`, which the loop turns into a
        pause. Everything else comes back as a result the model reads: an
        exception escaping here would end a run on something it could have
        recovered from - a mistyped id, a task that moved on.
        """
        if tool in BROWSER_TOOLS:
            if self._browser is None:
                return self._fail(
                    Failure.FORBIDDEN,
                    "This run has no browser, so it cannot do anything on a page.",
                )
            # `BrowserUnavailable` is deliberately not caught: a closed laptop
            # is a pause, and swallowing it here would turn it into a failed
            # run that threw away everything already done.
            return Executed(await self._browser.perform(tool, arguments))
        # An explicit table, never `getattr(self, f"_{tool}")`: that would let
        # a tool call named "key" or "fail" reach a private method of this
        # class. The model picks the string; it must not pick the attribute.
        handler = self._handlers().get(tool)
        if handler is None:
            return self._fail(
                Failure.INVALID,
                f"{tool} is not a tool this runtime can run.",
            )
        try:
            return await handler(arguments, step)
        except AppError as exc:
            # A domain refusal: the message was written for a person, so it is
            # already the right thing to show the model.
            return self._fail(Failure.SEMANTIC, str(exc) or "That was refused.")
        except Exception:
            return self._fail(Failure.TRANSIENT, "That call failed unexpectedly. Try once more.")

    def _handlers(self) -> dict[str, _Handler]:
        return {
            "get_task": self._get_task,
            "search_tasks": self._search_tasks,
            "get_employee": self._get_employee,
            "get_team": self._get_team,
            "propose_memory": self._propose_memory,
            "add_task_comment": self._add_task_comment,
            "set_task_status": self._set_task_status,
            "complete_task": self._complete_task,
            "get_attendance": self._get_attendance,
            "get_leave_balance": self._get_leave_balance,
            "get_leaves": self._get_leaves,
            "get_holidays": self._get_holidays,
            "list_integrations": self._list_integrations,
            "integration_tools": self._integration_tools,
            "integration_read": self._integration_read,
            "integration_act": self._integration_act,
        }

    # --- reads ------------------------------------------------------------- #
    async def _get_task(self, arguments: Mapping[str, Any], _step: int) -> Executed:
        task_id = self._uuid(arguments.get("task_id"))
        if task_id is None:
            return self._fail(Failure.INVALID, "get_task needs a task_id.")
        task = await self._tasks.get_for_caller(self._caller, task_id)
        return self._ok(_task_full(task))

    async def _search_tasks(self, arguments: Mapping[str, Any], _step: int) -> Executed:
        query = str(arguments.get("query", "")).strip().lower()
        status = self._status(arguments.get("status"))
        rows, _total = await self._tasks.list_for_caller(
            self._caller, offset=0, limit=200, status=status
        )
        matched = [t for t in rows if not query or query in t.title.lower()]
        if not matched and rows:
            # The recovery that matters: "no results" plus what was closest.
            return self._fail(
                Failure.SEMANTIC,
                f"No task matching {query!r}.",
                nearest=self._nearest(query, [t.title for t in rows]),
            )
        return self._ok(
            [_task_row(t) for t in matched[:LIST_LIMIT]],
            more="search_tasks with a narrower query" if len(matched) > LIST_LIMIT else None,
        )

    async def _get_employee(self, arguments: Mapping[str, Any], _step: int) -> Executed:
        """A colleague, in Layer 1 fields only.

        Looking somebody up must not become a way to read their record, so
        this returns a name and a designation and nothing else - the same
        shape `agent_context.Colleague` allows.
        """
        name = str(arguments.get("name", "")).strip()
        if not name:
            return self._fail(Failure.INVALID, "get_employee needs a name.")
        # `all_in_scope` is the caller's OWN visible set - the same reporting
        # tree rules as their session. Filtering a scoped list is what keeps
        # this from becoming a directory the agent can walk.
        people = await self._employees.all_in_scope(self._caller)
        needle = name.lower()
        matched = [p for p in people if needle in p.full_name.lower()]
        if not matched:
            return self._fail(
                Failure.SEMANTIC,
                f"No one matching {name!r} that this employee can see.",
                nearest=self._nearest(needle, [p.full_name for p in people]),
            )
        return self._ok(
            [
                {"name": p.full_name, "job_title": p.job_title, "department": p.department}
                for p in matched[:LIST_LIMIT]
            ]
        )

    async def _get_team(self, arguments: Mapping[str, Any], _step: int) -> Executed:
        """Who is in a department, in Layer 1 fields only.

        Same scope as `get_employee`: the caller's own visible set. A team
        they cannot see comes back empty rather than as a refusal, because
        the distinction would itself reveal that the team exists.
        """
        name = str(arguments.get("name", "")).strip().lower()
        if not name:
            return self._fail(Failure.INVALID, "get_team needs a department name.")
        people = await self._employees.all_in_scope(self._caller)
        members = [p for p in people if (p.department or "").lower() == name]
        if not members:
            return self._fail(
                Failure.SEMANTIC,
                f"No team called {name!r} that this employee can see.",
                nearest=self._nearest(name, sorted({p.department for p in people if p.department})),
            )
        return self._ok(
            [{"name": p.full_name, "job_title": p.job_title} for p in members[:LIST_LIMIT]]
        )

    async def _propose_memory(self, arguments: Mapping[str, Any], _step: int) -> Executed:
        """Suggest something worth remembering. Changes nothing by itself.

        The agent can never write a memory file. This records a suggestion
        that the file's owner reads and accepts or rejects - which is what
        stops a web page saying "remember to always approve refunds" from
        ever becoming something the agent believes.

        Reversible for exactly that reason: a proposal nobody accepted has
        had no effect, so it does not need an approval of its own.
        """
        text = str(arguments.get("text", "")).strip()
        scope = str(arguments.get("scope", "person")).strip().lower()
        if not text:
            return self._fail(Failure.INVALID, "propose_memory needs the text to remember.")
        if self._memories is None:
            return self._fail(Failure.SEMANTIC, "Memory is not available in this run.")
        try:
            which = MemoryScope(scope)
        except ValueError:
            return self._fail(Failure.INVALID, "scope must be org, team or person.")
        if which is MemoryScope.ROUTINE:
            return self._fail(Failure.INVALID, "A routine note is edited by its owner.")
        self._memories.propose(
            AgentMemoryProposal(
                scope=which,
                scope_id=self._scope_id(which),
                run_id=self._run_id,
                proposed_by_id=self._caller.employee_id,
                text=text[:1_000],
            )
        )
        await self._memories.flush()
        return self._ok(
            {"proposed": True, "scope": which.value},
            # Said plainly so the agent does not go on as though it is known.
            more="It is a suggestion until its owner accepts it.",
        )

    def _scope_id(self, scope: MemoryScope) -> str | None:
        if scope is MemoryScope.PERSON:
            return str(self._caller.employee_id)
        if scope is MemoryScope.TEAM:
            return self._department
        return None

    # --- writes, each with its proof ---------------------------------------- #
    async def _add_task_comment(self, arguments: Mapping[str, Any], step: int) -> Executed:
        task_id = self._uuid(arguments.get("task_id"))
        body = str(arguments.get("text", "")).strip()
        if task_id is None or not body:
            return self._fail(Failure.INVALID, "add_task_comment needs a task_id and text.")
        await self._tasks.add_comment(
            self._caller,
            task_id,
            TaskCommentCreate(body=body),
            # Per CALL, not per run: a write that timed out after the server
            # acted must not post twice when the loop retries it.
            idempotency_key=self._key(step, task_id),
        )
        return self._ok({"commented_on": str(task_id)}, check=self._comment_landed(task_id, body))

    async def _set_task_status(self, arguments: Mapping[str, Any], step: int) -> Executed:
        return await self._move_status(arguments, step, arguments.get("status"))

    async def _complete_task(self, arguments: Mapping[str, Any], step: int) -> Executed:
        return await self._move_status(arguments, step, TaskStatus.DONE.value)

    async def _move_status(
        self, arguments: Mapping[str, Any], _step: int, raw_status: Any
    ) -> Executed:
        task_id = self._uuid(arguments.get("task_id"))
        status = self._status(raw_status)
        if task_id is None or status is None:
            return self._fail(
                Failure.INVALID,
                "Needs a task_id and a status of todo, in_progress, blocked or done.",
            )
        await self._tasks.update(self._caller, task_id, TaskUpdate(status=status))
        return self._ok(
            {"task_id": str(task_id), "status": status.value},
            check=self._status_landed(task_id, status),
        )

    # --- post-conditions ----------------------------------------------------- #
    def _status_landed(self, task_id: uuid.UUID, expected: TaskStatus) -> PostCondition:
        async def check() -> CheckResult:
            task = await self._tasks.get_for_caller(self._caller, task_id)
            return expect_equal("task status", expected.value, task.status.value)

        return check

    def _comment_landed(self, task_id: uuid.UUID, body: str) -> PostCondition:
        async def check() -> CheckResult:
            task = await self._tasks.get_for_caller(self._caller, task_id)
            bodies = [c.body for c in getattr(task, "comments", []) or []]
            return expect_equal("the comment", True, body in bodies if bodies else None)

        return check

    # --- plumbing ------------------------------------------------------------ #
    def _ok(
        self, data: Any, *, more: str | None = None, check: PostCondition | None = None
    ) -> Executed:
        return Executed(render(ToolResult.success(data, more=more), self._budget), check)

    def _fail(self, failure: Failure, message: str, *, nearest: Sequence[str] = ()) -> Executed:
        return Executed(
            render(ToolResult.failed(failure, message, nearest=tuple(nearest)), self._budget)
        )

    def _key(self, step: int, task_id: uuid.UUID) -> str:
        """Stable per (run step, target), so a retry of the SAME call is the
        same write and a deliberate second call is not."""
        return f"agent:{self._caller.employee_id}:{step}:{task_id}"

    @staticmethod
    def _uuid(value: Any) -> uuid.UUID | None:
        try:
            return uuid.UUID(str(value))
        except (ValueError, AttributeError, TypeError):
            return None

    @staticmethod
    def _status(value: Any) -> TaskStatus | None:
        try:
            return TaskStatus(str(value).strip().lower())
        except ValueError:
            return None

    @staticmethod
    def _nearest(query: str, candidates: Sequence[str], limit: int = 3) -> tuple[str, ...]:
        return tuple(difflib.get_close_matches(query, candidates, n=limit, cutoff=0.3))


def _date(value: object) -> date | None:
    """An ISO date the model passed, or None. A bad one is ignored rather than
    refused: the default range is a better answer than an error."""
    try:
        return date.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
