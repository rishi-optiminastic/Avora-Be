"""Regularization data access — requests, approved-day lookups, monthly counts."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.regularization import Regularization, RegularizationStatus


class RegularizationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        employee_id: uuid.UUID,
        day: str,
        reason: str | None,
        requested_clock_in_at: datetime | None = None,
        requested_clock_out_at: datetime | None = None,
    ) -> Regularization:
        reg = Regularization(
            employee_id=employee_id,
            day=day,
            reason=reason,
            requested_clock_in_at=requested_clock_in_at,
            requested_clock_out_at=requested_clock_out_at,
        )
        self._session.add(reg)
        await self._session.flush()
        return reg

    async def get(self, reg_id: uuid.UUID) -> Regularization | None:
        return await self._session.get(Regularization, reg_id)

    async def get_active_for_day(self, employee_id: uuid.UUID, day: str) -> Regularization | None:
        """A pending or approved request already on that day (block duplicates)."""
        rows = await self._session.execute(
            select(Regularization).where(
                Regularization.employee_id == employee_id,
                Regularization.day == day,
                Regularization.status != RegularizationStatus.REJECTED,
            )
        )
        return rows.scalars().first()

    async def list_for_employees(
        self,
        employee_ids: Sequence[uuid.UUID],
        *,
        month: str | None = None,
        status: RegularizationStatus | None = None,
    ) -> Sequence[Regularization]:
        if not employee_ids:
            return []
        stmt = select(Regularization).where(Regularization.employee_id.in_(employee_ids))
        if month is not None:
            stmt = stmt.where(Regularization.day.startswith(month))
        if status is not None:
            stmt = stmt.where(Regularization.status == status)
        rows = await self._session.execute(stmt.order_by(Regularization.day.desc()))
        return rows.scalars().all()

    async def approved_days(
        self, employee_ids: Sequence[uuid.UUID], start_day: str, end_day: str
    ) -> dict[uuid.UUID, set[str]]:
        """Days forced to FULL_DAY by an approved credit, per employee.

        Time corrections are deliberately NOT here. They have already been
        applied to the work session, so the day is judged on its corrected
        hours like any other; listing them would force a full day on someone
        whose real, now-accurate hours do not earn one.
        """
        if not employee_ids:
            return {}
        rows = await self._session.execute(
            select(Regularization.employee_id, Regularization.day).where(
                Regularization.employee_id.in_(employee_ids),
                Regularization.status == RegularizationStatus.APPROVED,
                Regularization.requested_clock_out_at.is_(None),
                Regularization.day >= start_day,
                Regularization.day <= end_day,
            )
        )
        out: dict[uuid.UUID, set[str]] = {}
        for emp_id, day in rows.all():
            out.setdefault(emp_id, set()).add(day)
        return out

    async def count_approved_in_month(self, employee_id: uuid.UUID, month: str) -> int:
        """Credits spent this month. Time corrections are free and excluded:
        charging for a forgotten punch would spend the allowance meant for
        genuine lateness, and a correction grants nothing on its own anyway."""
        total = await self._session.scalar(
            select(func.count())
            .select_from(Regularization)
            .where(
                Regularization.employee_id == employee_id,
                Regularization.status == RegularizationStatus.APPROVED,
                Regularization.requested_clock_out_at.is_(None),
                Regularization.day.startswith(month),
            )
        )
        return int(total or 0)

    async def flush(self) -> None:
        await self._session.flush()
