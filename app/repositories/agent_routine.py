"""Queries for routines and their recorded scripts."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_routine import (
    AgentRoutine,
    AgentRoutineScript,
    RoutineStatus,
    ScriptStatus,
)


class AgentRoutineRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, routine: AgentRoutine) -> AgentRoutine:
        self._session.add(routine)
        return routine

    async def get(self, routine_id: uuid.UUID) -> AgentRoutine | None:
        return await self._session.get(AgentRoutine, routine_id)

    async def published(self) -> Sequence[AgentRoutine]:
        """The library: what anyone may run right now.

        Paused routines are excluded deliberately - a routine whose success
        rate collapsed should stop being offered, not sit in a list looking
        like a working option.
        """
        result = await self._session.execute(
            select(AgentRoutine)
            .where(AgentRoutine.status == RoutineStatus.PUBLISHED)
            .order_by(AgentRoutine.name)
        )
        return result.scalars().all()

    async def scheduled(self) -> Sequence[AgentRoutine]:
        """Published routines that run on a clock."""
        result = await self._session.execute(
            select(AgentRoutine).where(
                AgentRoutine.status == RoutineStatus.PUBLISHED,
                AgentRoutine.schedule_time.is_not(None),
            )
        )
        return result.scalars().all()

    async def visible_to(self, owner_id: uuid.UUID | None) -> Sequence[AgentRoutine]:
        """Every routine, drafts included, newest first. `owner_id` narrows it
        to one person's; None is for an admin, who sees them all."""
        query = select(AgentRoutine).order_by(AgentRoutine.created_at.desc())
        if owner_id is not None:
            query = query.where(AgentRoutine.owner_id == owner_id)
        result = await self._session.execute(query)
        return result.scalars().all()

    async def all_of(self, family_id: uuid.UUID) -> Sequence[AgentRoutine]:
        result = await self._session.execute(
            select(AgentRoutine)
            .where(AgentRoutine.family_id == family_id)
            .order_by(AgentRoutine.version.desc())
        )
        return result.scalars().all()

    async def next_version(self, family_id: uuid.UUID) -> int:
        highest = await self._session.scalar(
            select(func.max(AgentRoutine.version)).where(AgentRoutine.family_id == family_id)
        )
        return int(highest or 0) + 1

    async def live_published(self, family_id: uuid.UUID) -> AgentRoutine | None:
        """The one published version of a family, if there is one.

        A family may have many versions but only one live: two published at
        once would make "run this routine" ambiguous.
        """
        found: AgentRoutine | None = await self._session.scalar(
            select(AgentRoutine)
            .where(
                AgentRoutine.family_id == family_id,
                AgentRoutine.status == RoutineStatus.PUBLISHED,
            )
            .limit(1)
        )
        return found

    # --- scripts -------------------------------------------------------------- #
    def add_script(self, script: AgentRoutineScript) -> AgentRoutineScript:
        self._session.add(script)
        return script

    async def active_script(self, routine_id: uuid.UUID) -> AgentRoutineScript | None:
        """The script a run may replay: active only.

        A candidate has not proved itself yet and a broken one is waiting on
        its owner; replaying either would be guessing.
        """
        found: AgentRoutineScript | None = await self._session.scalar(
            select(AgentRoutineScript)
            .where(
                AgentRoutineScript.routine_id == routine_id,
                AgentRoutineScript.status == ScriptStatus.ACTIVE,
            )
            .limit(1)
        )
        return found

    async def any_script(self, routine_id: uuid.UUID) -> AgentRoutineScript | None:
        found: AgentRoutineScript | None = await self._session.scalar(
            select(AgentRoutineScript)
            .where(AgentRoutineScript.routine_id == routine_id)
            .order_by(AgentRoutineScript.created_at.desc())
            .limit(1)
        )
        return found

    async def flush(self) -> None:
        await self._session.flush()
