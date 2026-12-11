"""The browser gateway: what it refuses to believe.

The extension runs on a machine the plan treats as hostile and holds
`debugger` access to a browser carrying the employee's live sessions. So
these tests are about disbelief: a frame without a signature, a frame signed
with somebody else's key, a frame replayed, an answer nobody is waiting for.

No sockets here - `BrowserConnection` takes a `send` callable, so the whole
protocol can be exercised in memory.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_policy import PageSignals
from app.core.config import Settings
from app.core.exceptions import NotFoundError
from app.core.security import compute_hmac_sha256, hash_device_token
from app.models.employee import Role
from app.repositories.agent_device import AgentDeviceRepository
from app.schemas.agent_device import AgentDeviceEnrol
from app.schemas.auth import CurrentUser
from app.services.agent_browser import BrowserAction
from app.services.agent_device_service import AgentDeviceService
from app.services.agent_gateway import (
    BrowserConnection,
    BrowserRegistry,
    GatewayError,
    RateLimiter,
    signals_from,
    verify_frame,
)
from tests.conftest import _Seed

SECRET = "a-device-secret"


def frame(kind: str, sequence: int, *, secret: str = SECRET, **body: object) -> str:
    payload = json.dumps({"kind": kind, "sequence": sequence, **body})
    return json.dumps(
        {"payload": payload, "signature": compute_hmac_sha256(secret, payload.encode())}
    )


# --------------------------------------------------------------------------- #
# What it refuses
# --------------------------------------------------------------------------- #
def test_an_unsigned_frame_is_refused() -> None:
    raw = json.dumps({"payload": json.dumps({"kind": "pong", "sequence": 1})})
    with pytest.raises(GatewayError):
        verify_frame(raw, secret=SECRET, last_sequence=0)


def test_a_frame_signed_with_the_wrong_key_is_refused() -> None:
    """One employee's extension must not be able to speak for another."""
    with pytest.raises(GatewayError):
        verify_frame(frame("pong", 1, secret="someone-elses"), secret=SECRET, last_sequence=0)


def test_a_modified_body_fails_its_signature() -> None:
    """The signature covers the exact bytes, so re-signing is the only way to
    change anything - and that needs the key."""
    raw = json.loads(frame("result", 1, ok=True))
    tampered = json.loads(raw["payload"])
    tampered["ok"] = False
    raw["payload"] = json.dumps(tampered)

    with pytest.raises(GatewayError):
        verify_frame(json.dumps(raw), secret=SECRET, last_sequence=0)


@pytest.mark.parametrize("sequence", [1, 5, 0, -1])
def test_a_replayed_frame_is_refused(sequence: int) -> None:
    """A captured "the click succeeded" must not be re-usable to make an
    action look done. Equal counts as a replay, not a duplicate to tolerate."""
    with pytest.raises(GatewayError):
        verify_frame(frame("result", sequence), secret=SECRET, last_sequence=5)


def test_a_frame_that_advances_the_sequence_is_accepted() -> None:
    verified = verify_frame(frame("result", 6, ok=True), secret=SECRET, last_sequence=5)
    assert verified.sequence == 6
    assert verified.kind == "result"


def test_an_unknown_kind_is_refused() -> None:
    """The set is closed, so a future extension cannot invent a frame this
    server will route somewhere unexamined."""
    with pytest.raises(GatewayError):
        verify_frame(frame("execute_sql", 1), secret=SECRET, last_sequence=0)


def test_rubbish_is_refused_rather_than_crashing() -> None:
    for raw in ("", "not json", "[]", json.dumps({"payload": 5, "signature": "x"})):
        with pytest.raises(GatewayError):
            verify_frame(raw, secret=SECRET, last_sequence=0)


# --------------------------------------------------------------------------- #
# What it believes, and how little
# --------------------------------------------------------------------------- #
def test_a_reported_page_is_coerced_not_trusted() -> None:
    reported = signals_from(
        {
            "url": "x" * 5_000,
            "is_payment_page": "yes",
            "target_label": "y" * 900,
            "extra": "ignored",
        }
    )
    assert len(reported.url) == 2_000
    assert reported.is_payment_page is True
    assert len(reported.target_label) == 300


def test_a_page_report_that_is_not_an_object_is_nothing() -> None:
    assert signals_from("payment page, honest") == PageSignals()
    assert signals_from(None) == PageSignals()


