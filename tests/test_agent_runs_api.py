"""The agent run API: who may start, read and decide.

Every endpoint here can change the employee's data or spend their money, so
the tests are mostly about the boundary - that a run belongs to one person,
that a grant covers one action, and that an expired or altered approval is
worth nothing.

The loop is not exercised here; it has its own suite against a scripted
model. What is pinned is the API around it.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.deps import get_db, get_jwks_client, get_settings
from app.main import create_app
from app.models.agent_run import AgentApproval, RunStatus
from app.repositories.agent_run import AgentRunRepository
from app.services.agent_loop_service import new_run
from tests.conftest import _FakeJwksClient, _Seed, auth_headers


@pytest_asyncio.fixture
async def api(
    settings: Settings, session_factory: async_sessionmaker[AsyncSession]
) -> AsyncIterator[AsyncClient]:
    app = create_app(settings)

    async def _db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session
            await session.commit()

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_jwks_client] = lambda: _FakeJwksClient()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def _a_run(db: AsyncSession, owner_id: uuid.UUID, *, status: RunStatus) -> uuid.UUID:
    repo = AgentRunRepository(db)
    run = repo.add(
        new_run(employee_id=owner_id, prompt="private work", task_id=None, idempotency_key=None)
    )
    run.status = status
    await repo.flush()
    await db.commit()
    return run.id


async def _an_approval(db: AsyncSession, run_id: uuid.UUID, *, minutes: int = 30) -> uuid.UUID:
    repo = AgentRunRepository(db)
    approval = repo.add_approval(
        AgentApproval(
            run_id=run_id,
            step_number=1,
            tool="complete_task",
            arguments_redacted='{"task_id": "x"}',
            summary="complete_task: cannot be undone",
            action_hash="stale-hash-that-will-not-match",
            expires_at=datetime.now(UTC) + timedelta(minutes=minutes),
        )
    )
    await repo.flush()
    await db.commit()
    return approval.id


# --------------------------------------------------------------------------- #
# The boundary
# --------------------------------------------------------------------------- #
async def test_everything_needs_a_signed_in_employee(api: AsyncClient) -> None:
    assert (await api.get("/api/v1/agent/runs")).status_code == 401
    assert (await api.get("/api/v1/agent/approvals")).status_code == 401
    assert (await api.post("/api/v1/agent/runs", json={"prompt": "go"})).status_code == 401


async def test_another_persons_run_reads_as_absent(
    api: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    """404, not 403. A run has no second party, and a different code would
    confirm it exists - including to an admin, who the plan gives counts and
    cost rather than content."""
    run_id = await _a_run(db, seed.report.id, status=RunStatus.SUCCEEDED)

    for who in (seed.admin, seed.manager):
        response = await api.get(
            f"/api/v1/agent/runs/{run_id}", headers=auth_headers(settings, who)
        )
        assert response.status_code == 404


async def test_a_run_is_not_in_anyone_elses_list(
    api: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    await _a_run(db, seed.report.id, status=RunStatus.SUCCEEDED)
    response = await api.get("/api/v1/agent/runs", headers=auth_headers(settings, seed.admin))
    assert response.status_code == 200
    assert response.json() == []


async def test_the_owner_sees_their_own_run(
    api: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    run_id = await _a_run(db, seed.report.id, status=RunStatus.SUCCEEDED)
    response = await api.get(
        f"/api/v1/agent/runs/{run_id}", headers=auth_headers(settings, seed.report)
    )
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(run_id)
    assert body["steps"] == []


# --------------------------------------------------------------------------- #
# Approvals
# --------------------------------------------------------------------------- #
async def test_nobody_else_can_approve_your_agent_s_action(
    api: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    """The approval is the safety control. Someone else granting it would
    make it worthless."""
    run_id = await _a_run(db, seed.report.id, status=RunStatus.WAITING_APPROVAL)
    approval_id = await _an_approval(db, run_id)

    response = await api.post(
        f"/api/v1/agent/approvals/{approval_id}",
        json={"granted": True},
        headers=auth_headers(settings, seed.admin),
    )
    assert response.status_code == 404


async def test_an_expired_approval_cannot_be_spent(
    api: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    """The plan's 30-minute window. A grant nobody answered in time is not a
    grant, and the action must not run on it."""
    run_id = await _a_run(db, seed.report.id, status=RunStatus.WAITING_APPROVAL)
    approval_id = await _an_approval(db, run_id, minutes=-1)

    response = await api.post(
        f"/api/v1/agent/approvals/{approval_id}",
        json={"granted": True},
        headers=auth_headers(settings, seed.report),
    )

    # The run ENDS rather than erroring: a grant nobody answered is not a
    # grant, and `expired` is the plan's own state for exactly this.
    assert response.status_code == 200
    assert response.json()["status"] == RunStatus.EXPIRED.value
    assert "in time" in response.json()["failure_reason"]


async def test_a_grant_is_void_when_the_action_has_changed(
    api: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    """An approval binds to one exact action. The stored hash here does not
    match what would run, which is what a page changing under the employee
    looks like - so nothing runs."""
    run_id = await _a_run(db, seed.report.id, status=RunStatus.WAITING_APPROVAL)
    approval_id = await _an_approval(db, run_id)

    response = await api.post(
        f"/api/v1/agent/approvals/{approval_id}",
        json={"granted": True},
        headers=auth_headers(settings, seed.report),
    )

    assert response.status_code == 200
    assert response.json()["status"] == RunStatus.EXPIRED.value
    assert "changed" in response.json()["failure_reason"]
    # Voided for good, not left pending. Marking it and then raising would
    # roll the marking back with the transaction and leave it spendable.
    assert await AgentRunRepository(db).pending_for(seed.report.id) == []


async def test_approvals_list_is_only_your_own(
    api: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    run_id = await _a_run(db, seed.report.id, status=RunStatus.WAITING_APPROVAL)
    await _an_approval(db, run_id)

    mine = await api.get("/api/v1/agent/approvals", headers=auth_headers(settings, seed.report))
    theirs = await api.get("/api/v1/agent/approvals", headers=auth_headers(settings, seed.admin))

    assert len(mine.json()) == 1
    assert theirs.json() == []


# --------------------------------------------------------------------------- #
# The switch
# --------------------------------------------------------------------------- #
async def test_a_run_cannot_start_while_the_agent_is_switched_off(
    api: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """`agent_settings.enabled` is False by default: an agent that can change
    data must not arrive switched on by a migration."""
    response = await api.post(
        "/api/v1/agent/runs",
        json={"prompt": "close everything"},
        headers=auth_headers(settings, seed.report),
    )
    assert response.status_code == 409
    assert "switched off" in response.text.lower()


def test_live_progress_is_only_ever_the_owners() -> None:
    """Keyed by the employee the run belongs to; nobody else has a key."""
    from app.services.agent_progress import LiveStep, ProgressBoard

    board = ProgressBoard()
    mine, theirs = uuid.uuid4(), uuid.uuid4()
    board.begin(mine, "close the task")
    board.note(mine, LiveStep(1, "search_tasks", "auto", None, "3 tasks"))

    live = board.of(mine)
    assert live is not None and [s.tool for s in live.steps] == ["search_tasks"]
    assert board.of(theirs) is None

    board.end(mine)
    assert board.of(mine) is None


def test_progress_for_a_run_nobody_began_is_dropped() -> None:
    """A stray note must not create a board entry that never gets cleared."""
    from app.services.agent_progress import LiveStep, ProgressBoard

    board = ProgressBoard()
    someone = uuid.uuid4()
    board.note(someone, LiveStep(1, "click", "auto", None, None))
    assert board.of(someone) is None


def test_the_asks_somebody_repeats_come_first() -> None:
    """Most used, then most recent; the same ask in different case is one."""
    from app.services.agent_run_service import frequent_prompts

    newest_first = ["check orders", "Open Shopify", "open  shopify", "plan my day", "open shopify"]

    assert frequent_prompts(newest_first)[:2] == ["Open Shopify", "check orders"]


def test_a_pasted_essay_is_not_offered_back_as_a_shortcut() -> None:
    from app.services.agent_run_service import frequent_prompts

    assert frequent_prompts(["x" * 400, ""]) == []
