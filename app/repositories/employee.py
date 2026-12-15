"""Employee data access. The ONLY place employee queries are built.

All queries are parameterized through the ORM (Security rule 5.6). Scope-aware
helpers (`list_for_scope`) take the caller's identity and constrain rows to what
that caller may see (Golden rule #3).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import ColumnElement, Select, and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError
from app.core.names import clean_display_name, is_placeholder_name
from app.models.employee import Employee, EmployeeStatus, Gender, Role, TrackingMode
from app.models.leave import Leave, LeaveStatus
from app.models.resignation import Resignation, ResignationStatus
from app.models.work_session import WorkSession
from app.schemas.auth import CurrentUser

# "Is this workspace's own personnel" - the one expression that says so.
#
# A guest holds an account here to administer or observe this workspace on
# behalf of another one. Every query answering "who works here" carries this:
# the directory and its headcount, the attendance and activity rollups, the
# leave/EOD scope, direct reports, and the org-wide roster that payroll and the
# celebration broadcast run on. Without it, granting an HQ admin a second
# workspace enrolled them in its payroll.
#
# Queries answering "who can ACT here" deliberately leave it off - `list_admins`,
# `list_by_role` and `list_payroll_managers` are notification and capability
# lookups, and a guest admin is there precisely to be one.
_STAFF_ONLY = Employee.is_guest.is_(False)

# `hr_external_id` prefixes for rows created inside the PMS rather than by HR.
# A row carrying one is a placeholder that the first HR sync for the same work
# email claims, instead of creating a duplicate person.
SYNTHETIC_EXTERNAL_ID_PREFIXES = ("manual:", "invite:")


def has_synthetic_external_id(employee: Employee) -> bool:
    return employee.hr_external_id.startswith(SYNTHETIC_EXTERNAL_ID_PREFIXES)


@dataclass(frozen=True, slots=True)
class EmploymentPeriod:
    """A span of local office days and the UTC instants that bound it."""

    first_day: date
    last_day: date
    start_utc: datetime
    end_utc: datetime  # exclusive


@dataclass(frozen=True, slots=True)
class LeaverEvidence:
    """What the database knows about when an offboarded person last worked."""

    last_working_day: date | None
    last_session_at: datetime | None
    last_leave_end_at: datetime | None


def reporting_tree_ids(manager_id: uuid.UUID) -> Select[tuple[uuid.UUID]]:
    """Everyone below `manager_id` in the reporting tree: their direct reports,
    those people's reports, and so on down.

    A recursive CTE over `manager_id`. `UNION` (not `UNION ALL`) drops rows it
    has already produced, so a cycle in bad HR data ends instead of looping.
    Unnamed, so two uses in one statement never collide.
    """
    tree = select(Employee.id).where(Employee.manager_id == manager_id).cte(recursive=True)
    tree = tree.union(select(Employee.id).where(Employee.manager_id == tree.c.id))
    return select(tree.c.id)


class EmployeeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, employee_id: uuid.UUID) -> Employee | None:
        return await self._session.get(Employee, employee_id)

    async def get_by_external_id(self, hr_external_id: str) -> Employee | None:
        result = await self._session.execute(
            select(Employee).where(Employee.hr_external_id == hr_external_id)
        )
        return result.scalar_one_or_none()

    async def get_by_work_email(self, work_email: str) -> Employee | None:
        result = await self._session.execute(
            select(Employee).where(Employee.work_email == work_email)
        )
        return result.scalar_one_or_none()

    async def find_by_work_email_insensitive(self, work_email: str) -> Employee | None:
        """Email lookup that ignores case, for matching records from another
        system. Login keeps the exact `get_by_work_email`. Two rows differing
        only in case are ambiguous: refuse rather than pick one at random."""
        result = await self._session.execute(
            select(Employee).where(func.lower(Employee.work_email) == work_email.lower()).limit(2)
        )
        rows = result.scalars().all()
        if len(rows) > 1:
            raise ConflictError("Two employees share this work email (differing only in case).")
        return rows[0] if rows else None

    async def claim_for_hr(self, employee: Employee, hr_external_id: str) -> None:
        """Hand a PMS-created placeholder row over to its HR record. Keeps the
        row (and with it role, devices, history); only the join key changes."""
        employee.hr_external_id = hr_external_id
        await self._session.flush()

    async def get_by_biometric_id(self, biometric_id: str) -> Employee | None:
        """Resolve an employee by their attendance-device enrollment id.

        The same device id can legitimately match more than one row. Offboarding
        soft-deletes an employee and keeps the record (rule 8), so someone who
        rejoins and is re-enrolled on the same finger has an old inactive row and
        a new active one. `scalar_one_or_none` RAISED on that, and because ingest
        resolves every punch in a batch, a single duplicate made the whole upload
        500 and a day of office punches vanished.

        Prefer the active record, then the most recent, so the answer is stable
        rather than whichever row the planner happened to return first.
        """
        result = await self._session.execute(
            select(Employee)
            .where(Employee.biometric_id == biometric_id)
            .order_by(Employee.is_active.desc(), Employee.created_at.desc())
            .limit(1)
        )
        return result.scalars().first()

    async def tracking_mode(self, employee_id: uuid.UUID) -> TrackingMode:
        """The ingest gate reads this on every sample — a single indexed lookup."""
        mode = await self._session.scalar(
            select(Employee.tracking_mode).where(Employee.id == employee_id)
        )
        return mode or TrackingMode.WORK

    async def set_tracking_mode(self, employee: Employee, mode: TrackingMode) -> None:
        employee.tracking_mode = mode
        await self._session.flush()

    async def update_profile(
        self,
        employee: Employee,
        *,
        full_name: str,
        job_title: str | None,
        timezone: str | None,
        date_of_birth: date,
        gender: Gender,
    ) -> None:
        employee.full_name = full_name
        employee.job_title = job_title
        employee.timezone = timezone
        employee.date_of_birth = date_of_birth
        employee.gender = gender
        await self._session.flush()

    # The only profile attributes an admin/HR PATCH may set (role/email/identity
    # keys are deliberately excluded — see AdminProfileUpdate). The whitelist
    # guards setattr against ever touching anything outside this set.
    _ADMIN_PROFILE_FIELDS = frozenset(
        {
            "full_name",
            "department",
            "location",
            "job_title",
            "manager_id",
            "timezone",
            "hire_date",
            "date_of_birth",
            "gender",
            "biometric_id",
            "probation_months",
        }
    )

    async def admin_update_profile(self, employee: Employee, fields: dict[str, object]) -> None:
        """Apply ONLY the supplied profile fields (PATCH semantics — keys the client
        omitted are left untouched, so a single-field edit can't blank the rest)."""
        for key, value in fields.items():
            if key in self._ADMIN_PROFILE_FIELDS:
                setattr(employee, key, value)
        await self._session.flush()

    async def set_buddy(self, employee: Employee, buddy_id: uuid.UUID | None) -> None:
        employee.buddy_id = buddy_id
        await self._session.flush()

    # The employee columns the Circle sync may set (guards setattr).
    _CIRCLE_FIELDS = frozenset({"employee_number", "location", "manager_id", "circle_linked_at"})

    async def apply_circle_fields(self, employee: Employee, fields: dict[str, object]) -> None:
        """Circle's values for the employee columns Circle owns, and the link
        marker. Never touches role or any privilege (rule 5.5)."""
        for key, value in fields.items():
            if key in self._CIRCLE_FIELDS:
                setattr(employee, key, value)
        await self._session.flush()

    async def set_active(self, employee: Employee, is_active: bool) -> None:
        employee.is_active = is_active
        await self._session.flush()

    async def set_work_email(self, employee: Employee, work_email: str) -> None:
        """Move the roster's identity key. Stored lower-case, because login
        matches the token's address against this column exactly."""
        employee.work_email = work_email
        await self._session.flush()

    async def set_avatar(
        self,
        employee: Employee,
        *,
        object_key: str | None,
        content: bytes | None,
        content_type: str,
    ) -> None:
        employee.avatar_object_key = object_key
        employee.avatar_content = content
        employee.avatar_content_type = content_type
        await self._session.flush()

    async def create_direct(
        self, *, work_email: str, full_name: str, role: Role, profile: dict[str, object]
    ) -> Employee:
        """Create an employee that admin/HR entered by hand — no invite, no HR sync.

        Produces exactly the same row `create_from_invite` does (active, role set,
        synthetic external id so a later HR sync can still claim the person); the
        `manual:` prefix is what distinguishes the two provenances. The remaining
        profile fields go through `admin_update_profile`, so the same whitelist
        that guards an edit guards a create — there is no second way in.
        """
        employee = Employee(
            hr_external_id=f"manual:{uuid.uuid4()}",
            work_email=work_email,
            full_name=full_name,
            role=role,
            status=EmployeeStatus.ACTIVE,
            is_active=True,
        )
        self._session.add(employee)
        await self._session.flush()
        if profile:
            await self.admin_update_profile(employee, profile)
        return employee

    async def create_from_invite(
        self, *, work_email: str, full_name: str, role: Role, department: str | None = None
    ) -> Employee:
        """Provision an employee when an admin invite is accepted.

        Unlike the HR upsert, this DOES set the role — accepting an admin-issued
        invite is the in-PMS, admin-authorised path that grants it (rule 5.5).
        The synthetic hr_external_id keeps the unique key satisfied until/if HR
        later syncs this person.
        """
        employee = Employee(
            hr_external_id=f"invite:{uuid.uuid4()}",
            work_email=work_email,
            full_name=full_name,
            role=role,
            department=department,
            status=EmployeeStatus.ACTIVE,
            is_active=True,
        )
        self._session.add(employee)
        await self._session.flush()
        return employee

    async def readmit_from_invite(
        self, employee: Employee, *, role: Role, department: str | None
    ) -> None:
        """Re-admit a previously de-activated (offboarded) employee when they
        accept a fresh admin invite. Without this, an accepted invite would leave
        an existing is_active=False row untouched — the backend 401s every request
        for an inactive employee and the invite-only gate rejects re-sign-in.
        Reactivating + re-applying the invited role/department is the in-PMS,
        admin-authorised re-admission path (mirrors create_from_invite, rule 5.5)."""
        employee.is_active = True
        employee.status = EmployeeStatus.ACTIVE
        employee.role = role
        if department is not None:
            employee.department = department
        await self._session.flush()

    async def refresh_display_name(self, employee: Employee, provider_name: str | None) -> None:
        """Replace an email-derived placeholder with the provider's real name.

        Idempotent and conservative: does nothing unless the provider gave a
        usable name AND the stored name is still the auto-generated placeholder,
        so a curated or HR-synced name is never overwritten.
        """
        cleaned = clean_display_name(provider_name)
        if cleaned is None or cleaned == employee.full_name:
            return
        if not is_placeholder_name(employee.full_name, employee.work_email):
            return
        employee.full_name = cleaned
        await self._session.flush()

    def _scope_clause(self, caller: CurrentUser) -> list[ColumnElement[bool]]:
        """Row-level scope: what may THIS caller read? (Security rule 5.3)

        - admin / hr: whole org.
        - senior_manager: their whole department.
        - viewer: themselves only, whatever the org chart says.
        - everyone else: themselves, plus their whole reporting tree - direct
          reports and everyone under them (a manager sees their leads' teams).

        Scope is derived from the caller's server-side record, never from a
        client-supplied field. `senior_manager` resolves the caller's department
        with a correlated subquery so we needn't widen the token/CurrentUser.

        The direct-reports clause used to be gated on `role is MANAGER`, so a
        person who ran a team while carrying the INTERN or EXECUTIVE role saw
        only themselves - none of their reports' attendance, leave or
        regularizations, and no way to action any of it. Three people lead teams
        under those roles here, one of them with five requests stuck pending and
        invisible. What makes someone a report's manager is the reporting edge HR
        maintains, not the title beside their name, so the edge is what grants it.
        Access is still only ever along an existing `manager_id` link, the same
        relationship the MANAGER branch encoded - but note that this clause is
        the ONLY guard on the monitoring reads (screenshots, activity), so a lead
        now sees their reports' captures as a real manager always has.

        VIEWER is excluded on purpose. It is defined as read-only within an
        EXPLICITLY granted scope, so it must not pick up people implicitly just
        because the org chart points at it; a contractor left as someone's
        `manager_id` would otherwise gain their screenshots.
        """
        if caller.role in (Role.ADMIN, Role.HR):
            return []
        if caller.role is Role.VIEWER:
            return [Employee.id == caller.employee_id]
        if caller.role is Role.SENIOR_MANAGER:
            caller_department = (
                select(Employee.department)
                .where(Employee.id == caller.employee_id)
                .scalar_subquery()
            )
            return [Employee.department == caller_department]
        return [
            Employee.id.in_(reporting_tree_ids(caller.employee_id))
            | (Employee.id == caller.employee_id)
        ]

    def _personal_scope_clause(self, caller: CurrentUser) -> list[ColumnElement[bool]]:
        """Row-level scope for PERSONAL matters: leave and EOD.

        The same reporting-line rule as `_scope_clause`, with one difference:
        **admin is not org-wide here**. Running the workspace is not a reason to
        read what everyone asked time off for or wrote in their end-of-day note -
        those go to the person's reporting manager (org decision). An admin who
        manages people still sees their own reports, as any lead does.

        HR is unchanged: it administers leave balances, quotas and the org leave
        report, and it is who a request from someone with no manager on file
        falls to.

        This is deliberately NOT the scope used for administrative work. EOD
        draft GENERATION, payroll and attendance still read org-wide, because
        they are system operations over the roster rather than one person reading
        another's personal record.
        """
        if caller.role is Role.HR:
            return []
        if caller.role is Role.VIEWER:
            return [Employee.id == caller.employee_id]
        if caller.role is Role.SENIOR_MANAGER:
            caller_department = (
                select(Employee.department)
                .where(Employee.id == caller.employee_id)
                .scalar_subquery()
            )
            return [Employee.department == caller_department]
        return [(Employee.manager_id == caller.employee_id) | (Employee.id == caller.employee_id)]

    async def can_read_personal(self, caller: CurrentUser, target_id: uuid.UUID) -> bool:
        """`can_read`, but for leave/EOD - admin is not org-wide. See
        `_personal_scope_clause`."""
        stmt = select(Employee.id).where(
            Employee.id == target_id, *self._personal_scope_clause(caller)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def all_in_personal_scope(self, caller: CurrentUser) -> Sequence[Employee]:
        """`all_in_scope`, but for leave/EOD - admin is not org-wide. See
        `_personal_scope_clause`."""
        clauses = self._personal_scope_clause(caller)
        clauses.append(Employee.is_active.is_(True))
        clauses.append(_STAFF_ONLY)
        rows = await self._session.execute(
            select(Employee).where(*clauses).order_by(Employee.full_name)
        )
        return rows.scalars().all()

    async def can_read(self, caller: CurrentUser, target_id: uuid.UUID) -> bool:
        stmt = select(Employee.id).where(Employee.id == target_id, *self._scope_clause(caller))
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def list_for_scope(
        self,
        caller: CurrentUser,
        *,
        offset: int,
        limit: int,
        include_inactive: bool = False,
    ) -> tuple[Sequence[Employee], int]:
        clauses = self._scope_clause(caller)
        if not include_inactive:
            clauses.append(Employee.is_active.is_(True))
        clauses.append(_STAFF_ONLY)

        base = select(Employee).where(*clauses)
        total = await self._session.scalar(select(func.count()).select_from(base.subquery()))
        rows = await self._session.execute(
            base.order_by(Employee.full_name).offset(offset).limit(limit)
        )
        return rows.scalars().all(), int(total or 0)

    async def all_in_scope(self, caller: CurrentUser) -> Sequence[Employee]:
        """Every active employee visible to the caller (no pagination) — used by
        attendance/activity rollups that must include people with zero samples."""
        clauses = self._scope_clause(caller)
        clauses.append(Employee.is_active.is_(True))
        clauses.append(_STAFF_ONLY)
        rows = await self._session.execute(
            select(Employee).where(*clauses).order_by(Employee.full_name)
        )
        return rows.scalars().all()

    async def all_in_scope_for_period(
        self, caller: CurrentUser, period: EmploymentPeriod, *, org_wide: bool = False
    ) -> Sequence[Employee]:
        """Everyone visible to the caller who was on the books at some point in
        `period` - the roster for a historical register such as the monthly
        attendance report.

        Same scope clause as `all_in_scope` (Security rule 5.3); the difference
        is who counts as "on the books". People hired after the period ended are
        left out, and an inactive (offboarded) person is kept when there is
        evidence they were still employed during it, because HR settles a
        leaver's final month from this register.

        There is no "deactivated on" column, so the evidence is: an accepted
        resignation whose last working day falls on or after the period start,
        or any work session or approved leave inside the period. A leaver with
        none of those (offboarded without a resignation and never punched that
        month) cannot be told apart from someone who left years ago, and is
        omitted.

        `org_wide` drops the caller's viewing scope. Only for payroll, which
        authorizes the payroll grant itself before asking: a finance person
        who holds the grant processes everyone's salary, whatever their own
        role's viewing scope is.
        """
        start, end = period.start_utc, period.end_utc
        worked = select(WorkSession.id).where(
            WorkSession.employee_id == Employee.id,
            WorkSession.clock_in_at >= start,
            WorkSession.clock_in_at < end,
        )
        on_leave = select(Leave.id).where(
            Leave.employee_id == Employee.id,
            Leave.status == LeaveStatus.APPROVED,
            Leave.start_date < end,
            Leave.end_date >= start,
        )
        resigned = select(Resignation.id).where(
            Resignation.employee_id == Employee.id,
            Resignation.status == ResignationStatus.ACCEPTED,
            Resignation.last_working_day >= period.first_day,
        )
        clauses = [] if org_wide else self._scope_clause(caller)
        # Outside the or_ below, not inside it: a guest must be excluded whether
        # or not they happen to have a session, a leave or a resignation here.
        clauses.append(_STAFF_ONLY)
        clauses.append(or_(Employee.hire_date.is_(None), Employee.hire_date <= period.last_day))
        clauses.append(
            or_(
                Employee.is_active.is_(True),
                exists(worked),
                exists(on_leave),
                exists(resigned),
            )
        )
        rows = await self._session.execute(
            select(Employee).where(*clauses).order_by(Employee.full_name)
        )
        return rows.scalars().all()

    async def last_known_days(
        self, employee_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, LeaverEvidence]:
        """For offboarded people: the facts that bound their last day employed.

        The latest accepted resignation's last working day when there is one,
        plus the most recent work session and approved-leave end, so the caller
        can stop counting a leaver absent after they left.
        """
        if not employee_ids:
            return {}
        resigned = await self._session.execute(
            select(Resignation.employee_id, func.max(Resignation.last_working_day))
            .where(
                Resignation.employee_id.in_(employee_ids),
                Resignation.status == ResignationStatus.ACCEPTED,
            )
            .group_by(Resignation.employee_id)
        )
        sessions = await self._session.execute(
            select(WorkSession.employee_id, func.max(WorkSession.clock_in_at))
            .where(WorkSession.employee_id.in_(employee_ids))
            .group_by(WorkSession.employee_id)
        )
        leaves = await self._session.execute(
            select(Leave.employee_id, func.max(Leave.end_date))
            .where(Leave.employee_id.in_(employee_ids), Leave.status == LeaveStatus.APPROVED)
            .group_by(Leave.employee_id)
        )
        last_working: dict[uuid.UUID, date] = dict(resigned.tuples().all())
        last_session: dict[uuid.UUID, datetime] = dict(sessions.tuples().all())
        last_leave: dict[uuid.UUID, datetime] = dict(leaves.tuples().all())
        return {
            emp_id: LeaverEvidence(
                last_working_day=last_working.get(emp_id),
                last_session_at=last_session.get(emp_id),
                last_leave_end_at=last_leave.get(emp_id),
            )
            for emp_id in employee_ids
        }

    async def has_reports(self, employee_id: uuid.UUID) -> bool:
        """Whether anyone active reports to this person.

        The reporting edge, not the role title, is what makes someone a team
        lead - the same fact `_scope_clause` grants read access on. The UI needs
        it so a lead carrying the `employee`/`executive` role is offered the team
        views their data already supports.
        """
        row = await self._session.execute(
            select(Employee.id)
            .where(Employee.manager_id == employee_id, Employee.is_active.is_(True), _STAFF_ONLY)
            .limit(1)
        )
        return row.scalar_one_or_none() is not None

    async def list_by_role(self, role: Role) -> Sequence[Employee]:
        """All active employees with a given STORED role.

        For "the admins" use `list_admins()` instead: this matches the stored
        column exactly, so `Role.ADMIN` here excludes IT admins.
        """
        rows = await self._session.execute(
            select(Employee)
            .where(Employee.role == role, Employee.is_active.is_(True))
            .order_by(Employee.full_name)
        )
        return rows.scalars().all()

    async def list_admins(self) -> Sequence[Employee]:
        """Everyone who is effectively an admin, for notifying and addressing.

        Use this, NOT `list_by_role(Role.ADMIN)`, whenever you need "the admins".
        `CurrentUser._normalize_role` collapses IT_ADMIN into ADMIN for
        authorization, but it is deliberately only applied to the token-derived
        caller - the stored `employees.role` column keeps `it_admin`. A query on
        the stored column therefore misses every IT admin, so anything addressed
        to "the admins" silently skipped them. The org decision is that an IT
        admin IS an admin; this is where that holds for reads of the roster.
        """
        rows = await self._session.execute(
            select(Employee)
            .where(Employee.role.in_((Role.ADMIN, Role.IT_ADMIN)), Employee.is_active.is_(True))
            .order_by(Employee.full_name)
        )
        return rows.scalars().all()

    async def list_payroll_managers(self) -> Sequence[Employee]:
        """Active holders of the payroll-manager grant — the finance people who
        process pay and reimbursements without being HR."""
        rows = await self._session.execute(
            select(Employee)
            .where(Employee.payroll_manager.is_(True), Employee.is_active.is_(True))
            .order_by(Employee.full_name)
        )
        return rows.scalars().all()

    async def list_founders_office(self) -> Sequence[Employee]:
        """Active holders of the Founder's Office grant - the people who triage
        requests to meet the CEO."""
        rows = await self._session.execute(
            select(Employee)
            .where(Employee.founders_office.is_(True), Employee.is_active.is_(True))
            .order_by(Employee.full_name)
        )
        return rows.scalars().all()

    async def list_guests(self) -> Sequence[Employee]:
        """People from another workspace with an account in this one.

        The deliberate counterpart to `_STAFF_ONLY`: every other roster hides
        them, so without this nobody in this workspace could find out who
        outside it can read their payroll and attendance. That answer belongs
        to this workspace's own admins, which is why it is a list and not a
        secret.
        """
        rows = await self._session.execute(
            select(Employee)
            .where(
                or_(
                    and_(Employee.is_active.is_(True), Employee.is_guest.is_(True)),
                    # A former employee back with outside access: still inactive
                    # (still not personnel), but very much able to read things.
                    Employee.outside_access.is_(True),
                )
            )
            .order_by(Employee.full_name)
        )
        return rows.scalars().all()

    async def list_all_active(self) -> Sequence[Employee]:
        """Every active employee (org-wide) — used by the celebration broadcast."""
        rows = await self._session.execute(
            select(Employee)
            .where(Employee.is_active.is_(True), _STAFF_ONLY)
            .order_by(Employee.full_name)
        )
        return rows.scalars().all()

    async def get_many(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Employee]:
        """Batch lookup keyed by id — avoids per-row `get()` in loops."""
        if not ids:
            return {}
        rows = await self._session.execute(select(Employee).where(Employee.id.in_(ids)))
        return {e.id: e for e in rows.scalars().all()}

    async def upsert_from_hr(
        self,
        *,
        hr_external_id: str,
        work_email: str,
        full_name: str,
        department: str | None,
        manager_id: uuid.UUID | None = None,
        update_manager: bool = True,
        status: EmployeeStatus,
        biometric_id: str | None = None,
        hire_date: date | None = None,
        job_title: str | None = None,
        location: str | None = None,
        employee_number: str | None = None,
    ) -> Employee:
        """Create or update from HR. Never touches `role` (rule 5.5)."""
        employee = await self.get_by_external_id(hr_external_id)
        if employee is None:
            employee = Employee(
                hr_external_id=hr_external_id,
                role=Role.EXECUTIVE,  # default only on create; never from HR
            )
            self._session.add(employee)

        employee.work_email = work_email
        employee.full_name = full_name
        employee.department = department
        if update_manager:
            employee.manager_id = manager_id
        employee.status = status
        employee.is_active = status is EmployeeStatus.ACTIVE
        # Only overwrite the biometric id when HR actually sends one (keep any
        # value an admin set manually otherwise).
        if biometric_id is not None:
            employee.biometric_id = biometric_id
        # Same conservative rule for the joining date: only set it when HR sends
        # one, so a manually-corrected hire date is not wiped by a later sync.
        if hire_date is not None:
            employee.hire_date = hire_date
        if job_title is not None:
            employee.job_title = job_title
        if location is not None:
            employee.location = location
        if employee_number is not None and not employee.employee_number:
            employee.employee_number = employee_number
        await self._session.flush()
        return employee

    async def set_role(self, employee: Employee, role: Role) -> Employee:
        """Admin-only privilege change."""
        employee.role = role
        await self._session.flush()
        return employee

    async def set_payroll_manager(self, employee: Employee, granted: bool) -> Employee:
        """Admin-only capability grant for payroll-cluster management."""
        employee.payroll_manager = granted
        await self._session.flush()
        return employee

    async def set_assigns_org_wide(self, employee: Employee, granted: bool) -> Employee:
        """Admin-only capability grant: assign tasks to anyone in the workspace."""
        employee.assigns_org_wide = granted
        await self._session.flush()
        return employee

    async def set_founders_office(self, employee: Employee, granted: bool) -> Employee:
        """Admin-only capability grant: triage the CEO's meeting queue."""
        employee.founders_office = granted
        await self._session.flush()
        return employee

    async def set_auto_checkout_exempt(self, employee: Employee, exempt: bool) -> Employee:
        """Leave one person out of (or put them back into) auto-checkout."""
        employee.auto_checkout_exempt = exempt
        await self._session.flush()
        return employee

    async def set_location_check_exempt(self, employee: Employee, exempt: bool) -> Employee:
        """Admin-only: exempt an employee from the clock-in office geofence."""
        employee.location_check_exempt = exempt
        await self._session.flush()
        return employee