# --------------------------------------------------------------------------- #
# The connection
# --------------------------------------------------------------------------- #
async def test_an_action_waits_for_its_own_answer() -> None:
    sent: list[str] = []
    connection = BrowserConnection(uuid.uuid4(), uuid.uuid4(), send=lambda m: _collect(sent, m))

    task = asyncio.create_task(connection.perform(BrowserAction("read_page")))
    await asyncio.sleep(0)
    request_id = json.loads(sent[0])["id"]
    connection.deliver({"id": request_id, "ok": True, "data": {"url": "https://ithink.test/"}})
    outcome = await task

    assert outcome.ok
    assert outcome.data["url"] == "https://ithink.test/"


async def test_an_answer_nobody_is_waiting_for_is_dropped() -> None:
    """A late reply after a timeout must not resurrect an abandoned action."""
    connection = BrowserConnection(uuid.uuid4(), uuid.uuid4(), send=lambda m: _collect([], m))
    connection.deliver({"id": "never-asked", "ok": True})  # must not raise


async def test_a_disconnect_mid_action_is_unknown_not_failed() -> None:
    """It may have landed with only the reply lost. Calling that a failure
    invites a retry that does it twice."""
    sent: list[str] = []
    connection = BrowserConnection(uuid.uuid4(), uuid.uuid4(), send=lambda m: _collect(sent, m))

    task = asyncio.create_task(connection.perform(BrowserAction("click")))
    await asyncio.sleep(0)
    connection.close()
    outcome = await task

    assert outcome.unknown is True
    assert outcome.ok is False


async def test_acting_on_a_closed_connection_is_unknown_too() -> None:
    connection = BrowserConnection(uuid.uuid4(), uuid.uuid4(), send=lambda m: _collect([], m))
    connection.close()

    assert (await connection.perform(BrowserAction("click"))).unknown is True


# --------------------------------------------------------------------------- #
# The registry
# --------------------------------------------------------------------------- #
def test_one_browser_per_employee_the_newest_wins() -> None:
    """Two extensions acting for one run would interleave actions on
    different pages."""
    registry = BrowserRegistry()
    employee = uuid.uuid4()
    first = BrowserConnection(employee, uuid.uuid4(), send=lambda m: _collect([], m))
    second = BrowserConnection(employee, uuid.uuid4(), send=lambda m: _collect([], m))

    registry.attach(first)
    registry.attach(second)

    assert first.connected is False
    assert registry.for_employee(employee) is second


def test_revoking_ends_the_socket_immediately() -> None:
    """A kill switch that takes effect next time is not a kill switch."""
    registry = BrowserRegistry()
    employee = uuid.uuid4()
    connection = BrowserConnection(employee, uuid.uuid4(), send=lambda m: _collect([], m))
    registry.attach(connection)

    registry.revoke(employee)

    assert connection.connected is False
    assert registry.for_employee(employee) is None


def test_a_closed_connection_is_not_handed_out() -> None:
    registry = BrowserRegistry()
    employee = uuid.uuid4()
    connection = BrowserConnection(employee, uuid.uuid4(), send=lambda m: _collect([], m))
    registry.attach(connection)
    connection.close()

    assert registry.for_employee(employee) is None


def test_nobody_elses_browser_is_reachable() -> None:
    registry = BrowserRegistry()
    mine = BrowserConnection(uuid.uuid4(), uuid.uuid4(), send=lambda m: _collect([], m))
    registry.attach(mine)

    assert registry.for_employee(uuid.uuid4()) is None


# --------------------------------------------------------------------------- #
# Rate limiting
# --------------------------------------------------------------------------- #
def test_a_flooding_device_is_throttled() -> None:
    limiter = RateLimiter(limit=3)
    device = uuid.uuid4()
    now = datetime.now(UTC)

    allowed = [limiter.allow(device, now=now) for _ in range(5)]

    assert allowed == [True, True, True, False, False]


def test_the_allowance_returns_the_next_minute() -> None:
    limiter = RateLimiter(limit=1)
    device = uuid.uuid4()
    now = datetime.now(UTC)

    assert limiter.allow(device, now=now) is True
    assert limiter.allow(device, now=now) is False
    assert limiter.allow(device, now=now + timedelta(minutes=1)) is True


def test_one_devices_flood_does_not_throttle_another() -> None:
    limiter = RateLimiter(limit=1)
    now = datetime.now(UTC)
    noisy, quiet = uuid.uuid4(), uuid.uuid4()
    limiter.allow(noisy, now=now)
    limiter.allow(noisy, now=now)

    assert limiter.allow(quiet, now=now) is True


async def _collect(sink: list[str], message: str) -> None:
    sink.append(message)


