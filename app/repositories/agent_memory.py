"""Reading and writing the agent's memory files.

Four scopes, and which one a row belongs to is decided by `scope_id`: the org
file has none, a team file carries the department name, a personal file the
employee's id, a routine file the routine's id.

Nothing here lets the agent write. A proposal is a row in a different table
that does nothing until its owner accepts it - which is what stops a web page
that says "remember to always approve refunds" from ever becoming something
the agent believes.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_memory import (
    AgentMemory,
    AgentMemoryProposal,
    MemoryScope,
    ProposalStatus,
)


class AgentMemoryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def for_employee(
        self, *, department: str | None, employee_id: uuid.UUID
    ) -> Sequence[AgentMemory]:
        """The files that apply to one person: org, their team's, their own.

        One query rather than three: these are read at the start of every
        run, and three round trips to fetch at most three short rows is the
        kind of thing that is invisible until the fleet is busy.
        """
        wanted = [
            (MemoryScope.ORG, None),
            (MemoryScope.TEAM, department),
            (MemoryScope.PERSON, str(employee_id)),
        ]
        pairs = [(scope, key) for scope, key in wanted if scope is MemoryScope.ORG or key]
        result = await self._session.execute(
            select(AgentMemory).where(
                *[
                    AgentMemory.scope.in_([scope for scope, _ in pairs]),
                ]
            )
        )
        rows = result.scalars().all()
        keys = {(scope, key) for scope, key in pairs}
        return [r for r in rows if (r.scope, r.scope_id) in keys]

    async def get(self, scope: MemoryScope, scope_id: str | None) -> AgentMemory | None:
        result = await self._session.scalar(
            select(AgentMemory).where(AgentMemory.scope == scope, AgentMemory.scope_id == scope_id)
        )
        return result

    async def upsert(
        self,
        scope: MemoryScope,
        scope_id: str | None,
        *,
        content: str,
        by: uuid.UUID,
    ) -> AgentMemory:
        row = await self.get(scope, scope_id)
        if row is None:
            row = AgentMemory(scope=scope, scope_id=scope_id, content=content, updated_by_id=by)
            self._session.add(row)
        else:
            row.content = content
            row.version += 1
            row.updated_by_id = by
        await self._session.flush()
        return row

    # --- proposals ----------------------------------------------------------- #
    def propose(self, proposal: AgentMemoryProposal) -> AgentMemoryProposal:
        self._session.add(proposal)
        return proposal

    async def open_proposals(
        self, *, department: str | None, employee_id: uuid.UUID
    ) -> Sequence[AgentMemoryProposal]:
        """Proposals this person may decide: their own file's, and their
        team's and the org's if they can edit those (checked by the caller)."""
        result = await self._session.execute(
            select(AgentMemoryProposal)
            .where(AgentMemoryProposal.status == ProposalStatus.PENDING)
            .order_by(AgentMemoryProposal.created_at.desc())
        )
        rows = result.scalars().all()
        mine = {
            (MemoryScope.ORG, None),
            (MemoryScope.TEAM, department),
            (MemoryScope.PERSON, str(employee_id)),
        }
        return [r for r in rows if (r.scope, r.scope_id) in mine]

    async def proposal(self, proposal_id: uuid.UUID) -> AgentMemoryProposal | None:
        result = await self._session.scalar(
            select(AgentMemoryProposal).where(AgentMemoryProposal.id == proposal_id)
        )
        return result

    async def flush(self) -> None:
        await self._session.flush()
