"""Resignation data access — the only place resignation queries are built.

Row scope: an employee sees their own, plus (read-only) their direct reports'
via the `manager_id` reporting line; HR/Admin see everyone's. Scope is derived
from the caller's server-side record, never a client field (Golden rule #3).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee, Role
from app.models.resignation import Resignation, ResignationStatus
from app.schemas.auth import CurrentUser
from app.schemas.resignation import ResignationCreate


class ResignationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def _scope_clause(self, caller: CurrentUser) -> ColumnElement[bool] | None:
        """None => unrestricted (HR/Admin). Everyone else sees their own, and a
        reporting manager also sees their direct reports' - whatever role they
        hold, because the reporting line grants scope, not the title (5.3).

        Seeing is not deciding: only HR/Admin decide (`ResignationService`).
        VIEWER never picks people up from the org chart (explicit scope only).
        """
        if caller.role in (Role.ADMIN, Role.HR):
            return None
        own = Resignation.employee_id == caller.employee_id
        if caller.role is Role.VIEWER:
            return own
        resigner_manager = (
            select(Employee.manager_id)
            .where(Employee.id == Resignation.employee_id)
            .scalar_subquery()
        )
        return own | (resigner_manager == caller.employee_id)

    async def create(
        self, payload: ResignationCreate, *, employee_id: uuid.UUID, last_working_day: date
    ) -> Resignation:
        row = Resignation(
            employee_id=employee_id,
            reason=payload.reason,
            last_working_day=last_working_day,
        )
        self._session.add(row)
        await self._session.flush()
        return row

    async def get(self, resignation_id: uuid.UUID) -> Resignation | None:
        return await self._session.get(Resignation, resignation_id)

    async def get_in_scope(
        self, caller: CurrentUser, resignation_id: uuid.UUID
    ) -> Resignation | None:
        stmt = select(Resignation).where(Resignation.id == resignation_id)
        clause = self._scope_clause(caller)
        if clause is not None:
            stmt = stmt.where(clause)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def has_active(self, employee_id: uuid.UUID) -> bool:
        """A pending (submitted) resignation already on file — used to block a
        second one while the first is undecided."""
        stmt = select(func.count()).where(
            Resignation.employee_id == employee_id,
            Resignation.status == ResignationStatus.SUBMITTED,
        )
        return bool(await self._session.scalar(stmt))

    async def list_for_scope(
        self, caller: CurrentUser, *, offset: int, limit: int
    ) -> tuple[Sequence[Resignation], int]:
        stmt = select(Resignation)
        clause = self._scope_clause(caller)
        if clause is not None:
            stmt = stmt.where(clause)
        total = await self._session.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = await self._session.execute(
            stmt.order_by(Resignation.created_at.desc()).offset(offset).limit(limit)
        )
        return rows.scalars().all(), int(total or 0)

    async def flush(self) -> None:
        await self._session.flush()