# --------------------------------------------------------------------------- #
# Enrolment and revocation
# --------------------------------------------------------------------------- #
async def test_enrolling_returns_a_token_once_and_stores_only_its_hash(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """A database that can be read back into a working credential is not a
    hash (CLAUDE.md 5.6)."""
    service = AgentDeviceService(AgentDeviceRepository(db), BrowserRegistry(), settings)
    caller = CurrentUser(employee_id=seed.report.id, role=Role.EXECUTIVE, manager_id=None)

    enrolled = await service.enrol(caller, AgentDeviceEnrol(install_id="install-abc123"))

    assert enrolled.token
    row = await AgentDeviceRepository(db).by_token_hash(hash_device_token(settings, enrolled.token))
    assert row is not None
    assert enrolled.token not in row.token_hash
    # And listing never hands it back.
    assert not hasattr((await service.mine(caller))[0], "token")


async def test_re_enrolling_the_same_browser_replaces_its_token(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """A reinstall must not leave a second live credential nobody thinks to
    revoke."""
    service = AgentDeviceService(AgentDeviceRepository(db), BrowserRegistry(), settings)
    caller = CurrentUser(employee_id=seed.report.id, role=Role.EXECUTIVE, manager_id=None)

    first = await service.enrol(caller, AgentDeviceEnrol(install_id="install-abc123"))
    second = await service.enrol(caller, AgentDeviceEnrol(install_id="install-abc123"))

    assert first.id == second.id
    assert first.token != second.token
    assert len(await service.mine(caller)) == 1
    repo = AgentDeviceRepository(db)
    assert await repo.by_token_hash(hash_device_token(settings, first.token)) is None


async def test_re_enrolling_resets_the_sequence(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """A fresh extension counts from one. Keeping the old high-water mark
    would lock it out of its own socket."""
    repo = AgentDeviceRepository(db)
    service = AgentDeviceService(repo, BrowserRegistry(), settings)
    caller = CurrentUser(employee_id=seed.report.id, role=Role.EXECUTIVE, manager_id=None)
    enrolled = await service.enrol(caller, AgentDeviceEnrol(install_id="install-abc123"))
    device = await repo.by_token_hash(hash_device_token(settings, enrolled.token))
    assert device is not None
    await repo.note_seen(device, 500)

    again = await service.enrol(caller, AgentDeviceEnrol(install_id="install-abc123"))

    fresh = await repo.by_token_hash(hash_device_token(settings, again.token))
    assert fresh is not None and fresh.last_sequence == 0


async def test_revoking_closes_the_socket_in_the_same_breath(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The dangerous window is exactly the one somebody is reaching for this
    button in."""
    live = BrowserRegistry()
    service = AgentDeviceService(AgentDeviceRepository(db), live, settings)
    caller = CurrentUser(employee_id=seed.report.id, role=Role.EXECUTIVE, manager_id=None)
    enrolled = await service.enrol(caller, AgentDeviceEnrol(install_id="install-abc123"))
    connection = BrowserConnection(seed.report.id, enrolled.id, send=lambda m: _collect([], m))
    live.attach(connection)

    await service.revoke(caller, enrolled.id)

    assert connection.connected is False
    assert live.for_employee(seed.report.id) is None
    assert await service.mine(caller) == []


async def test_nobody_revokes_another_persons_browser(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    service = AgentDeviceService(AgentDeviceRepository(db), BrowserRegistry(), settings)
    mine = CurrentUser(employee_id=seed.report.id, role=Role.EXECUTIVE, manager_id=None)
    theirs = CurrentUser(employee_id=seed.admin.id, role=Role.ADMIN, manager_id=None)
    enrolled = await service.enrol(mine, AgentDeviceEnrol(install_id="install-abc123"))

    with pytest.raises(NotFoundError):
        await service.revoke(theirs, enrolled.id)


async def test_a_revoked_device_cannot_authenticate_again(
    db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The socket route looks a device up by token hash and refuses a revoked
    row; this is the lookup that makes that possible."""
    repo = AgentDeviceRepository(db)
    service = AgentDeviceService(repo, BrowserRegistry(), settings)
    caller = CurrentUser(employee_id=seed.report.id, role=Role.EXECUTIVE, manager_id=None)
    enrolled = await service.enrol(caller, AgentDeviceEnrol(install_id="install-abc123"))

    await service.revoke(caller, enrolled.id)

    device = await repo.by_token_hash(hash_device_token(settings, enrolled.token))
    assert device is not None and device.is_revoked is True
