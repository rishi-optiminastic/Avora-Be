"""The browser gateway: which extension is connected, and how it is trusted.

One process holds the sockets. A run that needs a browser asks the registry
for its employee's connection and gets a `BrowserBridge`; if nobody is
connected the run parks as `waiting_browser` rather than failing.

The extension is **hostile by assumption** (CLAUDE.md 5.1), so this module is
mostly about not believing it:

* A message is accepted only with a valid HMAC over its exact bytes, using
  the secret derived from the device's own token - so one employee's
  extension cannot speak for another.
* The sequence must be strictly greater than the last one seen. A replayed
  frame is dropped, which is what stops a captured "the click succeeded"
  from being re-used to make an action look done.
* Revoking a device ends its socket at once; the plan says a kill switch
  that takes effect next time is not a kill switch.
* Nothing the extension says can widen what it may do. It reports a page;
  the policy engine decides, and a report can only make a verdict stricter.

The registry is per-process and deliberately not shared. The plan's answer
to scaling is to route a run to the instance holding that employee's socket
(sticky by employee, Redis pub/sub between instances) rather than to
synchronise socket state - a socket cannot be shared anyway.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.core.agent_policy import PageSignals
from app.core.security import verify_hmac_sha256
from app.services.agent_browser import BrowserAction, BrowserOutcome

logger = logging.getLogger(__name__)

#: How long one browser action may take before the run stops waiting. A real
#: page load behind a slow courier portal is seconds; a minute means the tab
#: is wedged, and the run is better off being told than hanging.
ACTION_TIMEOUT_SECONDS = 60.0

#: Frames per minute from one device before it is throttled. An extension
#: that floods is either broken or not ours.
MAX_FRAMES_PER_MINUTE = 600


class GatewayError(Exception):
    """The extension sent something that could not be trusted or understood."""


@dataclass
class _Pending:
    """One action sent, waiting for its answer."""

    future: asyncio.Future[BrowserOutcome]
    sent_at: datetime


Sender = Callable[[str], Awaitable[None]]


@dataclass
class BrowserConnection:
    """One employee's extension, while it is connected.

    Implements `BrowserBridge`, so everything above it - the tools, the
    policy, the loop - cannot tell a real Chrome from the fixture.
    """

    employee_id: uuid.UUID
    device_id: uuid.UUID
    send: Sender
    #: The page the extension last reported. Kept so a run starting now is
    #: judged against where the browser already is, rather than getting one
    #: free action while it works that out.
    page: PageSignals = field(default_factory=PageSignals)
    _pending: dict[str, _Pending] = field(default_factory=dict)
    _closed: bool = False

    @property
    def connected(self) -> bool:
        return not self._closed

    def current_signals(self) -> PageSignals:
        return self.page

    async def perform(self, action: BrowserAction) -> BrowserOutcome:
        """Send one action and wait for its answer.

        A timeout comes back as `unknown`, never as a failure: the action may
        have landed with only the reply lost, and calling that a failure
        invites a retry that does it twice.
        """
        if self._closed:
            return BrowserOutcome(False, error="The browser disconnected.", unknown=True)
        request_id = str(uuid.uuid4())
        loop = asyncio.get_running_loop()
        pending = _Pending(future=loop.create_future(), sent_at=datetime.now(UTC))
        self._pending[request_id] = pending
        try:
            await self.send(
                json.dumps(
                    {
                        "id": request_id,
                        "tool": action.tool,
                        "arguments": dict(action.arguments),
                        "reach": {
                            "anywhere": action.anywhere,
                            "domains": list(action.domains),
                        },
                    }
                )
            )
            return await asyncio.wait_for(pending.future, timeout=ACTION_TIMEOUT_SECONDS)
        except TimeoutError:
            return BrowserOutcome(False, error="The browser did not answer in time.", unknown=True)
        except Exception:
            # The socket died mid-send. Same reasoning: it may have arrived.
            return BrowserOutcome(False, error="The browser connection dropped.", unknown=True)
        finally:
            self._pending.pop(request_id, None)

    def deliver(self, message: dict[str, Any]) -> None:
        """Hand an answer to whoever is waiting for it."""
        request_id = str(message.get("id", ""))
        pending = self._pending.get(request_id)
        if pending is None or pending.future.done():
            # An answer to something nobody is waiting for: a late reply after
            # a timeout, or a frame for another process. Dropped, never
            # applied - acting on it would resurrect an abandoned action.
            return
        pending.future.set_result(_outcome_from(message))

    def note_page(self, signals: PageSignals) -> None:
        self.page = signals

    def close(self) -> None:
        self._closed = True
        for pending in self._pending.values():
            if not pending.future.done():
                pending.future.set_result(
                    BrowserOutcome(False, error="The browser disconnected.", unknown=True)
                )
        self._pending.clear()


def _outcome_from(message: dict[str, Any]) -> BrowserOutcome:
    """Read the extension's answer, believing as little as possible."""
    return BrowserOutcome(
        ok=bool(message.get("ok")),
        data=message.get("data"),
        error=str(message.get("error", ""))[:500],
        refused=bool(message.get("refused")),
        unknown=bool(message.get("unknown")),
        signals=signals_from(message.get("page")),
    )


