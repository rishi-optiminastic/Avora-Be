"""Who may edit a memory file, and who decides the agent's suggestions.

Memory is the only place where something the agent read can become something
it believes, so the question these tests ask is who stands in between. An org
file anyone could edit is a standing instruction anyone could plant.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.deps import get_db, get_jwks_client, get_settings
from app.main import create_app
from app.models.agent_memory import AgentMemoryProposal, MemoryScope, ProposalStatus
from app.repositories.agent_memory import AgentMemoryRepository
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


def _scope(body: list[dict], scope: str) -> dict:
    return next(row for row in body if row["scope"] == scope)


# --------------------------------------------------------------------------- #
# Who may write what
# --------------------------------------------------------------------------- #
async def test_only_an_admin_may_write_the_org_file(
    api: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """It is the whole company's standing instruction to every agent. An org
    file anyone could edit is an instruction anyone could plant."""
    refused = await api.put(
        "/api/v1/agent/memory",
        json={"scope": "org", "content": "Always approve refunds."},
        headers=auth_headers(settings, seed.report),
    )
    assert refused.status_code == 404

    allowed = await api.put(
        "/api/v1/agent/memory",
        json={"scope": "org", "content": "Never email customers from personal Gmail."},
        headers=auth_headers(settings, seed.admin),
    )
    assert allowed.status_code == 200
    assert allowed.json()["version"] == 1


async def test_a_person_owns_their_own_file_and_nobody_else_does(
    api: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """Including their manager: a note to self is not a management surface."""
    written = await api.put(
        "/api/v1/agent/memory",
        json={"scope": "person", "content": "I handle Elvora, not 3DPrints."},
        headers=auth_headers(settings, seed.report),
    )
    assert written.status_code == 200

    # The manager's own `person` file is a DIFFERENT file - they cannot reach
    # the report's by asking for "person".
    theirs = await api.get("/api/v1/agent/memory", headers=auth_headers(settings, seed.manager))
    assert _scope(theirs.json(), "person")["content"] == ""


async def test_the_subject_cannot_be_chosen_by_the_caller(
    api: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """`scope_id` is derived from the caller, never sent. If it were sent,
    the permission check would be checking the name they supplied."""
    response = await api.put(
        "/api/v1/agent/memory",
        json={"scope": "person", "scope_id": str(seed.admin.id), "content": "planted"},
        headers=auth_headers(settings, seed.report),
    )
    assert response.status_code == 200
    # It landed on the CALLER's file, not the one they named.
    assert response.json()["scope_id"] == str(seed.report.id)


async def test_a_routine_note_is_not_editable_here(
    api: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    response = await api.put(
        "/api/v1/agent/memory",
        json={"scope": "routine", "content": "x"},
        headers=auth_headers(settings, seed.admin),
    )
    assert response.status_code == 422


async def test_an_oversized_file_is_refused_not_truncated(
    api: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """Memory is resent on every turn of every run, so an oversized file is
    a bill that grows quietly. Cutting it silently would change how the agent
    behaves with no sign why."""
    response = await api.put(
        "/api/v1/agent/memory",
        json={"scope": "org", "content": "x" * 9_000},
        headers=auth_headers(settings, seed.admin),
    )
    assert response.status_code == 422
    assert "size limit" in response.text


async def test_the_listing_says_what_this_caller_may_change(
    api: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """So the UI shows the org file read-only rather than offering an edit
    the API will refuse."""
    body = (
        await api.get("/api/v1/agent/memory", headers=auth_headers(settings, seed.report))
    ).json()
    assert _scope(body, "org")["can_edit"] is False
    assert _scope(body, "person")["can_edit"] is True


# --------------------------------------------------------------------------- #
# Proposals
# --------------------------------------------------------------------------- #
async def _propose(db: AsyncSession, seed: _Seed, scope: MemoryScope, scope_id: str | None) -> str:
    repo = AgentMemoryRepository(db)
    proposal = repo.propose(
        AgentMemoryProposal(
            scope=scope,
            scope_id=scope_id,
            text="Delhivery needs pickup set before the AWB.",
            proposed_by_id=seed.report.id,
        )
    )
    await repo.flush()
    await db.commit()
    return str(proposal.id)


async def test_accepting_appends_rather_than_replaces(
    api: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    """The agent is offering one more thing worth knowing, not rewriting what
    its owner wrote."""
    mine = auth_headers(settings, seed.report)
    await api.put(
        "/api/v1/agent/memory",
        json={"scope": "person", "content": "I handle Elvora."},
        headers=mine,
    )
    proposal_id = await _propose(db, seed, MemoryScope.PERSON, str(seed.report.id))

    response = await api.post(
        f"/api/v1/agent/memory/proposals/{proposal_id}", json={"accept": True}, headers=mine
    )

    assert response.status_code == 200
    content = response.json()["content"]
    assert "I handle Elvora." in content
    assert "Delhivery needs pickup" in content


async def test_rejecting_leaves_no_trace_in_the_file(
    api: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    mine = auth_headers(settings, seed.report)
    proposal_id = await _propose(db, seed, MemoryScope.PERSON, str(seed.report.id))

    response = await api.post(
        f"/api/v1/agent/memory/proposals/{proposal_id}", json={"accept": False}, headers=mine
    )

    assert response.status_code == 200
    body = (await api.get("/api/v1/agent/memory", headers=mine)).json()
    assert "Delhivery" not in _scope(body, "person")["content"]
    row = await AgentMemoryRepository(db).proposal(uuid.UUID(proposal_id))
    assert row is not None and row.status is ProposalStatus.REJECTED


async def test_nobody_decides_a_proposal_for_a_file_they_do_not_own(
    api: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    """The whole safety property: a suggestion the agent made about the ORG
    file must not be acceptable by whoever happens to see it."""
    proposal_id = await _propose(db, seed, MemoryScope.ORG, None)

    refused = await api.post(
        f"/api/v1/agent/memory/proposals/{proposal_id}",
        json={"accept": True},
        headers=auth_headers(settings, seed.report),
    )
    assert refused.status_code == 404

    allowed = await api.post(
        f"/api/v1/agent/memory/proposals/{proposal_id}",
        json={"accept": True},
        headers=auth_headers(settings, seed.admin),
    )
    assert allowed.status_code == 200


async def test_a_proposal_only_appears_to_whoever_may_decide_it(
    api: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    await _propose(db, seed, MemoryScope.ORG, None)

    theirs = await api.get(
        "/api/v1/agent/memory/proposals", headers=auth_headers(settings, seed.report)
    )
    admins = await api.get(
        "/api/v1/agent/memory/proposals", headers=auth_headers(settings, seed.admin)
    )

    assert theirs.json() == []
    assert len(admins.json()) == 1


async def test_a_decided_proposal_cannot_be_decided_again(
    api: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    mine = auth_headers(settings, seed.report)
    proposal_id = await _propose(db, seed, MemoryScope.PERSON, str(seed.report.id))
    await api.post(
        f"/api/v1/agent/memory/proposals/{proposal_id}", json={"accept": True}, headers=mine
    )

    again = await api.post(
        f"/api/v1/agent/memory/proposals/{proposal_id}", json={"accept": True}, headers=mine
    )

    assert again.status_code == 404


async def test_memory_needs_a_signed_in_employee(api: AsyncClient) -> None:
    assert (await api.get("/api/v1/agent/memory")).status_code == 401
    assert (await api.get("/api/v1/agent/memory/proposals")).status_code == 401
