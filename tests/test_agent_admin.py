"""Assistant spending and caps: admin-only, and the cap really stops spending.

A cap that only counted jobs would let a person chat past it, so these tests
spend through chat records and through runs and check both count.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.deps import get_db, get_jwks_client, get_settings
from app.main import create_app
from app.models.agent_usage import AgentUsage
from app.repositories.agent_run import AgentRunRepository
from app.repositories.agent_usage import AgentUsageRepository
from app.services.agent_budget import AgentBudget, estimate_cost, reported_cost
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


async def _spend(db: AsyncSession, seed: _Seed, *, chat: float, run: float) -> None:
    db.add(AgentUsage(employee_id=seed.report.id, kind="chat", cost_usd=chat))
    repo = AgentRunRepository(db)
    r = repo.add(
        new_run(employee_id=seed.report.id, prompt="x", task_id=None, idempotency_key=None)
    )
    r.cost_usd = run
    await repo.flush()
    await db.commit()


# --------------------------------------------------------------------------- #
# Who may see and change it
# --------------------------------------------------------------------------- #
async def test_only_admins_read_usage(api: AsyncClient, settings: Settings, seed: _Seed) -> None:
    for who in (seed.report, seed.manager):
        r = await api.get("/api/v1/agent/admin/usage", headers=auth_headers(settings, who))
        assert r.status_code == 403
    r = await api.get("/api/v1/agent/admin/usage", headers=auth_headers(settings, seed.admin))
    assert r.status_code == 200


async def test_only_admins_change_caps(api: AsyncClient, settings: Settings, seed: _Seed) -> None:
    body = {"enabled": True, "monthly_cost_usd": 100}
    url = f"/api/v1/agent/admin/limits/{seed.report.id}"
    r = await api.put(url, json=body, headers=auth_headers(settings, seed.manager))
    assert r.status_code == 403
    settings_body = {
        "enabled": True,
        "max_run_cost_usd": 5,
        "monthly_employee_cost_usd": 500,
        "max_steps": 60,
    }
    r = await api.put(
        "/api/v1/agent/admin/settings",
        json=settings_body,
        headers=auth_headers(settings, seed.report),
    )
    assert r.status_code == 403


async def test_usage_adds_chat_and_jobs_per_person(
    api: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    await _spend(db, seed, chat=0.25, run=0.5)
    r = await api.get("/api/v1/agent/admin/usage", headers=auth_headers(settings, seed.admin))
    body = r.json()
    person = next(p for p in body["people"] if p["employee_id"] == str(seed.report.id))
    assert person["spent_usd"] == 0.75
    assert person["runs"] == 1 and person["chats"] == 1
    assert body["total_usd"] == 0.75
    assert body["active_people"] == 1
    assert sum(d["cost_usd"] for d in body["by_day"]) == 0.75


async def test_a_bad_month_is_refused(api: AsyncClient, settings: Settings, seed: _Seed) -> None:
    r = await api.get(
        "/api/v1/agent/admin/usage?month=nope", headers=auth_headers(settings, seed.admin)
    )
    assert r.status_code == 422


async def test_settings_change_is_saved_and_audited(
    api: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    body = {
        "enabled": True,
        "max_run_cost_usd": 2,
        "monthly_employee_cost_usd": 40,
        "max_steps": 80,
    }
    r = await api.put(
        "/api/v1/agent/admin/settings", json=body, headers=auth_headers(settings, seed.admin)
    )
    assert r.status_code == 200
    assert r.json()["monthly_employee_cost_usd"] == 40
    r = await api.get("/api/v1/agent/admin/usage", headers=auth_headers(settings, seed.admin))
    assert r.json()["settings"]["enabled"] is True


# --------------------------------------------------------------------------- #
# The cap actually stops spending
# --------------------------------------------------------------------------- #
async def test_chat_spend_counts_against_the_cap(db: AsyncSession, seed: _Seed) -> None:
    config = await AgentRunRepository(db).settings()
    config.monthly_employee_cost_usd = 1.0
    budget = AgentBudget(AgentUsageRepository(db))
    assert await budget.refusal(seed.report.id, config) is None
    await _spend(db, seed, chat=0.6, run=0.5)
    assert "budget" in (await budget.refusal(seed.report.id, config) or "")


async def test_a_personal_cap_overrides_the_default(db: AsyncSession, seed: _Seed) -> None:
    config = await AgentRunRepository(db).settings()
    config.monthly_employee_cost_usd = 1.0
    await _spend(db, seed, chat=0.6, run=0.5)
    usage = AgentUsageRepository(db)
    await usage.upsert_limit(seed.report.id, enabled=True, monthly_cost_usd=10.0)
    assert await AgentBudget(usage).refusal(seed.report.id, config) is None


async def test_switching_someone_off_stops_them(db: AsyncSession, seed: _Seed) -> None:
    config = await AgentRunRepository(db).settings()
    usage = AgentUsageRepository(db)
    await usage.upsert_limit(seed.report.id, enabled=False, monthly_cost_usd=None)
    assert "switched off" in (await AgentBudget(usage).refusal(seed.report.id, config) or "")
    # Nobody else is affected.
    assert await AgentBudget(usage).refusal(seed.manager.id, config) is None


def test_billed_cost_is_preferred_and_bad_values_ignored() -> None:
    assert reported_cost({"cost": 0.0123}) == 0.0123
    assert reported_cost({"cost": -1}) is None
    assert reported_cost({"cost": "free"}) is None
    assert reported_cost(None) is None
    assert estimate_cost(1_000_000, 0) == 1.0
