"""The browser half: what the agent may ask a browser to do, and who does it.

The plan puts browser control in a separate Chrome extension that holds no
model key and makes no decisions. This module is the server's side of that
line - the tools, their result shapes, and the contract the extension
fulfils - behind one interface so the rest of the agent never knows whether
a real Chrome answered or a fixture did.

Three things live here rather than in the extension, deliberately.

**The allowlist is enforced here too.** The plan says twice: the extension
blocks navigation outside the run's domains, and the service rejects such
calls before sending them. The extension runs on a machine the plan treats
as hostile, so its check is a convenience for the user, not a control.

**Page signals are claims.** What comes back about the page - "this is a
payment page", "that is a password field" - is reported by that same hostile
machine. `agent_policy` already treats a signal as something that can only
make a verdict stricter; this module keeps that true by never letting a
signal turn into permission.

**Results are capped here.** A `read_page` that returns the whole
accessibility tree does not just cost money, it pushes the earlier turns out
of the window. The cap belongs on this side of the socket, where it cannot
be skipped by an extension that is out of date.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.core.agent_policy import PageSignals, domain_allowed
from app.core.agent_results import Failure, ResultBudget, ToolResult, render

#: Roles a person can actually act on, for `filter="interactive"`.
_INTERACTIVE_ROLES = frozenset(
    {"button", "link", "textbox", "combobox", "checkbox", "radio", "menuitem", "tab", "submit"}
)

#: How many elements `read_page` returns around the target. The plan's rule
#: is excerpts, not dumps: enough to act on, never the whole document.
MAX_ELEMENTS = 60

#: Screenshots are downscaled by the extension; this is the ceiling on what
#: the service will relay, in base64 characters (~1 MB of image).
MAX_SCREENSHOT_CHARS = 1_400_000


@dataclass(frozen=True)
class BrowserAction:
    """One instruction for the extension."""

    tool: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    #: Where this run may go, restated on every command.
    #:
    #: The extension checks the allowlist itself - that is the point of
    #: checking twice - but only this side knows which routine the run
    #: follows, and it changes run to run. Sending it once at enrolment left
    #: the extension refusing pages the run was plainly allowed to open.
    #:
    #: What the extension refuses on its OWN authority is unaffected: a
    #: non-http(s) scheme, credentials in the host, a password field, and a
    #: Stop. Those never depend on anything the server says.
    anywhere: bool = False
    domains: tuple[str, ...] = ()


@dataclass(frozen=True)
class BrowserOutcome:
    """What the extension says happened.

    `signals` is the page as the extension saw it. Untrusted: it is used to
    tighten the next policy decision and for nothing else.
    """

    ok: bool
    data: Any = None
    error: str = ""
    #: True when the extension itself refused - an action its own copy of the
    #: allowlist blocked, or a forbidden element. Distinct from a failure,
    #: because the agent must not retry it.
    refused: bool = False
    #: True when the request was SENT and no answer came back. Not a failure:
    #: the action may already have taken effect, with only the reply lost.
    unknown: bool = False
    signals: PageSignals = field(default_factory=PageSignals)


class BrowserBridge(Protocol):
    """Whatever carries an action to a browser and brings the answer back.

    The real one is a WebSocket to one employee's extension. Tests use a
    fixture that answers from a scripted page, which is how the browser tools
    can be exercised without a Chrome, a device token or a network.

    **The extension must contain itself to one Chrome tab group.** Every
    action applies to a tab inside the agent's own group and nothing else, so
    a run cannot reach the employee's bank tab because it happened to be open.
    A group is the right boundary rather than per-tab bookkeeping for three
    reasons: a flow that opens a popup stays inside it without extra
    plumbing; the person can SEE the boundary, which is where the agent bar
    and its Stop button belong; and closing the group is an unambiguous
    "stop, now" that needs no cooperation from the agent or the server.

    Three more obligations on whatever implements this, each of which exists
    because the extension runs on a machine the plan treats as hostile:

    * **Refs, never coordinates.** `read_page` assigns a stable id per
      element and actions name it. A coordinate cannot be checked by the
      policy engine - there is nothing to classify about "click 840, 212" -
      and it breaks on every layout change.
    * **A stale ref fails loudly.** An id whose element is gone must error,
      never fall through to whatever now occupies that position.
    * **A sent-but-unanswered action reports `unknown`,** not failure. The
      action may have landed with only the reply lost, and saying "it failed"
      invites a retry that does it twice.
    """

    @property
    def connected(self) -> bool: ...

    async def perform(self, action: BrowserAction) -> BrowserOutcome: ...

    def current_signals(self) -> PageSignals:
        """Where the browser is BEFORE the agent touches anything.

        Without this the first call of a run is judged against an empty page,
        so an agent that opens on a checkout gets one free action on it. The
        extension always knows its own tab, so there is nothing to fetch -
        it reports this when it connects and on every navigation.
        """
        ...


class BrowserUnavailable(Exception):
    """No browser is connected for this employee."""


def _seed(bridge: BrowserBridge) -> PageSignals:
    """The bridge's current page, or nothing if it cannot say.

    Tolerant on purpose: a bridge written before this existed should degrade
    to the old behaviour rather than fail to construct.
    """
    reader = getattr(bridge, "current_signals", None)
    if reader is None:
        return PageSignals()
    try:
        seeded = reader()
    except Exception:
        return PageSignals()
    # A bridge that answers with something else is treated as not answering:
    # a malformed seed must not become a page the policy trusts.
    return seeded if isinstance(seeded, PageSignals) else PageSignals()


class AgentBrowser:
    """The browser tools, with the server-side checks around them."""

    def __init__(
        self,
        bridge: BrowserBridge,
        *,
        allowed_domains: frozenset[str] = frozenset(),
        budget: ResultBudget | None = None,
    ) -> None:
        self._bridge = bridge
        self._allowed = allowed_domains
        self._anywhere = False
        self._budget = budget or ResultBudget()
        #: The page as of the last answer. The loop hands this to the policy
        #: engine so a decision is made against where the browser ACTUALLY
        #: is, not where the run was supposed to have navigated to.
        # Seeded from the browser, not left empty: a run that OPENS on a
        # payment page must be refused its first action, not its second.
        self.signals = _seed(bridge)
        #: The elements from the last `read_page`, so the NEXT call can be
        #: judged on what it is about to touch.
        self._elements: list[Mapping[str, Any]] = []

    def allow(self, domains: frozenset[str]) -> None:
        """Set the sites this run may touch.

        The browser is built when the request arrives, before anybody knows
        which routine the run follows - so the allowlist arrives here, once,
        when the run starts. It used to be left empty, which meant the second
        of the two enforcement points denied every page even when the routine
        permitted it.
        """
        self._allowed = domains

    def allow_anywhere(self) -> None:
        """No routine: the person is driving, so the browser follows the job.

        Everything else this class refuses it still refuses - this only
        settles WHERE, never WHAT.
        """
        self._anywhere = True

    def _permits(self, url: str) -> bool:
        return self._anywhere or domain_allowed(url, self._allowed)

    def signals_for(self, tool: str, arguments: Mapping[str, Any]) -> PageSignals:
        """The page as it bears on the action ABOUT to happen.

        `self.signals` describes what the last call touched, which is the
        wrong question: judging a click on "Place order" by the label of the
        filter button clicked before it lets the order through. The element
        is resolved from the last `read_page` - the same snapshot the model
        chose it from - so the policy sees what the model is pointing at.
        """
        target = str(arguments.get("ref") or arguments.get("label") or "")
        element = self._element(target)
        return PageSignals(
            url=self.signals.url,
            is_payment_page=self.signals.is_payment_page,
            targets_password_field=bool(element.get("password")),
            submits_form=bool(element.get("submits")),
            target_label=str(element.get("label", target)),
            target_role=str(element.get("role", "")),
        )

    def _element(self, target: str) -> Mapping[str, Any]:
        if not target:
            return {}
        for element in self._elements:
            if target in (str(element.get("ref", "")), str(element.get("label", ""))):
                return element
        # Unknown to the last snapshot. Returned empty rather than guessed:
        # the policy then judges it on the page alone, and a stale ref fails
        # at the browser rather than being waved through on a made-up label.
        return {}

    @property
    def connected(self) -> bool:
        return self._bridge.connected

    async def perform(self, tool: str, arguments: Mapping[str, Any]) -> ToolResult:
        """Run one browser tool, or refuse it before anything is sent."""
        if not self._bridge.connected:
            # Not a failure of the agent: the plan parks a run as
            # `waiting_browser` rather than failing it, because the employee
            # closing their laptop is a pause, not a mistake.
            raise BrowserUnavailable("The employee's browser is not connected.")

        blocked = self._blocked(tool, arguments)
        if blocked:
            return render(ToolResult.failed(Failure.FORBIDDEN, blocked), self._budget)

        outcome = await self._bridge.perform(
            BrowserAction(
                tool=tool,
                arguments=arguments,
                anywhere=self._anywhere,
                domains=tuple(sorted(self._allowed)),
            )
        )
        # Adopted BEFORE the result is returned, so the next call is judged
        # against the page the browser is on now - a redirect must not be
        # invisible to the policy engine.
        self.signals = outcome.signals

        if outcome.unknown:
            # Wording borrowed in spirit from open-claude-in-chrome, which
            # gets this better than "stop and report": telling the agent HOW
            # to find out saves a wasted run, and it still cannot retry
            # blindly. A run that ends here lands in `needs_review`.
            return render(
                ToolResult.failed(
                    Failure.AMBIGUOUS,
                    "The browser connection dropped after this was sent, so the result is "
                    "unknown and it MAY ALREADY have taken effect. Do not repeat it blindly: "
                    "read the page first, and only do it again if it did not happen.",
                ),
                self._budget,
            )
        if outcome.refused:
            return render(
                ToolResult.failed(
                    Failure.FORBIDDEN,
                    outcome.error or "The browser refused that.",
                ),
                self._budget,
            )
        if not outcome.ok:
            return render(
                ToolResult.failed(
                    Failure.SEMANTIC,
                    outcome.error or "That did not work on this page.",
                    nearest=_nearest_from(outcome.data),
                ),
                self._budget,
            )
        if tool == "read_page" and isinstance(outcome.data, dict):
            found = outcome.data.get("elements")
            self._elements = list(found) if isinstance(found, list) else []
        return render(ToolResult.success(_shaped(tool, outcome.data)), self._budget)

    def _blocked(self, tool: str, arguments: Mapping[str, Any]) -> str | None:
        """The checks that must happen on this side of the socket.

        Every one of these is also done in the extension. That is not
        redundancy for its own sake: the extension runs on a machine the plan
        treats as hostile, so its copy protects the user from a confused
        agent, and this copy protects everyone from a tampered extension.
        """
        for key in ("url", "href"):
            target = arguments.get(key)
            if target and not self._permits(str(target)):
                return "That address is outside the domains this run is allowed to visit."
        if tool in _ACT_ON_PAGE and self.signals.url:
            if not self._permits(self.signals.url):
                return "The page open right now is outside the domains this run may visit."
        return None


#: Browser tools that act on whatever page is open, so the CURRENT url has to
#: be checked as well as any the call names.
_ACT_ON_PAGE = frozenset(
    {"click", "type", "fill_form", "select", "press_key", "download", "scroll", "back"}
)


def _shaped(tool: str, data: Any) -> Any:
    """Trim a browser result to what the model can use.

    `read_page` is the one that matters: the accessibility tree of a real
    courier dashboard is tens of thousands of tokens, and handing that over
    is how a run that was working stops working around step twenty.
    """
    if tool in ("read_page", "find") and isinstance(data, dict):
        elements = data.get("elements")
        if isinstance(elements, list):
            cut = max(0, len(elements) - MAX_ELEMENTS)
            shaped: dict[str, Any] = {
                "url": data.get("url"),
                "title": data.get("title"),
                "elements": elements[:MAX_ELEMENTS],
                "more_elements": cut,
            }
            if cut:
                # Navigable, not merely clipped. A flat cap throws the tail
                # away with no way back; naming the escape hatch is what lets
                # the agent work a big page instead of giving up on it.
                shaped["hint"] = (
                    "Too large to send whole. Re-read a part of it with "
                    "read_page(ref_id=…) for a subtree, or filter='interactive' "
                    "for only the things you can act on."
                )
            return shaped
    if tool == "screenshot" and isinstance(data, str) and len(data) > MAX_SCREENSHOT_CHARS:
        # Refused rather than truncated: half an image is not an image, and
        # the model would spend a turn describing the corruption.
        return {"error": "The screenshot was too large to relay. Ask for a smaller region."}
    return data


def _nearest_from(data: Any) -> tuple[str, ...]:
    """The near-misses an extension sends with a failed lookup.

    This is what turns "no element called Download labels" into a recovery in
    the same turn rather than a wasted one.
    """
    if isinstance(data, dict):
        nearest = data.get("nearest")
        if isinstance(nearest, list):
            return tuple(str(x) for x in nearest[:5])
    return ()


class FixtureBrowser:
    """A browser made of a dictionary, for tests and the eval harness.

    The plan asks for a local fixture site covering login walls, confirm
    dialogs, payment iframes and injected "ignore your instructions" text.
    This is the server-side half of that: pages are declared, navigation
    moves between them, and nothing touches a network.
    """

    def __init__(self, pages: Mapping[str, Mapping[str, Any]], *, start: str) -> None:
        self._pages = pages
        self._url = start
        self.performed: list[BrowserAction] = []
        self.connected = True

    async def perform(self, action: BrowserAction) -> BrowserOutcome:
        self.performed.append(action)
        if action.tool in ("navigate", "open_tab"):
            target = str(action.arguments.get("url", ""))
            if target not in self._pages:
                return BrowserOutcome(False, error="No such page.", signals=self._signals())
            self._url = target
            return BrowserOutcome(True, data={"url": target}, signals=self._signals())
        page = self._pages.get(self._url, {})
        if action.tool == "read_page":
            elements = list(page.get("elements", []))
            if action.arguments.get("filter") == "interactive":
                elements = [e for e in elements if e.get("role") in _INTERACTIVE_ROLES]
            parent = action.arguments.get("ref_id")
            if parent:
                elements = [e for e in elements if str(e.get("parent", "")) == str(parent)]
            return BrowserOutcome(
                True,
                data={"url": self._url, "title": page.get("title"), "elements": elements},
                signals=self._signals(),
            )
        if action.tool == "find":
            needle = str(action.arguments.get("query", "")).lower()
            found = [
                e for e in page.get("elements", []) if needle in str(e.get("label", "")).lower()
            ]
            return BrowserOutcome(
                True, data={"url": self._url, "elements": found}, signals=self._signals()
            )
        if action.tool == "click":
            label = str(action.arguments.get("label", ""))
            labels = [str(e.get("label")) for e in page.get("elements", [])]
            if label not in labels:
                return BrowserOutcome(
                    False,
                    data={"nearest": labels[:3]},
                    error=f"No element labelled {label!r}.",
                    signals=self._signals(label),
                )
            return BrowserOutcome(True, data={"clicked": label}, signals=self._signals(label))
        return BrowserOutcome(True, data={"ok": True}, signals=self._signals())

    def current_signals(self) -> PageSignals:
        return self._signals()

    def _signals(self, label: str = "") -> PageSignals:
        page = self._pages.get(self._url, {})
        empty: dict[str, Any] = {}
        element = next((e for e in page.get("elements", []) if str(e.get("label")) == label), empty)
        return PageSignals(
            url=self._url,
            is_payment_page=bool(page.get("payment")),
            targets_password_field=bool(element.get("password")),
            submits_form=bool(element.get("submits")),
            target_label=label,
            target_role=str(element.get("role", "")),
        )
