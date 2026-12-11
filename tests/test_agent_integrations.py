"""Integrations: whose account, and what counts as a read.

The two things a provider integration can get badly wrong are acting on the
wrong person's connection and running a write without the approval a write
always gets. Both are decided in code here, so both are tested as refusals.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_policy import PageSignals, RoutinePolicy, ToolCall, Verdict, classify
from app.models.employee import Role
from app.repositories.employee import EmployeeRepository
from app.schemas.auth import CurrentUser
from app.services.agent_integrations import (
    AgentIntegrationService,
    Connection,
    ToolInfo,
    user_id_for,
    valid_slug,
)
from app.services.agent_tool_runtime import AgentToolRuntime
from app.services.task_service import build_task_service
from tests.conftest import _Seed


class FakeProvider:
    """Composio, as a dictionary. Records every call it is asked to make."""

    def __init__(self, connected: dict[str, list[str]]) -> None:
        self._connected = connected
        self.executed: list[tuple[str, str, dict[str, Any]]] = []
        self.disconnected: list[str] = []

    async def connections(self, user_id: str) -> list[Connection]:
        return [
            Connection(id=f"ca_{user_id}_{kit}", toolkit=kit, status="ACTIVE")
            for kit in self._connected.get(user_id, [])
        ]

    async def tools(self, toolkit: str, query: str) -> list[ToolInfo]:
        return [_FETCH, _SEND]

    async def tool(self, slug: str) -> ToolInfo | None:
        return {"GMAIL_FETCH_EMAILS": _FETCH, "GMAIL_SEND_EMAIL": _SEND}.get(slug)

    async def execute(self, slug: str, user_id: str, arguments: dict[str, Any]) -> Any:
        self.executed.append((slug, user_id, arguments))
        return {"ok": True}

    async def connect_link(self, toolkit: str, user_id: str, callback_url: str) -> str:
        return f"https://connect.test/{toolkit}?u={user_id}"

    async def disconnect(self, connection_id: str) -> None:
        self.disconnected.append(connection_id)


_FETCH = ToolInfo("GMAIL_FETCH_EMAILS", "Fetch", "Read mail", "gmail", True, {})
_SEND = ToolInfo("GMAIL_SEND_EMAIL", "Send", "Send mail", "gmail", False, {})


def _runtime(db: AsyncSession, seed: _Seed, provider: FakeProvider) -> AgentToolRuntime:
    caller = CurrentUser(employee_id=seed.report.id, role=Role.EXECUTIVE, manager_id=None)
    return AgentToolRuntime(
        caller, build_task_service(db), EmployeeRepository(db), integrations=provider
    )


def test_a_write_always_asks_and_a_read_does_not() -> None:
    """The policy table is fixed: `integration_act` needs approval whatever
    the model says about it, and `integration_read` runs."""
    nothing = RoutinePolicy()
    act = classify(ToolCall("integration_act", {}), signals=PageSignals(), routine=nothing)
    read = classify(ToolCall("integration_read", {}), signals=PageSignals(), routine=nothing)

    assert act.verdict is Verdict.APPROVE
    assert read.verdict is Verdict.AUTO


async def test_a_write_cannot_be_passed_off_as_a_read(db: AsyncSession, seed: _Seed) -> None:
    """The provider's tag decides, not the model's choice of tool. Without
    this a send could skip its approval by being called through the read."""
    provider = FakeProvider({user_id_for(seed.report.id): ["gmail"]})
    runtime = _runtime(db, seed, provider)

    done = await runtime.execute(
        "integration_read", {"tool": "GMAIL_SEND_EMAIL", "arguments": {"to": "x@y.test"}}, step=1
    )

    assert not done.result.ok
    assert provider.executed == []


async def test_calls_carry_the_callers_own_account_and_no_other(
    db: AsyncSession, seed: _Seed
) -> None:
    """There is no argument that names an account, so a smuggled one is
    ignored: the id is derived from who is asking."""
    provider = FakeProvider({user_id_for(seed.report.id): ["gmail"]})
    runtime = _runtime(db, seed, provider)

    await runtime.execute(
        "integration_read",
        {"tool": "GMAIL_FETCH_EMAILS", "arguments": {}, "user_id": "avora-somebody-else"},
        step=1,
    )

    assert [call[1] for call in provider.executed] == [user_id_for(seed.report.id)]


async def test_a_product_the_person_has_not_connected_is_not_used(
    db: AsyncSession, seed: _Seed
) -> None:
    provider = FakeProvider({"avora-another-person": ["gmail"]})
    runtime = _runtime(db, seed, provider)

    done = await runtime.execute(
        "integration_read", {"tool": "GMAIL_FETCH_EMAILS", "arguments": {}}, step=1
    )

    assert not done.result.ok
    assert provider.executed == []


async def test_disconnect_only_ever_removes_your_own_connection() -> None:
    """Connections are looked up by the caller's id first, so an id from
    somebody else's account can never be the one deleted."""
    me, them = uuid.uuid4(), uuid.uuid4()
    provider = FakeProvider({user_id_for(me): ["gmail"], user_id_for(them): ["gmail"]})

    await AgentIntegrationService(provider, "https://avora.test").disconnect(me, "gmail")

    assert provider.disconnected == [f"ca_{user_id_for(me)}_gmail"]


def test_a_slug_cannot_change_which_endpoint_is_called() -> None:
    """Slugs go into a URL path; anything that is not a plain slug is refused."""
    assert valid_slug("GMAIL_SEND_EMAIL") == "GMAIL_SEND_EMAIL"
    for bad in ("../auth_configs", "a/b", "x?y=1", "", "a b"):
        assert valid_slug(bad) is None


async def test_with_no_provider_the_screen_says_so_rather_than_erroring() -> None:
    service = AgentIntegrationService(None, "https://avora.test")

    assert service.available is False
    assert await service.cards(uuid.uuid4()) == []
