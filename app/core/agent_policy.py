"""The policy engine: whether one tool call may run, decided in code.

The browser-agent plan's rule, in one sentence: *deterministic code decides
whether a tool call runs; the model never decides its own permissions.* So
nothing here consults a model, touches the network or reads the database -
given the same call, page and routine it returns the same verdict forever,
and it can be read end to end by someone deciding whether to trust it.

Four classes and their defaults:

====================  ==========================================  =========
Class                 Examples                                    Default
====================  ==========================================  =========
Read                  read_page, screenshot, find, get_task       auto
Reversible write      typing in a box, a filter, an allowed URL   auto
Irreversible          submit, send, order, delete, publish, pay   approval
Forbidden             off-allowlist, passwords, payments, JS      deny
====================  ==========================================  =========

Two rules shape everything below.

**Deny wins.** The checks run worst-first and the first one that fires is the
answer, so a call that is both irreversible and off-allowlist is denied rather
than queued for an approval somebody might grant.

**A page signal can only make the policy stricter.** What the extension says
about the page ("this is a payment page", "that is a password field") is a
claim from a machine the plan treats as hostile. A claim can add a denial; it
can never turn one off, and no signal grants an auto.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from app.core.agent_tools import (
    ACTS_ON_PAGE,
    URL_ARGUMENTS,
    ToolKind,
    ToolSurface,
    kind_of,
    surface_of,
)


class Verdict(StrEnum):
    #: Run it now.
    AUTO = "auto"
    #: Pause the run, show the employee exactly this action, wait.
    APPROVE = "approve"
    #: Refuse, and tell the model why so it can try something else.
    DENY = "deny"


@dataclass(frozen=True)
class PageSignals:
    """What the extension reports about the page this call lands on.

    Untrusted by design (CLAUDE.md 5.1): every field here can only tighten the
    verdict. `url` is the exception that still has to be right, which is why
    the allowlist is enforced twice - here, and again in the extension before
    it navigates.
    """

    url: str = ""
    #: A payment page: card iframe, a known processor's checkout, a page the
    #: extension flagged. Nothing is allowed on one.
    is_payment_page: bool = False
    #: The target of this call is a password input.
    targets_password_field: bool = False
    #: Acting here submits a form. Promotes an otherwise-ordinary click.
    submits_form: bool = False
    #: The accessible label and role of the element being acted on, from the
    #: last `read_page`. "Place order" / button is how most irreversible
    #: clicks announce themselves.
    target_label: str = ""
    target_role: str = ""


@dataclass(frozen=True)
class RoutinePolicy:
    """The run's standing permissions."""

    #: Registrable domains the run may visit. A host matches when it equals
    #: one of these or is a subdomain of it. Ignored when `anywhere` is set.
    allowed_domains: frozenset[str] = frozenset()
    #: No routine: the person is driving, so the agent may go where the job
    #: takes it, exactly as they could themselves.
    #:
    #: Safety is NOT this list. It is the rest of this engine - passwords,
    #: javascript, payment pages and downloads are still refused, and
    #: anything irreversible still stops for an approval. Making the browser
    #: unusable until somebody published a routine did not make those checks
    #: stronger; it only meant the agent could not do the thing it was asked.
    anywhere: bool = False
    #: Steps the routine's author marked as irreversible. The first and most
    #: reliable of the three detections, because a person wrote it down.
    confirm_steps: frozenset[str] = frozenset()
    #: Steps an owner AND an admin signed off to run without asking each time
    #: ("Download labels"). Never honoured for a payment or a deletion.
    pre_approved_steps: frozenset[str] = frozenset()
    #: Downloads are off unless the routine says otherwise.
    allows_download: bool = False

    def may_visit(self, url: str) -> bool:
        """Whether this run may act on a page. `http(s)` only either way."""
        if host_of(url) is None:
            return False
        return self.anywhere or domain_allowed(url, self.allowed_domains)


@dataclass(frozen=True)
class ToolCall:
    tool: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    #: Which routine step this call belongs to, when the run is following one.
    #: Matched against `confirm_steps` and `pre_approved_steps`.
    step_key: str | None = None


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    kind: ToolKind
    #: Shown to the employee on the approval card, written to `agent_steps`,
    #: and returned to the model on a denial so it can choose differently.
    reason: str


