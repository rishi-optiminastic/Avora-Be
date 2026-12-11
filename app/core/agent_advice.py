"""What an approval card says: the action in plain words, and a recommendation.

The card used to show `integration_act({"tool": "GOOGLESHEETS_...", ...})` and
leave the person to work out what that meant and whether it was safe. People
faced with that either refuse everything or allow everything, and both defeat
the point of asking.

So the card gets a sentence, the details as a short list, and advice with a
risk level. The advice is RULES, not a model's opinion: it is derived from
what kind of action this is, the same way every time, so it cannot be talked
into calling a deletion safe. It informs the decision; it never makes it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class Risk(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass(frozen=True)
class ApprovalBrief:
    #: One sentence saying what will happen.
    title: str
    risk: Risk
    #: What to check, and what we would do.
    advice: str
    #: The arguments worth reading, as label and value.
    details: tuple[tuple[str, str], ...]
    #: The product this acts on, for its logo. Empty for Avora and the browser.
    app: str


_MAX_DETAILS = 6
_MAX_VALUE = 220

#: Words in an action's name, worst first, and what each one means for the
#: person deciding. The first match wins, so "DELETE" outranks "UPDATE".
_RULES: tuple[tuple[frozenset[str], Risk, str, str], ...] = (
    (
        frozenset({"delete", "remove", "trash", "purge", "cancel", "revoke"}),
        Risk.HIGH,
        "Remove something in",
        "This removes something and may not be recoverable. Decline unless you are sure it is "
        "the right item.",
    ),
    (
        frozenset({"pay", "refund", "charge", "transfer", "purchase", "buy", "checkout"}),
        Risk.HIGH,
        "Move money in",
        "This moves money. Check the amount and who it goes to before allowing it.",
    ),
    (
        frozenset({"send", "reply", "post", "publish", "message", "invite", "share", "forward"}),
        Risk.MEDIUM,
        "Send something from",
        "This goes to other people and cannot be unsent. Read the recipient and the wording "
        "above; allow it if both are right.",
    ),
    (
        frozenset({"update", "edit", "patch", "modify", "rename", "move", "replace", "set"}),
        Risk.MEDIUM,
        "Change something in",
        "This changes something that already exists. Check it is the right item and the new "
        "value is what you want.",
    ),
    (
        frozenset({"append", "create", "add", "insert", "draft", "upload", "new"}),
        Risk.LOW,
        "Add something to",
        "This only adds something new; nothing existing is changed. Safe to allow if the "
        "details above match what you asked for.",
    ),
)

_AVORA: dict[str, tuple[str, Risk, str]] = {
    "add_task_comment": (
        "Post a comment on a task",
        Risk.LOW,
        "Your teammates on the task will see it. Allow it if the wording is right.",
    ),
    "set_task_status": (
        "Change a task's status",
        Risk.LOW,
        "The status can be changed back at any time. Allow it if it is the right task.",
    ),
    "complete_task": (
        "Mark a task as done",
        Risk.LOW,
        "The task can be reopened. Allow it if the work really is finished.",
    ),
}

_BROWSER = {"click": "Press a button", "type": "Type into a field", "fill_form": "Fill in a form"}


def _words(text: str) -> set[str]:
    cleaned = "".join(char if char.isalnum() else " " for char in text.lower())
    return set(cleaned.split())


def _pretty(key: str) -> str:
    return key.replace("_", " ").strip().capitalize()


def _value(raw: Any) -> str:
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    return text if len(text) <= _MAX_VALUE else text[: _MAX_VALUE - 1] + "…"


def _details(arguments: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    rows = [(_pretty(key), _value(value)) for key, value in arguments.items() if value != ""]
    return tuple(rows[:_MAX_DETAILS])


def _product(slug: str) -> str:
    """`GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND` -> `googlesheets`."""
    return slug.split("_", 1)[0].lower()


def _integration(arguments: dict[str, Any]) -> ApprovalBrief:
    slug = str(arguments.get("tool", "")).upper()
    inner = arguments.get("arguments")
    payload = inner if isinstance(inner, dict) else {}
    app = _product(slug)
    words = _words(slug)
    for trigger, risk, verb, advice in _RULES:
        if words & trigger:
            return ApprovalBrief(f"{verb} {app.title()}", risk, advice, _details(payload), app)
    # An action we cannot place is treated as one that changes something.
    return ApprovalBrief(
        f"Make a change in {app.title()}",
        Risk.MEDIUM,
        "We could not tell exactly what kind of change this is. Read the details above and "
        "allow it only if they match what you asked for.",
        _details(payload),
        app,
    )


def brief_for(tool: str, arguments_redacted: str) -> ApprovalBrief:
    """The card for one pending action. Never raises: a card that failed to
    build would leave the person approving blind, so anything unreadable
    falls back to a cautious generic one."""
    try:
        parsed = json.loads(arguments_redacted or "{}")
    except ValueError:
        parsed = {}
    arguments: dict[str, Any] = parsed if isinstance(parsed, dict) else {}

    if tool == "integration_act":
        return _integration(arguments)
    if tool in _AVORA:
        title, risk, advice = _AVORA[tool]
        return ApprovalBrief(title, risk, advice, _details(arguments), "")
    if tool in _BROWSER:
        return ApprovalBrief(
            f"{_BROWSER[tool]} on a web page",
            Risk.MEDIUM,
            "This submits or confirms something on a website, which usually cannot be undone "
            "from here. Look at the page in the agent's tab before allowing it.",
            _details(arguments),
            "",
        )
    return ApprovalBrief(
        tool.replace("_", " ").capitalize(),
        Risk.MEDIUM,
        "Read the details above and allow it only if they match what you asked for.",
        _details(arguments),
        "",
    )
