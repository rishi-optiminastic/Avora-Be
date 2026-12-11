"""What the assistant costs, and the limits on it. Admins only.

Everything here reads and writes workspace-wide money settings, so every
change is written to the audit log with who made it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

from app.core.exceptions import AuthorizationError, NotFoundError, ValidationError
from app.repositories.agent_run import AgentRunRepository
from app.repositories.agent_usage import AgentUsageRepository
from app.repositories.audit import AuditRepository
from app.repositories.employee import EmployeeRepository
from app.schemas.agent_admin import (
    AgentAdminSettings,
    AgentDaySpend,
    AgentPersonUsage,
    AgentUsageOverview,
    AgentUserLimitWrite,
)
from app.schemas.auth import CurrentUser


def _window(month: str | None) -> tuple[str, datetime, datetime]:
    """`2026-12` as a UTC [start, end) window. Defaults to this month."""
    today = datetime.now(UTC).date()
    try:
        first = date.fromisoformat(f"{month}-01") if month else today.replace(day=1)
    except ValueError as exc:
        raise ValidationError("Give the month as YYYY-MM.") from exc
    after = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    start = datetime(first.year, first.month, 1, tzinfo=UTC)
    end = datetime(after.year, after.month, 1, tzinfo=UTC)
    return first.strftime("%Y-%m"), start, end


class AgentAdminService:
    def __init__(
        self,
        runs: AgentRunRepository,
        usage: AgentUsageRepository,
        employees: EmployeeRepository,
        audit: AuditRepository,
    ) -> None:
        self._runs = runs
        self._usage = usage
        self._employees = employees
        self._audit = audit

    @staticmethod
    def _require_admin(caller: CurrentUser) -> None:
        if not caller.is_admin:
            raise AuthorizationError()

    async def _settings_read(self) -> AgentAdminSettings:
        s = await self._runs.settings()
        return AgentAdminSettings(
            enabled=s.enabled,
            max_run_cost_usd=float(s.max_run_cost_usd),
            monthly_employee_cost_usd=float(s.monthly_employee_cost_usd),
            max_steps=s.max_steps,
        )

    async def overview(self, caller: CurrentUser, month: str | None) -> AgentUsageOverview:
        """One month: totals, spend per day, and every active person."""
        self._require_admin(caller)
        label, start, end = _window(month)
        settings = await self._settings_read()
        used = await self._usage.per_person(start, end)
        limits = {row.employee_id: row for row in await self._usage.all_limits()}
        people = []
        for employee in await self._employees.all_in_scope(caller):
            row = used.get(employee.id, {"runs": 0, "chats": 0, "cost": 0.0, "last": None})
            limit = limits.get(employee.id)
            custom = limit is not None and limit.monthly_cost_usd is not None
            people.append(
                AgentPersonUsage(
                    employee_id=employee.id,
                    name=employee.full_name,
                    department=employee.department,
                    runs=row["runs"],
                    chats=row["chats"],
                    spent_usd=round(row["cost"], 4),
                    cap_usd=(
                        float(limit.monthly_cost_usd)  # type: ignore[union-attr,arg-type]
                        if custom
                        else settings.monthly_employee_cost_usd
                    ),
                    custom_cap=custom,
                    enabled=limit.enabled if limit is not None else True,
                    last_used_at=row["last"],
                )
            )
        people.sort(key=lambda p: (-p.spent_usd, p.name))
        daily = await self._usage.per_day(start, end)
        days = []
        cursor = start.date()
        while cursor < end.date():
            key = cursor.isoformat()
            days.append(AgentDaySpend(date=key, cost_usd=round(daily.get(key, 0.0), 4)))
            cursor += timedelta(days=1)
        return AgentUsageOverview(
            month=label,
            settings=settings,
            total_usd=round(sum(p.spent_usd for p in people), 4),
            runs=sum(p.runs for p in people),
            chats=sum(p.chats for p in people),
            active_people=sum(1 for p in people if p.runs or p.chats),
            by_day=days,
            people=people,
        )

    async def update_settings(
        self, caller: CurrentUser, payload: AgentAdminSettings
    ) -> AgentAdminSettings:
        self._require_admin(caller)
        s = await self._runs.settings()
        s.enabled = payload.enabled
        s.max_run_cost_usd = payload.max_run_cost_usd
        s.monthly_employee_cost_usd = payload.monthly_employee_cost_usd
        s.max_steps = payload.max_steps
        await self._runs.flush()
        await self._audit.append(
            actor=str(caller.employee_id),
            action=(
                f"agent.settings.update enabled={payload.enabled} "
                f"per_run={payload.max_run_cost_usd} per_month={payload.monthly_employee_cost_usd}"
            ),
            target="agent_settings",
        )
        return await self._settings_read()

    async def set_limit(
        self, caller: CurrentUser, employee_id: uuid.UUID, payload: AgentUserLimitWrite
    ) -> None:
        self._require_admin(caller)
        employee = await self._employees.get(employee_id)
        if employee is None or not employee.is_active:
            raise NotFoundError()
        await self._usage.upsert_limit(
            employee_id, enabled=payload.enabled, monthly_cost_usd=payload.monthly_cost_usd
        )
        await self._audit.append(
            actor=str(caller.employee_id),
            action=(
                f"agent.limit.set enabled={payload.enabled} "
                f"per_month={payload.monthly_cost_usd if payload.monthly_cost_usd else 'default'}"
            ),
            target=f"employee:{employee_id}",
        )