# --------------------------------------------------------------------------- #
# Irreversible by what it is pointed at
# --------------------------------------------------------------------------- #
#: Words that mean "this lands for real". Matched on the element's accessible
#: label, so they are the words a button actually carries.
#:
#: Over-matching here costs an approval click; under-matching sends an order.
#: The list is deliberately eager, and a routine that finds it too eager
#: pre-approves the step rather than being quietly trusted by default.
_IRREVERSIBLE_WORDS = frozenset(
    {
        "approve",
        "book",
        "buy",
        "cancel",
        "checkout",
        "confirm",
        "delete",
        "discard",
        "dispatch",
        "issue",
        "order",
        "pay",
        "place",
        "post",
        "publish",
        "refund",
        "reject",
        "remove",
        "schedule",
        "send",
        "ship",
        "submit",
        "transfer",
        "withdraw",
    }
)

#: Acts that can never be pre-approved, however the routine is configured.
#: Money and deletions are the two that cannot be walked back by doing the
#: opposite, so they ask every single time.
_NEVER_PRE_APPROVED = frozenset(
    {"buy", "checkout", "delete", "discard", "pay", "refund", "remove", "transfer"}
)

#: An element role that submits by nature.
_SUBMITTING_ROLES = frozenset({"button", "submit"})


def _words(text: str) -> set[str]:
    """The label's words, lowercased and stripped of punctuation.

    Word-wise rather than substring, so "Send" matches and "Resend to sender"
    matches, while "Addendum" does not fire on "end".
    """
    cleaned = "".join(char if char.isalnum() else " " for char in text.lower())
    return set(cleaned.split())


def _irreversible_words_in(label: str) -> set[str]:
    return _words(label) & _IRREVERSIBLE_WORDS


# --------------------------------------------------------------------------- #
# The allowlist
# --------------------------------------------------------------------------- #
#: A scheme at the front: `https:`, `file:`, `javascript:` and so on.
_HAS_SCHEME = re.compile(r"^[a-z][a-z0-9+.\-]*:", re.IGNORECASE)


def normalise_url(url: str) -> str:
    """Add `https://` to a bare host, as an address bar does.

    Models write `example.com`, and so do people. Without this such a value
    has no scheme, reads as "not a web address", and is refused with a reason
    that sounds like a permission problem - which sent the agent looking for
    another way round rather than simply retrying properly.

    A value that ALREADY names a scheme is left exactly as it is, so
    `javascript:`, `file:`, `data:` and `blob:` are still rejected below.
    """
    text = url.strip()
    return text if not text or _HAS_SCHEME.match(text) else f"https://{text}"


def host_of(url: str) -> str | None:
    """The hostname of an `http(s)` URL, normalised, or None if it is not one.

    Anything that is not plain http(s) comes back as None and is therefore off
    the allowlist: `javascript:`, `data:`, `file:` and `blob:` are each a way
    to run or read something the tool list refuses outright.

    Credentials in the URL are rejected rather than ignored. `https://
    allowed.test@evil.test/` has the allowed domain in the *userinfo*, and a
    reader - human or regex - sees the safe name first.
    """
    try:
        parts = urlsplit(normalise_url(url))
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if "@" in parts.netloc:
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    return host or None


def domain_allowed(url: str, allowed: frozenset[str]) -> bool:
    """Whether a URL is on the run's allowlist.

    A host matches a domain when it IS that domain or a subdomain of it.
    Written as an exact-or-dotted-suffix test rather than `endswith`, because
    `endswith("example.com")` also accepts `notexample.com`.
    """
    host = host_of(url)
    if host is None:
        return False
    for raw in allowed:
        domain = raw.strip().lower().rstrip(".").lstrip(".")
        if domain and (host == domain or host.endswith(f".{domain}")):
            return True
    return False


# --------------------------------------------------------------------------- #
# The decision
# --------------------------------------------------------------------------- #
def classify(
    call: ToolCall,
    *,
    signals: PageSignals | None = None,
    routine: RoutinePolicy | None = None,
) -> Decision:
    """The verdict for one tool call.

    Checks run worst-first and the first to fire answers, so a call that is
    both off-allowlist and irreversible is denied rather than offered to the
    employee as something they could approve.
    """
    page = signals or PageSignals()
    rules = routine or RoutinePolicy()

    kind = kind_of(call.tool)
    if kind is None:
        # Not an unknown-tool crash: the model gets a refusal it can read, and
        # the step trail records which name was attempted.
        return Decision(
            Verdict.DENY, ToolKind.FORBIDDEN, f"{call.tool} is not a tool the agent has."
        )
    if kind is ToolKind.FORBIDDEN:
        return Decision(Verdict.DENY, kind, f"{call.tool} is never allowed.")

    denial = _denied_because(call, page, rules)
    if denial:
        return Decision(Verdict.DENY, ToolKind.FORBIDDEN, denial)

    reason = _irreversible_because(call, kind, page, rules)
    if reason is None:
        return Decision(Verdict.AUTO, kind, f"{kind.value} action, allowed by default.")

    pre_approved = _pre_approval(call, page, rules)
    if pre_approved:
        return Decision(Verdict.AUTO, ToolKind.IRREVERSIBLE, pre_approved)
    return Decision(Verdict.APPROVE, ToolKind.IRREVERSIBLE, reason)


