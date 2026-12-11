"""The agent chat panel's conversation, streamed.

This is the chat slice of the browser-agent plan and deliberately nothing else:
no tools, no browser control, no `agent_runs`, no approvals. What it does prove
is the shape the real agent needs - Layer 1 context built server-side, token
streamed to the browser, the key never leaving this process.

Two rules carried over from the plan, worth keeping as this grows:

- **Layer 1 is built here, from Avora's own records**, never accepted from the
  client. A browser that could post its own system prompt could tell the agent
  it is somebody else.
- **The forbidden fields stay forbidden.** Compensation, payroll, documents,
  assessments, probation and every kind of monitoring data are not in the
  context and must not be added without the opt-in the plan describes.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx

from app.core.config import Settings
from app.core.exceptions import NotFoundError
from app.models.agent_thread import AgentThread
from app.models.agent_usage import AgentUsage
from app.models.employee import Employee
from app.models.task import TaskStatus
from app.repositories.agent_run import AgentRunRepository
from app.repositories.agent_thread import AgentThreadRepository
from app.repositories.agent_usage import AgentUsageRepository
from app.repositories.employee import EmployeeRepository
from app.schemas.agent_chat import AgentChatMessage
from app.schemas.auth import CurrentUser
from app.services.agent_budget import AgentBudget, estimate_cost, reported_cost
from app.services.agent_people_reads import PeopleReads
from app.services.agent_thread_service import title_from
from app.services.task_service import TaskService

logger = logging.getLogger(__name__)

_SYSTEM_TEMPLATE = """You are Avora's work assistant, talking to one employee inside \
Avora, their company's work platform.

Be brief and concrete. Prefer a direct answer over a preamble. Use short \
paragraphs, and a list only when the answer really is a list. Never open with \
"Certainly" or "Great question".

You can see, at the end of this message, their own open tasks, their leave \
balance, their attendance for the last two weeks and the next company \
holidays. Answer questions about any of those directly from it - "how many \
leaves do I have left", "was I late this week", "when is the next holiday" - \
rather than asking them to look it up. Lead with anything overdue.

For anybody ELSE's attendance or leave, hand it to the agent with a \
`[[do: ...]]` line: it checks what this person's role lets them see, and \
you must not guess.

{action}Never discuss salary, payroll, payslips, appraisals or anyone's monitoring \
data. You do not have them and must not guess at them."""


_CAN_ACT = """You cannot act yourself, but the agent can: it works in their browser and \
in Avora, and stops for their approval before anything irreversible. So \
when they ask for something to be DONE - open or check a website, look \
something up online, sign in somewhere, comment on or close a task - never \
refuse and never tell them to go elsewhere. Reply with one short sentence \
saying you are on it, then end your message with a line in exactly this \
form:

[[do: <the whole job, restated so it stands on its own>]]

Write that line only for things that need doing. Questions you can answer \
from the conversation or their task list, you answer yourself.

"""

_TALK_ONLY = """The person has switched you to talk-only. Do not hand anything to the \
agent and never write a `[[do: ...]]` line. If they ask for something to be \
done, say in one line that you are in talk-only mode and that switching the \
mode under the message box lets you do it.

"""


def _system(act: bool) -> str:
    return _SYSTEM_TEMPLATE.replace("{action}", _CAN_ACT if act else _TALK_ONLY)


#: Enough for a day's planning without resending a backlog on every turn.
_PLATE_LIMIT = 25


class AgentChatError(Exception):
    """The provider refused, was unreachable, or is not configured."""


def _profile_line(employee: Employee | None) -> str:
    """Layer 1, trimmed to what a conversation actually needs.

    The plan's full Layer 1 adds the reporting tree, working calendar and org
    flags. Those need more reads than a chat with no tools can justify, so this
    slice carries only the fields that change how the model addresses someone.
    """
    if employee is None:
        return ""
    bits = [f"Name: {employee.full_name}"]
    if employee.job_title:
        bits.append(f"Role: {employee.job_title}")
    if employee.department:
        bits.append(f"Department: {employee.department}")
    return "\n".join(("", "You are talking to:", *bits))


