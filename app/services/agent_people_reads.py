"""Attendance, leave and holidays, as the assistant reads them.

Every read goes through the SAME service the dashboard uses, called as the
person asking. Nothing here decides who may see whom - the services do, using
the scope rules on the Roles & Access page:

* attendance follows the role's reach (self, reporting tree, department, org);
* leave is narrower on purpose - an admin does not see other people's leave,
  only HR and the person's own manager do, exactly as the page says;
* balances go through the same check the leave screen uses, and each read is
  written to the audit log like any other.

So the assistant can never see more than its user could by opening the page
themselves. What this module adds is only shape: compact rows a model can
read, and names instead of ids.

Two things are kept out even where the service would return them: why
somebody else took leave, and anything to do with pay. The first is the
person's and their manager's business, and an assistant summarising it to
anyone is a worse place for it than an approval screen; the second is not
this module's to touch at all.
"""

from __future__ import annotations

import difflib
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError
from app.models.employee import Employee
from app.repositories.employee import EmployeeRepository
from app.schemas.auth import CurrentUser
from app.services.attendance_policy_service import AttendancePolicyService
from app.services.attendance_service import AttendanceService
from app.services.holiday_service import HolidayService
from app.services.leave_service import LeaveService

#: Two weeks answers "this week" and "last week" without a date range.
DEFAULT_DAYS = 14
MAX_DAYS = 92
#: Plenty for "what is coming up", cheap to send every turn.
UPCOMING_HOLIDAYS = 6
LEAVE_ROWS = 25


class PersonNotFound(Exception):
    """A name that matches nobody the caller can see, with the near misses."""

    def __init__(self, name: str, nearest: list[str]) -> None:
        super().__init__(name)
        self.name = name
        self.nearest = nearest


def _clock(moment: datetime | None, zone: ZoneInfo) -> str | None:
    return moment.astimezone(zone).strftime("%H:%M") if moment else None


def _hours(minutes: int) -> str:
    return f"{minutes // 60}h {minutes % 60:02d}m"


class PeopleReads:
    def __init__(
        self,
        employees: EmployeeRepository,
        attendance: AttendanceService,
        leave: LeaveService,
        holidays: HolidayService,
        policy: AttendancePolicyService,
    ) -> None:
        self._employees = employees
        self._attendance = attendance
        self._leave = leave
        self._holidays = holidays
        self._policy = policy

    # --- who ------------------------------------------------------------------ #
    async def resolve(self, caller: CurrentUser, name: str | None) -> Employee:
        """The person a question is about: the caller, or someone they can see.

        Matched only among the people in the caller's own scope, so a name
        outside it reads as "nobody by that name" - never as "someone you are
        not allowed to see", which would itself say they exist.
        """
        if not name or name.strip().lower() in {"me", "my", "myself", "i"}:
            me = await self._employees.get(caller.employee_id)
            if me is None:
                raise NotFoundError()
            return me
        visible = await self._employees.all_in_scope(caller)
        wanted = name.strip().lower()
        exact = [e for e in visible if e.full_name.lower() == wanted]
        partial = [e for e in visible if wanted in e.full_name.lower()]
        if len(exact) == 1 or (not exact and len(partial) == 1):
            return (exact or partial)[0]
        names = [e.full_name for e in visible]
        raise PersonNotFound(name, difflib.get_close_matches(name, names, n=3, cutoff=0.4))

    async def _zone(self) -> tuple[ZoneInfo, date]:
        spec = await self._policy.spec()
        zone = ZoneInfo(spec.timezone)
        return zone, datetime.now(zone).date()

    # --- attendance ----------------------------------------------------------- #
    async def attendance(
        self, caller: CurrentUser, person: Employee, start: date | None, end: date | None
    ) -> dict[str, Any]:
        """Day by day for one person, plus the counts a question usually wants."""
        zone, today = await self._zone()
        last = min(end or today, today)
        first = start or last - timedelta(days=DEFAULT_DAYS - 1)
        if (last - first).days >= MAX_DAYS:
            first = last - timedelta(days=MAX_DAYS - 1)
        rows = await self._attendance.range(
            caller, first.isoformat(), last.isoformat(), employee_id=person.id
        )
        days = [
            {
                "date": row.day,
                "status": row.status.value,
                "in": _clock(row.login_at, zone),
                "out": _clock(row.logout_at, zone),
                "worked": _hours(row.worked_minutes),
                "late": row.late_login,
            }
            for row in rows
        ]
        counts = Counter(day["status"] for day in days)
        return {
            "person": person.full_name,
            "from": first.isoformat(),
            "to": last.isoformat(),
            "summary": dict(counts),
            "late_days": sum(1 for day in days if day["late"]),
            "days": days,
        }

    # --- leave ----------------------------------------------------------------- #
    async def balance(self, caller: CurrentUser, person: Employee) -> dict[str, Any]:
        result = await self._leave.balance(caller, person.id)
        return {
            "person": person.full_name,
            "year": f"{result.leave_year_start} to {result.leave_year_end}",
            "balances": [
                {
                    "type": b.leave_type.value,
                    "allocated": b.allocated,
                    "used": b.used,
                    "pending": b.pending,
                    "remaining": b.remaining + 0.0,  # never "-0.0"
                }
                for b in result.balances
                # A type with no allowance that was never used (unpaid, for most
                # people) is noise in an answer about what is left.
                if b.allocated or b.used or b.pending
            ],
        }

    async def leaves(self, caller: CurrentUser, status: str | None) -> list[dict[str, Any]]:
        """Leave requests the caller may see, newest first. Reasons only on
        the caller's own requests - see the module note."""
        rows, _total = await self._leave.list_for_caller(caller, offset=0, limit=LEAVE_ROWS)
        people = await self._employees.get_many(list({leave.employee_id for leave, _ in rows}))
        out = []
        for leave, _comments in rows:
            if status and leave.status.value != status:
                continue
            owner = people.get(leave.employee_id)
            entry: dict[str, Any] = {
                "person": owner.full_name if owner else "Someone",
                "type": leave.leave_type.value,
                "from": leave.start_date.date().isoformat(),
                "to": leave.end_date.date().isoformat(),
                "status": leave.status.value,
            }
            if leave.employee_id == caller.employee_id and leave.reason:
                entry["reason"] = leave.reason
            out.append(entry)
        return out

    # --- holidays -------------------------------------------------------------- #
    async def holidays(self, limit: int = UPCOMING_HOLIDAYS) -> list[dict[str, str]]:
        """The next company holidays. The same list for everyone."""
        _zone, today = await self._zone()
        rows, _total = await self._holidays.list_all(offset=0, limit=500)
        upcoming = [h for h in rows if h.date >= today][:limit]
        return [
            {"name": h.name, "date": h.date.isoformat(), "day": h.date.strftime("%A")}
            for h in upcoming
        ]


