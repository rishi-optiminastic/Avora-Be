"""Queries for what the assistant spent, and per-person limits."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_run import AgentRun
from app.models.agent_usage import AgentUsage, AgentUserLimit


class AgentUsageRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, usage: AgentUsage) -> AgentUsage:
        self._session.add(usage)
        return usage

    async def spent(self, employee_id: uuid.UUID, *, since: datetime) -> float:
        """Everything one person spent since a moment: jobs AND chat."""
        runs = await self._session.scalar(
            select(func.coalesce(func.sum(AgentRun.cost_usd), 0)).where(
                AgentRun.employee_id == employee_id, AgentRun.created_at >= since
            )
        )
        chat = await self._session.scalar(
            select(func.coalesce(func.sum(AgentUsage.cost_usd), 0)).where(
                AgentUsage.employee_id == employee_id, AgentUsage.created_at >= since
            )
        )
        return float(runs or 0) + float(chat or 0)

    async def limit_for(self, employee_id: uuid.UUID) -> AgentUserLimit | None:
        result: AgentUserLimit | None = await self._session.scalar(
            select(AgentUserLimit).where(AgentUserLimit.employee_id == employee_id)
        )
        return result

    async def all_limits(self) -> Sequence[AgentUserLimit]:
        result = await self._session.execute(select(AgentUserLimit))
        return result.scalars().all()

    async def upsert_limit(
        self, employee_id: uuid.UUID, *, enabled: bool, monthly_cost_usd: float | None
    ) -> AgentUserLimit:
        row = await self.limit_for(employee_id)
        if row is None:
            row = AgentUserLimit(employee_id=employee_id)
            self._session.add(row)
        row.enabled = enabled
        row.monthly_cost_usd = monthly_cost_usd
        await self._session.flush()
        return row

    async def per_person(self, start: datetime, end: datetime) -> dict[uuid.UUID, dict[str, Any]]:
        """Jobs and chat per person in a window: counts, cost, last use."""
        out: dict[uuid.UUID, dict[str, Any]] = {}

        def slot(employee_id: uuid.UUID) -> dict[str, Any]:
            return out.setdefault(employee_id, {"runs": 0, "chats": 0, "cost": 0.0, "last": None})

        runs = await self._session.execute(
            select(
                AgentRun.employee_id,
                func.count(),
                func.coalesce(func.sum(AgentRun.cost_usd), 0),
                func.max(AgentRun.created_at),
            )
            .where(AgentRun.created_at >= start, AgentRun.created_at < end)
            .group_by(AgentRun.employee_id)
        )
        for employee_id, count, cost, last in runs.all():
            row = slot(employee_id)
            row["runs"], row["cost"], row["last"] = int(count), float(cost), last
        chats = await self._session.execute(
            select(
                AgentUsage.employee_id,
                func.count(),
                func.coalesce(func.sum(AgentUsage.cost_usd), 0),
                func.max(AgentUsage.created_at),
            )
            .where(AgentUsage.created_at >= start, AgentUsage.created_at < end)
            .group_by(AgentUsage.employee_id)
        )
        for employee_id, count, cost, last in chats.all():
            row = slot(employee_id)
            row["chats"] = int(count)
            row["cost"] += float(cost)
            if last is not None and (row["last"] is None or last > row["last"]):
                row["last"] = last
        return out

    async def per_day(self, start: datetime, end: datetime) -> dict[str, float]:
        """Total spend per calendar day (UTC) in a window."""
        totals: dict[str, float] = {}
        for model, column in ((AgentRun, AgentRun.cost_usd), (AgentUsage, AgentUsage.cost_usd)):
            day = func.date(model.created_at)
            rows = await self._session.execute(
                select(day, func.coalesce(func.sum(column), 0))
                .where(model.created_at >= start, model.created_at < end)
                .group_by(day)
            )
            for when, cost in rows.all():
                key = str(when)
                totals[key] = totals.get(key, 0.0) + float(cost)
        return totals