class AgentChatService:
    def __init__(
        self,
        employees: EmployeeRepository,
        threads: AgentThreadRepository,
        settings: Settings,
        *,
        tasks: TaskService | None = None,
        people: PeopleReads | None = None,
        usage: AgentUsageRepository | None = None,
        runs: AgentRunRepository | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._tasks = tasks
        self._people = people
        self._usage = usage
        self._runs = runs
        #: What the last streamed reply was billed, read off its final chunk.
        self._last_usage: dict[str, Any] | None = None
        self._employees = employees
        self._threads = threads
        self._settings = settings
        # Injected only by tests, the same way LlmCreditService does it, so no
        # test can reach OpenRouter (CLAUDE.md 9).
        self._transport = transport

    @property
    def ready(self) -> bool:
        return self._settings.agent_chat_ready

    async def open_thread(
        self, caller: CurrentUser, thread_id: uuid.UUID | None, first_message: str
    ) -> AgentThread:
        """The conversation this turn belongs to, creating one if needed.

        Done BEFORE the provider is called, so the panel can show the thread in
        its list straight away and a reply can never arrive with nowhere to be
        saved. A thread id that is not the caller's reads as missing.
        """
        if thread_id is not None:
            thread = await self._threads.owned(thread_id, caller.employee_id)
            if thread is None:
                raise NotFoundError()
            return thread
        thread = self._threads.add_thread(
            employee_id=caller.employee_id,
            title=title_from(first_message),
            at=datetime.now(UTC),
        )
        await self._threads.flush()
        return thread

    async def stream_reply(
        self, caller: CurrentUser, messages: list[AgentChatMessage], *, act: bool = True
    ) -> AsyncIterator[str]:
        """Yield the reply in text deltas, in order.

        Deltas rather than one block because the panel renders as it arrives;
        a 600-token answer that lands all at once reads as a hang.
        """
        if not self.ready:
            raise AgentChatError("The assistant is not configured yet.")
        if self._usage is not None and self._runs is not None:
            refusal = await AgentBudget(self._usage).refusal(
                caller.employee_id, await self._runs.settings()
            )
            if refusal:
                raise AgentChatError(refusal)
        employee = await self._employees.get(caller.employee_id)
        payload = self._payload(employee, messages, await self._plate(caller), act=act)
        async for delta in self._stream(payload):
            yield delta

    async def save_turn(
        self, caller: CurrentUser, thread_id: uuid.UUID, *, asked: str, answered: str
    ) -> None:
        """Store one exchange.

        Only the newest pair, never the whole conversation the browser sent:
        the earlier turns are already rows, and rewriting them each time would
        duplicate the thread on every message.

        Called after the reply finishes, so an abandoned or failed turn leaves
        no half-exchange behind - a saved question with no answer would be
        replayed to the model forever as an unanswered last turn.
        """
        thread = await self._threads.owned(thread_id, caller.employee_id)
        if thread is None:  # deleted from another tab while the reply streamed
            return
        self._threads.add_message(thread_id=thread.id, role="user", content=asked)
        self._threads.add_message(thread_id=thread.id, role="assistant", content=answered)
        self._record_usage(caller)
        thread.last_message_at = datetime.now(UTC)
        await self._threads.flush()

    async def _plate(self, caller: CurrentUser) -> str:
        """The caller's own open tasks, as a few lines for the prompt.

        Titles, dates, priority and status only - the same narrow slice a run
        is given, and scoped the same way: the assignee is the caller, from
        their verified identity. Without it "plan my day" could only answer
        "tell me your tasks", inside the product that holds them.
        """
        if self._tasks is None:
            return ""
        rows, _total = await self._tasks.list_for_caller(
            caller, offset=0, limit=_PLATE_LIMIT, assignee_id=caller.employee_id
        )
        today = datetime.now(UTC).date()
        lines = []
        for task in rows:
            if task.status is TaskStatus.DONE:
                continue
            due = task.due_date.date() if task.due_date else None
            when = "no due date" if due is None else f"due {due.isoformat()}"
            late = " (OVERDUE)" if due is not None and due < today else ""
            lines.append(
                f"- {task.title} - {when}{late}, {task.priority.value}, {task.status.value}"
            )
        body = "\n".join(lines) if lines else "(none open)"
        own = await self._own_records(caller)
        return f"\n\nToday is {today.isoformat()}. Their open tasks:\n{body}{own}"

    async def _own_records(self, caller: CurrentUser) -> str:
        """The caller's OWN leave balance, recent attendance and the next
        holidays, read through the dashboard's services as them.

        Only their own: other people's records go to the agent, whose tools
        apply the role's scope. Any failure leaves the section out rather
        than failing the reply - a chat about something else must not break
        because a balance could not be read.
        """
        if self._people is None:
            return ""
        try:
            me = await self._people.resolve(caller, None)
            balance = await self._people.balance(caller, me)
            seen = await self._people.attendance(caller, me, None, None)
            holidays = await self._people.holidays()
        except Exception:
            logger.warning("chat could not read the caller's own records")
            return ""
        leave = "\n".join(
            f"- {b['type']}: {b['remaining']} left of {b['allocated']}"
            + (f" ({b['pending']} pending)" if b["pending"] else "")
            for b in balance["balances"]
        )
        days = "\n".join(
            f"- {d['date']}: {d['status']}"
            + (f", in {d['in']}" if d["in"] else "")
            + (f", out {d['out']}" if d["out"] else "")
            + (", LATE" if d["late"] else "")
            for d in seen["days"]
        )
        upcoming = "\n".join(f"- {h['date']} ({h['day']}): {h['name']}" for h in holidays)
        return (
            f"\n\nTheir leave balance ({balance['year']}):\n{leave or '(none)'}"
            f"\n\nTheir attendance, {seen['from']} to {seen['to']}:\n{days or '(no days)'}"
            f"\n\nNext company holidays:\n{upcoming or '(none scheduled)'}"
        )

    def _record_usage(self, caller: CurrentUser) -> None:
        """What this reply cost: the billed amount if reported, else an
        estimate from its tokens. Never what was said."""
        usage, self._last_usage = self._last_usage, None
        if self._usage is None or usage is None:
            return
        tokens_in = int(usage.get("prompt_tokens") or 0)
        tokens_out = int(usage.get("completion_tokens") or 0)
        billed = reported_cost(usage)
        self._usage.add(
            AgentUsage(
                employee_id=caller.employee_id,
                kind="chat",
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                cost_usd=billed if billed is not None else estimate_cost(tokens_in, tokens_out),
            )
        )

    def _payload(
        self,
        employee: Employee | None,
        messages: list[AgentChatMessage],
        plate: str = "",
        *,
        act: bool = True,
    ) -> dict[str, Any]:
        s = self._settings
        return {
            "model": s.effective_agent_chat_model,
            "max_tokens": s.agent_chat_max_tokens,
            "stream": True,
            # The final chunk then carries tokens and what was billed, so a
            # chat reply counts against the same budget as a job.
            "stream_options": {"include_usage": True},
            "usage": {"include": True},
            "messages": [
                {"role": "system", "content": _system(act) + _profile_line(employee) + plate},
                *(_turn(m) for m in messages),
            ],
        }

    async def _stream(self, payload: dict[str, Any]) -> AsyncIterator[str]:
        s = self._settings
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(120.0, connect=10.0), transport=self._transport
            ) as client:
                async with client.stream(
                    "POST",
                    f"{s.openrouter_base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {s.openrouter_api_key}"},
                    json=payload,
                ) as response:
                    if response.status_code >= 400:
                        # Status only - the body can echo the prompt (5.6).
                        await response.aread()
                        logger.warning("agent chat request failed (%s)", response.status_code)
                        raise AgentChatError("The assistant is unavailable right now.")
                    async for line in response.aiter_lines():
                        usage = _usage_of(line)
                        if usage is not None:
                            self._last_usage = usage
                        delta = _delta_of(line)
                        if delta:
                            yield delta
        except httpx.HTTPError as exc:
            raise AgentChatError("The assistant is unreachable right now.") from exc