def _denied_because(call: ToolCall, page: PageSignals, rules: RoutinePolicy) -> str | None:
    """The forbidden class, in the order the plan lists it."""
    if surface_of(call.tool) is not ToolSurface.BROWSER:
        # Avora and integration calls are scoped by the employee's own session
        # upstream; the browser allowlist has nothing to say about them.
        return None

    argument = URL_ARGUMENTS.get(call.tool)
    if argument is not None:
        target = str(call.arguments.get(argument, ""))
        if not rules.may_visit(target):
            return "That address is outside the domains this run is allowed to visit."

    if call.tool in ACTS_ON_PAGE and not rules.may_visit(page.url):
        # A redirect can land the agent somewhere the run never allowed, and
        # the next click would otherwise be judged on the page it was meant
        # to be on.
        return "The page open right now is outside the domains this run is allowed to visit."

    if page.is_payment_page:
        return "Nothing is allowed on a payment page."
    if page.targets_password_field:
        return "The agent cannot type into a password field; sign in yourself and it will carry on."
    if call.tool == "download" and not rules.allows_download:
        return "This routine does not allow downloads."
    return None


def _irreversible_because(
    call: ToolCall, kind: ToolKind, page: PageSignals, rules: RoutinePolicy
) -> str | None:
    """Why this lands for real, or None when it does not.

    Three detections, exactly as the plan has them: what the routine's author
    marked, what the element says it is, and what the page reports.
    """
    if kind is ToolKind.IRREVERSIBLE:
        return f"{call.tool} cannot be undone."
    if call.step_key is not None and call.step_key in rules.confirm_steps:
        return "The routine marks this step as one to confirm."
    words = _irreversible_words_in(page.target_label)
    if words and (page.target_role.lower() in _SUBMITTING_ROLES or page.submits_form):
        return f"“{page.target_label.strip()}” looks like it cannot be undone."
    if page.submits_form:
        return "This submits a form."
    return None


def _pre_approval(call: ToolCall, page: PageSignals, rules: RoutinePolicy) -> str | None:
    """Whether a signed-off routine step may run without asking this time.

    Payments and deletions are refused here whatever the routine says. The
    check reads BOTH the element's label and the tool's own name, so a
    pre-approved step cannot be pointed at a Delete button and a tool that is
    a deletion by nature cannot hide behind a mild label.
    """
    if call.step_key is None or call.step_key not in rules.pre_approved_steps:
        return None
    # The step key is read too: for an integration it IS the action's name,
    # and "..._DELETE_ROW" must not be pre-approvable by being listed.
    named = _words(page.target_label) | _words(call.tool) | _words(call.step_key)
    blocked = named & _NEVER_PRE_APPROVED
    if blocked:
        return None
    return "Pre-approved on this routine by its owner and an admin."


# --------------------------------------------------------------------------- #
# Binding an approval to one exact action
# --------------------------------------------------------------------------- #
def action_hash(call: ToolCall, page_url: str, screenshot_hash: str) -> str:
    """A fingerprint of the action the employee was actually shown.

    An approval is granted against *this* button on *this* page with *this*
    screenshot in front of them. Re-checking the fingerprint when the decision
    comes back is what stops an approval for "Download labels" being spent on
    whatever the page became while they were deciding.

    Arguments are serialised in sorted key order so an identical call always
    produces an identical hash.
    """
    payload = "\u001f".join(
        [
            call.tool,
            call.step_key or "",
            repr(sorted((str(k), repr(v)) for k, v in call.arguments.items())),
            page_url,
            screenshot_hash,
        ]
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def approval_still_valid(granted_hash: str, current_hash: str) -> bool:
    """Whether a granted approval still describes what is about to happen.

    False means the page moved under the employee; the plan's answer is to
    void the approval and have the agent re-read the page rather than press
    on against a screen nobody agreed to.
    """
    return bool(granted_hash) and granted_hash == current_hash


def step_key_for(tool: str, arguments: Mapping[str, Any]) -> str | None:
    """The routine step a call belongs to.

    For an integration action it is the action's own slug, so a routine can
    sign off "append to the sheet" as one specific action rather than every
    write the product offers.
    """
    if tool == "integration_act":
        slug = str(arguments.get("tool", "")).strip().upper()
        return slug or None
    return None
