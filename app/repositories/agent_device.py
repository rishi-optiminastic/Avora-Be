"""Queries for enrolled browser extensions."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_device import AgentDevice


class AgentDeviceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, device: AgentDevice) -> AgentDevice:
        self._session.add(device)
        return device

    async def by_token_hash(self, token_hash: str) -> AgentDevice | None:
        """The only way a socket authenticates. Looked up BY the hash, so the
        raw token never has to be compared against a list."""
        result = await self._session.scalar(
            select(AgentDevice).where(AgentDevice.token_hash == token_hash)
        )
        return result

    async def by_install(self, employee_id: uuid.UUID, install_id: str) -> AgentDevice | None:
        """Re-enrolling the same browser replaces its row rather than adding
        one per sign-in."""
        result = await self._session.scalar(
            select(AgentDevice).where(
                AgentDevice.employee_id == employee_id, AgentDevice.install_id == install_id
            )
        )
        return result

    async def owned(self, device_id: uuid.UUID, employee_id: uuid.UUID) -> AgentDevice | None:
        result = await self._session.scalar(
            select(AgentDevice).where(
                AgentDevice.id == device_id, AgentDevice.employee_id == employee_id
            )
        )
        return result

    async def mine(self, employee_id: uuid.UUID) -> Sequence[AgentDevice]:
        result = await self._session.execute(
            select(AgentDevice)
            .where(AgentDevice.employee_id == employee_id, ~AgentDevice.is_revoked)
            .order_by(AgentDevice.created_at.desc())
        )
        return result.scalars().all()

    async def note_seen(self, device: AgentDevice, sequence: int) -> None:
        device.last_seen_at = datetime.now(UTC)
        device.last_sequence = sequence
        await self._session.flush()

    async def revoke(self, device: AgentDevice) -> None:
        device.is_revoked = True
        device.revoked_at = datetime.now(UTC)
        await self._session.flush()

    async def flush(self) -> None:
        await self._session.flush()