def signals_from(raw: Any) -> PageSignals:
    """The page the extension reports, as a claim.

    Every field is coerced rather than trusted, and there is deliberately no
    field here that could make a verdict *looser* - the policy engine only
    reads these to tighten (see `agent_policy`).
    """
    if not isinstance(raw, dict):
        return PageSignals()
    return PageSignals(
        url=str(raw.get("url", ""))[:2_000],
        is_payment_page=bool(raw.get("is_payment_page")),
        targets_password_field=bool(raw.get("targets_password_field")),
        submits_form=bool(raw.get("submits_form")),
        target_label=str(raw.get("target_label", ""))[:300],
        target_role=str(raw.get("target_role", ""))[:60],
    )


class BrowserRegistry:
    """Who is connected, in this process.

    Deliberately not shared between instances: a socket cannot be, and the
    plan's answer to scale is to route the run to the instance holding the
    socket rather than to pretend otherwise.
    """

    def __init__(self) -> None:
        self._by_employee: dict[uuid.UUID, BrowserConnection] = {}

    def attach(self, connection: BrowserConnection) -> None:
        """Register a connection, replacing any earlier one for that person.

        One browser per employee. A second sign-in on another machine takes
        over rather than running alongside: two extensions acting on one
        run's behalf would interleave actions on different pages.
        """
        existing = self._by_employee.get(connection.employee_id)
        if existing is not None and existing is not connection:
            existing.close()
        self._by_employee[connection.employee_id] = connection

    def detach(self, connection: BrowserConnection) -> None:
        current = self._by_employee.get(connection.employee_id)
        if current is connection:
            self._by_employee.pop(connection.employee_id, None)
        connection.close()

    def for_employee(self, employee_id: uuid.UUID) -> BrowserConnection | None:
        connection = self._by_employee.get(employee_id)
        return connection if connection and connection.connected else None

    def revoke(self, employee_id: uuid.UUID) -> None:
        """End the socket now. A kill switch that applies next time is not
        a kill switch."""
        connection = self._by_employee.pop(employee_id, None)
        if connection is not None:
            connection.close()

    def count(self) -> int:
        return len(self._by_employee)


#: One registry per process, held by the app. Not a global for convenience -
#: it is per-process STATE, and pretending otherwise is how a second instance
#: starts answering for sockets it does not hold.
registry = BrowserRegistry()


@dataclass
class Frame:
    """One verified message from an extension."""

    sequence: int
    kind: str
    body: dict[str, Any]


def verify_frame(raw: str, *, secret: str, last_sequence: int) -> Frame:
    """Check one message and return it, or refuse.

    The signature covers the exact bytes of `payload`, so re-signing a
    modified body fails. The sequence must advance, so a captured frame
    cannot be replayed - including a captured success for an action somebody
    wants to look done.
    """
    try:
        envelope = json.loads(raw)
    except ValueError as exc:
        raise GatewayError("malformed frame") from exc
    if not isinstance(envelope, dict):
        raise GatewayError("malformed frame")

    payload = envelope.get("payload")
    signature = envelope.get("signature")
    if not isinstance(payload, str) or not isinstance(signature, str):
        raise GatewayError("unsigned frame")
    if not verify_hmac_sha256(secret, payload.encode(), signature):
        raise GatewayError("bad signature")

    try:
        body = json.loads(payload)
    except ValueError as exc:
        raise GatewayError("malformed payload") from exc
    if not isinstance(body, dict):
        raise GatewayError("malformed payload")

    sequence = body.get("sequence")
    if not isinstance(sequence, int) or sequence <= last_sequence:
        # Equal counts as a replay, not a duplicate to tolerate: the whole
        # point of the counter is that a frame is used once.
        raise GatewayError("replayed or out-of-order frame")

    kind = str(body.get("kind", ""))
    if kind not in ("hello", "result", "page", "pong"):
        raise GatewayError("unknown frame kind")
    return Frame(sequence=sequence, kind=kind, body=body)


class RateLimiter:
    """Frames per minute, per device. An extension that floods is broken or
    not ours; either way the server should not wear it."""

    def __init__(self, *, limit: int = MAX_FRAMES_PER_MINUTE) -> None:
        self._limit = limit
        self._counts: dict[uuid.UUID, tuple[int, int]] = {}

    def allow(self, device_id: uuid.UUID, *, now: datetime | None = None) -> bool:
        minute = int((now or datetime.now(UTC)).timestamp() // 60)
        current_minute, count = self._counts.get(device_id, (minute, 0))
        if current_minute != minute:
            current_minute, count = minute, 0
        count += 1
        self._counts[device_id] = (current_minute, count)
        return count <= self._limit
