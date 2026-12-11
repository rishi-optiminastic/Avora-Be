"""Queries for agent runs, their steps and their approvals.

Scoped by employee throughout, like `agent_thread`. A run is one person's
attempt at their own work; there is no role that reads another person's run
content, admins included (the plan gives admins counts and cost, never the
transcript).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_run import (
    AgentApproval,
    AgentRun,
    AgentSettings,
    AgentStep,
    ApprovalDecision,
    RunStatus,
)


class AgentRunRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # --- runs ---------------------------------------------------------------- #
    def add(self, run: AgentRun) -> AgentRun:
        self._session.add(run)
        return run

    async def owned(self, run_id: uuid.UUID, employee_id: uuid.UUID) -> AgentRun | None:
        """A run, but only the caller's own. Someone else's reads as absent."""
        result = await self._session.scalar(
            select(AgentRun).where(AgentRun.id == run_id, AgentRun.employee_id == employee_id)
        )
        return result

    async def by_idempotency_key(self, key: str) -> AgentRun | None:
        """Two clicks on "Run with agent" are one run, not two attempts at the
        same irreversible work."""
        result = await self._session.scalar(select(AgentRun).where(AgentRun.idempotency_key == key))
        return result

    async def of_routine(
        self, routine_ids: Sequence[uuid.UUID], employee_id: uuid.UUID | None, *, limit: int
    ) -> Sequence[AgentRun]:
        """Runs of a routine (any version), newest first. `employee_id`
        narrows it to one person's own runs; None is for an admin."""
        query = (
            select(AgentRun)
            .where(AgentRun.routine_id.in_(routine_ids))
            .order_by(AgentRun.created_at.desc())
            .limit(limit)
        )
        if employee_id is not None:
            query = query.where(AgentRun.employee_id == employee_id)
        result = await self._session.execute(query)
        return result.scalars().all()

    async def recent(self, employee_id: uuid.UUID, *, limit: int) -> Sequence[AgentRun]:
        result = await self._session.execute(
            select(AgentRun)
            .where(AgentRun.employee_id == employee_id)
            .order_by(AgentRun.created_at.desc())
            .limit(limit)
        )
        return result.scalars().all()

    async def claim_next(self) -> AgentRun | None:
        """Take one queued run, exactly once across every worker.

        `FOR UPDATE SKIP LOCKED` is the same pattern as the OCR worker: two
        instances polling at the same moment take different rows instead of
        both running the same irreversible work.
        """
        run = await self._session.scalar(
            select(AgentRun)
            .where(AgentRun.status == RunStatus.QUEUED)
            .order_by(AgentRun.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if run is None:
            return None
        run.status = RunStatus.RUNNING
        run.started_at = run.started_at or datetime.now(UTC)
        await self._session.flush()
        return run

    async def spend_this_month(self, employee_id: uuid.UUID, *, since: datetime) -> float:
        """What this employee's runs have cost so far this month."""
        total = await self._session.scalar(
            select(func.coalesce(func.sum(AgentRun.cost_usd), 0)).where(
                AgentRun.employee_id == employee_id, AgentRun.created_at >= since
            )
        )
        return float(total or 0)

    # --- steps --------------------------------------------------------------- #
    def add_step(self, step: AgentStep) -> AgentStep:
        self._session.add(step)
        return step

    async def steps(self, run_id: uuid.UUID) -> Sequence[AgentStep]:
        result = await self._session.execute(
            select(AgentStep).where(AgentStep.run_id == run_id).order_by(AgentStep.number)
        )
        return result.scalars().all()

    # --- approvals ----------------------------------------------------------- #
    def add_approval(self, approval: AgentApproval) -> AgentApproval:
        self._session.add(approval)
        return approval

    async def pending_approval(self, run_id: uuid.UUID) -> AgentApproval | None:
        result = await self._session.scalar(
            select(AgentApproval)
            .where(
                AgentApproval.run_id == run_id,
                AgentApproval.decision == ApprovalDecision.PENDING,
            )
            .order_by(AgentApproval.created_at.desc())
            .limit(1)
        )
        return result

    async def pending_for(self, employee_id: uuid.UUID) -> Sequence[AgentApproval]:
        """Everything waiting on this person, newest first."""
        result = await self._session.execute(
            select(AgentApproval)
            .join(AgentRun, AgentRun.id == AgentApproval.run_id)
            .where(
                AgentRun.employee_id == employee_id,
                AgentApproval.decision == ApprovalDecision.PENDING,
            )
            .order_by(AgentApproval.created_at.desc())
        )
        return result.scalars().all()

    # --- settings ------------------------------------------------------------ #
    async def settings(self) -> AgentSettings:
        """The workspace's switches, created off on first read.

        Created rather than defaulted in code so an admin has a row to edit,
        and `enabled=False` so the agent is never switched on by a migration.
        """
        row = await self._session.scalar(select(AgentSettings).limit(1))
        if row is None:
            row = AgentSettings()
            self._session.add(row)
            await self._session.flush()
        return row

    async def flush(self) -> None:
        await self._session.flush()
