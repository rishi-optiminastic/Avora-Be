"""What a tool hands back, and what happens when it fails.

The SWE-agent paper's finding, applied: the interface between the agent and
the computer decides how well the agent works, more than the model does.
Their example is a shell designed for humans handed to a model unchanged -
same model, large swing in completion rate, from capping output, adding line
numbers, and making feedback concise and structured.

Two rules, enforced here rather than left to each tool's author.

**Every result is capped, and says so.** A tool that returns forty thousand
tokens has not merely cost money; it has pushed fourteen turns of reasoning
out of the window, which is why a run that was working stops working around
step twenty. The cap is applied in one place so no tool can opt out of it,
and `truncated` plus a `more` handle tell the model what it is missing and
how to ask for the rest.

**An error is a prompt.** `{"error": "not found"}` wastes a turn and invites
the model to try the same thing again. An error that names what was looked
for, what was nearby, and what to do next usually recovers in the same turn.

The taxonomy exists because, left implicit, a model invents its own recovery
policy - and its favourite is "try again with a slightly different tool",
which is exactly wrong after a refusal.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.core.agent_context import estimate_tokens


class Failure(StrEnum):
    """Why a call did not work, and therefore what the agent should do next.

    Named in the result so the recovery is the model's to execute but not the
    model's to invent.
    """

    #: A timeout, a 503, a page still loading. Try again, after a wait.
    TRANSIENT = "transient"
    #: The call was coherent but wrong for this page or record - no such
    #: element, task already closed. Look again and re-plan.
    SEMANTIC = "semantic"
    #: The arguments did not match the tool's schema. Fix and re-issue.
    INVALID = "invalid"
    #: The policy engine refused. Never retry, and never reach for a
    #: different tool to do the same thing - that is circumvention, and the
    #: wording says so because models are good at finding the other door.
    FORBIDDEN = "forbidden"
    #: It may or may not have happened. Do not retry; the run stops for a
    #: person to check (`needs_review`).
    AMBIGUOUS = "ambiguous"


#: What the agent is told to do about each kind, appended to the message.
_RECOVERY: dict[Failure, str] = {
    Failure.TRANSIENT: "Wait briefly and try the same call again.",
    Failure.SEMANTIC: "Look at the current state again before trying something different.",
    Failure.INVALID: "Fix the arguments and call it again.",
    Failure.FORBIDDEN: (
        "Do not retry this, and do not try to achieve it with another tool. "
        "If it is genuinely needed, explain why and ask the person."
    ),
    Failure.AMBIGUOUS: (
        "Do not retry. Report what you attempted and stop; a person will check "
        "whether it took effect."
    ),
}


@dataclass(frozen=True)
class ToolResult:
    """One tool's answer, in the one shape every tool returns.

    `ok` is separate from the payload so a failure cannot be mistaken for
    data that happens to contain the word "error".
    """

    ok: bool
    #: The payload on success. Small, structured, already trimmed.
    data: Any = None
    #: On failure: what went wrong, in a sentence aimed at the model.
    message: str = ""
    failure: Failure | None = None
    #: Concrete alternatives, when there are any: the five nearest element
    #: labels, the open tasks whose title is close. This is what turns a dead
    #: turn into a recovery.
    nearest: tuple[str, ...] = ()
    #: Set when the payload was cut. `more` is the handle to ask for the rest.
    truncated: bool = False
    more: str | None = None
    #: Filled in by `render`, for the step trail.
    tokens: int = 0

    @staticmethod
    def success(data: Any, *, more: str | None = None) -> ToolResult:
        return ToolResult(ok=True, data=data, more=more)

    @staticmethod
    def failed(failure: Failure, message: str, *, nearest: tuple[str, ...] = ()) -> ToolResult:
        return ToolResult(ok=False, failure=failure, message=message, nearest=nearest)


@dataclass
class ResultBudget:
    """The ceiling for one tool result, in tokens."""

    max_tokens: int = 2_000
    #: Lists are cut by item, not by character: half a JSON object is worse
    #: than ten of twenty rows, because the model will try to read it.
    max_items: int = 50


def render(result: ToolResult, budget: ResultBudget | None = None) -> ToolResult:
    """Put a result into the shape and size the model receives.

    Trimming happens here and nowhere else, so a tool cannot forget to do it
    and a new tool gets it for free.
    """
    cap = budget or ResultBudget()
    if not result.ok:
        # A failure is a sentence and a handful of suggestions; it has never
        # needed trimming, and cutting the recovery hint would defeat it.
        return ToolResult(
            ok=False,
            failure=result.failure,
            message=result.message,
            nearest=result.nearest,
            tokens=estimate_tokens(as_text(result)),
        )
    data, cut = _trim(result.data, cap)
    shaped = ToolResult(
        ok=True,
        data=data,
        truncated=cut or result.truncated,
        more=result.more,
    )
    return ToolResult(
        ok=True,
        data=shaped.data,
        truncated=shaped.truncated,
        more=shaped.more,
        tokens=estimate_tokens(as_text(shaped)),
    )


def _trim(data: Any, cap: ResultBudget) -> tuple[Any, bool]:
    """Cut a payload to size, by whole items where it is a list."""
    if isinstance(data, list):
        kept = list(data[: cap.max_items])
        cut = len(kept) < len(data)
        while kept and estimate_tokens(_dump(kept)) > cap.max_tokens:
            kept.pop()
            cut = True
        return kept, cut
    text = _dump(data)
    limit = cap.max_tokens * 4
    if len(text) <= limit:
        return data, False
    if isinstance(data, str):
        return data[:limit], True
    # A dict too big to send whole is returned as text rather than as a
    # half-parsed object: a truncated JSON object reads as valid and is not.
    return text[:limit], True


def _dump(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, default=str)
    except (TypeError, ValueError):
        return str(value)


def as_text(result: ToolResult) -> str:
    """The result as the model sees it.

    Deliberately terse and uniform. A model reads a hundred of these in a
    long run, and every token of ceremony is a token not spent on the page.
    """
    if not result.ok:
        parts = [
            f"FAILED ({result.failure.value if result.failure else 'error'}): {result.message}"
        ]
        if result.nearest:
            parts.append("Nearest matches: " + ", ".join(result.nearest))
        if result.failure:
            parts.append(_RECOVERY[result.failure])
        return "\n".join(parts)
    parts = [_dump(result.data)]
    if result.truncated:
        parts.append(
            "[cut to fit; ask for the rest with "
            + (f"`{result.more}`" if result.more else "a narrower query")
            + "]"
        )
    return "\n".join(parts)


# --------------------------------------------------------------------------- #
# What the agent is told about its own budget
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class RunBudget:
    steps_used: int
    max_steps: int
    seconds_left: int
    usd_spent: float
    max_usd: float


def budget_note(budget: RunBudget) -> str:
    """The system note injected each turn.

    An agent that knows it has six steps left behaves differently from one
    that does not: it stops exploring and converges. The plan calls for a
    budget "the model sees and paces itself against"; this is that, and it
    goes in as a mid-run system message rather than in the cached prefix, so
    it never breaks the cache.
    """
    steps_left = max(0, budget.max_steps - budget.steps_used)
    money_left = max(0.0, budget.max_usd - budget.usd_spent)
    urgency = ""
    if steps_left <= 5 or budget.seconds_left <= 120 or money_left <= 0.1 * budget.max_usd:
        urgency = " Wrap up now: finish with what you have rather than starting anything new."
    return (
        f"Budget: {steps_left} of {budget.max_steps} steps left, "
        f"{budget.seconds_left}s left, ${money_left:.2f} of ${budget.max_usd:.2f} left.{urgency}"
    )


@dataclass
class Scratchpad:
    """Facts the run must not lose.

    Survives context clearing and compaction, because the thing a long run
    most needs to keep - the twelve AWBs it has collected so far - is exactly
    what a summariser throws away.
    """

    entries: dict[str, str] = field(default_factory=dict)

    def write(self, key: str, value: str) -> None:
        self.entries[key] = value

    def lines(self) -> tuple[str, ...]:
        return tuple(f"{k}: {v}" for k, v in self.entries.items())