def _turn(message: AgentChatMessage) -> dict[str, Any]:
    """One turn in the provider's shape.

    Plain text stays a plain string: the multi-part form costs tokens and some
    models handle it worse, so it is used only when there is actually an image
    to carry. OpenRouter takes OpenAI's `image_url` with an inline data URI,
    the same shape the EOD vision path already uses.
    """
    if not message.images:
        return {"role": message.role, "content": message.content}
    return {
        "role": message.role,
        "content": [
            {"type": "text", "text": message.content},
            *({"type": "image_url", "image_url": {"url": image}} for image in message.images),
        ],
    }


def _delta_of(line: str) -> str | None:
    """One text delta out of one SSE line, or None for everything else.

    OpenRouter interleaves comment lines (`: OPENROUTER PROCESSING`) as
    keep-alives and ends with `[DONE]`; a malformed chunk is skipped rather
    than killing a reply that is already half written.
    """
    if not line.startswith("data:"):
        return None
    body = line[len("data:") :].strip()
    if not body or body == "[DONE]":
        return None
    try:
        chunk = json.loads(body)
        text = chunk["choices"][0]["delta"].get("content")
    except (json.JSONDecodeError, KeyError, IndexError, TypeError):
        return None
    return text if isinstance(text, str) and text else None


def _usage_of(line: str) -> dict[str, Any] | None:
    """The usage block from an SSE line, if this is the chunk that has it."""
    if not line.startswith("data:"):
        return None
    body = line[len("data:") :].strip()
    if not body or body == "[DONE]":
        return None
    try:
        usage = json.loads(body).get("usage")
    except (json.JSONDecodeError, AttributeError):
        return None
    return usage if isinstance(usage, dict) else None