def build_people_reads(session: AsyncSession) -> PeopleReads:
    """Wired from a bare session, the same way `deps` wires the API.

    For the agent's tool runtime, which runs in a request AND in the worker;
    mirroring the constructor here keeps the two from drifting apart.
    """
    from app.core.config import get_settings
    from app.repositories.activity import ActivityRepository
    from app.repositories.attendance_override import AttendanceOverrideRepository
    from app.repositories.attendance_policy import AttendancePolicyRepository
    from app.repositories.audit import AuditRepository
    from app.repositories.holiday import HolidayRepository
    from app.repositories.leave import LeaveRepository
    from app.repositories.leave_allocation import LeaveAllocationRepository
    from app.repositories.leave_comment import LeaveCommentRepository
    from app.repositories.leave_policy import LeavePolicyRepository
    from app.repositories.leave_tier_quota import LeaveTierQuotaRepository
    from app.repositories.notification import NotificationRepository
    from app.repositories.out_of_office import OutOfOfficeRepository
    from app.repositories.regularization import RegularizationRepository
    from app.repositories.work_session import WorkSessionRepository
    from app.services.email_service import EmailService
    from app.services.leave_policy_service import LeavePolicyService
    from app.services.notification_service import NotificationService

    employees = EmployeeRepository(session)
    audit = AuditRepository(session)
    holidays = HolidayRepository(session)
    leaves = LeaveRepository(session)
    policy = AttendancePolicyService(AttendancePolicyRepository(session), audit)
    attendance = AttendanceService(
        employees,
        ActivityRepository(session),
        WorkSessionRepository(session),
        policy,
        RegularizationRepository(session),
        AttendanceOverrideRepository(session),
        holidays,
        leaves,
        OutOfOfficeRepository(session),
        audit,
    )
    leave = LeaveService(
        leaves,
        LeaveCommentRepository(session),
        employees,
        audit,
        NotificationService(NotificationRepository(session)),
        EmailService(get_settings()),
        LeavePolicyService(LeavePolicyRepository(session), audit),
        holidays,
        LeaveAllocationRepository(session),
        policy,
        LeaveTierQuotaRepository(session),
    )
    return PeopleReads(employees, attendance, leave, HolidayService(holidays, audit), policy)
