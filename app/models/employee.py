"""Employee — identity and the org tree.

HR is the source of truth for identity and reporting lines (who reports to whom)
but NEVER for privilege. `role` is set only inside PMS by an admin; the HR
webhook is forbidden from touching it (Security rule 5.5).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, LargeBinary, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class Role(StrEnum):
    """Privilege level. The DB stores the MEMBER NAME (uppercase), so changing a
    member here is a schema change - see migration `b4d6f8a0c2e4`.

    `INTERN` replaced the old `EMPLOYEE` member: everyone who held it became
    `EXECUTIVE`, which is now the ordinary default, and `INTERN` is reserved for
    people actually on an internship. Both carry the same "self only" scope, so
    the swap moved nobody's data visibility - `_scope_clause` never branched on
    `EMPLOYEE`. The `EMPLOYEE` label still exists in the Postgres enum type
    (Postgres cannot drop one) but no row uses it.
    """

    INTERN = "intern"
    EXECUTIVE = "executive"
    MANAGER = "manager"
    SENIOR_MANAGER = "senior_manager"
    HR = "hr"
    ADMIN = "admin"
    IT_ADMIN = "it_admin"
    VIEWER = "viewer"


# Roles that carry no privilege beyond the person's own record. HR may move these
# accounts around (email change, deactivation); anything above them is changed
# inside Avora by an admin (rule 5.3). This used to be a single `is not
# Role.EMPLOYEE` check - when EMPLOYEE became INTERN and everyone who held it
# became EXECUTIVE, that check would have reclassified the entire company as
# privileged and started rejecting ordinary HR offboards.
#
# Lives here, beside `Role`, because both `HRService` (refusing the webhook) and
# `EmployeeService` (allowing an admin) draw the same line, and a constant owned
# by one service and imported by the other is a layering accident waiting to drift.
UNPRIVILEGED_ROLES = (Role.INTERN, Role.EXECUTIVE)


class EmployeeStatus(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"  # soft-deleted on offboard; never hard-deleted


class Gender(StrEnum):
    """Self-reported gender. Gates gender-specific leave (maternity / paternity)
    and, with `date_of_birth`, birthday leave."""

    MALE = "male"
    FEMALE = "female"
    OTHER = "other"


class TrackingMode(StrEnum):
    """Whether the laptop agent should be capturing this person right now.

    WORK → activity + screenshots are collected. PERSONAL → nothing is collected
    or stored (the employee is on a break / off the clock). This is the server's
    source of truth and the ingest gate, independent of clock-in/out.
    """

    WORK = "work"
    PERSONAL = "personal"


class Employee(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "employees"
    __table_args__ = (UniqueConstraint("work_email", name="uq_employees_work_email"),)

    # External id from the HR system (stable join key for webhook upserts).
    hr_external_id: Mapped[str] = mapped_column(String(128), index=True, unique=True)

    work_email: Mapped[str] = mapped_column(String(320), index=True)
    full_name: Mapped[str] = mapped_column(String(256))
    department: Mapped[str | None] = mapped_column(String(128), default=None)
    # Office/work location (e.g. "Mumbai"), HR/admin-owned; shown on the payslip.
    location: Mapped[str | None] = mapped_column(String(128), default=None)

    # Self-service profile fields (display/preference only — never privilege).
    job_title: Mapped[str | None] = mapped_column(String(128), default=None)
    timezone: Mapped[str | None] = mapped_column(String(64), default=None)
    # Self-reported, required of every employee (enforced in the app, not the DB,
    # so existing rows stay valid). DOB drives birthday leave; gender gates
    # maternity/paternity leave.
    date_of_birth: Mapped[date | None] = mapped_column(Date, default=None)
    gender: Mapped[Gender | None] = mapped_column(default=None)

    # Enrollment id on the office biometric device. The on-prem connector tags
    # each punch with this so we can match it to an employee; set by HR sync or an
    # admin. Nullable (not everyone is enrolled); indexed for the lookup.
    biometric_id: Mapped[str | None] = mapped_column(String(64), default=None, index=True)

    # Joining date, sourced from HR (`start_date` on the sync payload). Drives the
    # per-employee leave year (quotas reset on the joining anniversary). Nullable
    # for older records / invite-provisioned people; the leave-balance logic falls
    # back to `created_at` when this is unset.
    hire_date: Mapped[date | None] = mapped_column(Date, default=None)
    # Probation length for THIS person, in months. NULL = use the org-wide
    # `LeavePolicy.probation_months`. A per-person override exists because
    # probation is negotiated at offer stage — a senior hire may get three months
    # where the default is six — and the leave band derives from it.
    probation_months: Mapped[int | None] = mapped_column(default=None)

    # Payroll-register employee code. Circle's employee code once the person is
    # in Circle (the Circle sync keeps it in step); otherwise HR-set, free-form
    # so it can carry leading zeros / letters; nullable until assigned.
    employee_number: Mapped[str | None] = mapped_column(String(32), default=None)

    # When the Circle sync first found this person in Circle. From then on the
    # fields Circle owns - pay, bank, work location, employee code, personal
    # details - are edited only in Circle and are read-only in Avora. NULL =
    # not in Circle (or the link is off), so HR edits them here as before.
    # (The EPF UAN that used to live here is now kept masked only, with the
    # other ID numbers, in `employee_circle_profiles`.)
    circle_linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    # Org tree: self-referential reporting line, set from HR.
    manager_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"),
        default=None,
        index=True,
    )

    # Onboarding buddy, copied from the buddy HR assigns in Circle. Like the
    # reporting line, it is an edge between two people; unlike it, it grants no
    # access to anything. It decides who gets the buddy feedback form.
    buddy_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"),
        default=None,
        index=True,
    )

    # Privilege — PMS-owned, NEVER set by HR.
    role: Mapped[Role] = mapped_column(default=Role.EXECUTIVE)
    # Capability grant (orthogonal to `role`): lets a non-HR person (e.g. a finance
    # executive) manage payroll, payroll/attendance adjustments, and compensation
    # for salary processing, without granting org-wide HR access. Admin-set only.
    payroll_manager: Mapped[bool] = mapped_column(Boolean, default=False)
    # Capability grant ("task lead"): sees every task in this workspace and may
    # assign to anyone, across every department, without HR or admin access to
    # anything else. For a Head of Business or the Founder's Office, who lead the
    # work but have no business reading salaries. Admin-set only.
    assigns_org_wide: Mapped[bool] = mapped_column(Boolean, default=False)
    # Capability grant ("Founder's Office"): triages every request to meet the
    # CEO - approves, rejects, asks for more, proposes another time, and books
    # the meeting. Deliberately NOT folded into `assigns_org_wide`: leading the
    # work and gatekeeping the founder's day are different jobs, and the people
    # who do one are often not the people who do the other. Admin-set only.
    founders_office: Mapped[bool] = mapped_column(Boolean, default=False)
    # Exempt from the office geofence on clock-in (genuine remote / field staff).
    # Admin-set; only meaningful when the org requires location for clock-in.
    location_check_exempt: Mapped[bool] = mapped_column(Boolean, default=False)
    # Left out of the auto-checkout sweep (night shifts, people who work late
    # on purpose): their open session is never closed for them. HR/Admin-set.
    auto_checkout_exempt: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    # Outside access for a FORMER employee here: someone who left (usually by a
    # transfer to a sister workspace) and now administers or leads work here on
    # behalf of it. The row stays inactive and never becomes a guest, so the
    # payslips, attendance and leave it carries from when it WAS employed stay
    # in this workspace's figures; this flag only lets the person sign in with
    # the role an admin chose. Cleared whenever the row is reactivated.
    outside_access: Mapped[bool] = mapped_column(Boolean, default=False)

    # Access without employment (orthogonal to both `role` and `is_active`).
    #
    # A guest is someone from ANOTHER workspace who holds an account here in
    # order to administer or observe this one - an HQ admin, or HR running pay
    # for a sister company. They sign in normally, their `role` applies in full,
    # and their actions are audited like anyone's.
    #
    # What they are NOT is this workspace's personnel. Before this flag existed
    # there was one axis, so granting an HQ admin access to a second workspace
    # also enrolled them in its headcount, its payroll run, its attendance
    # report (absent every day, having never clocked in) and its org chart.
    #
    # Anything answering "who works here" must therefore exclude guests - see
    # `_STAFF_ONLY` in `EmployeeRepository`, which is the one place that says so.
    # Anything answering "who can act here" (role lookups for notifications,
    # the payroll-manager grant) deliberately includes them.
    is_guest: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    status: Mapped[EmployeeStatus] = mapped_column(default=EmployeeStatus.ACTIVE, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    # Employee-controlled: pauses all capture when set to PERSONAL (rule: track
    # only in work mode). The ingest path drops samples/screenshots when PERSONAL.
    tracking_mode: Mapped[TrackingMode] = mapped_column(default=TrackingMode.WORK)

    # Profile photo — the employee sets their own. Bytes live in S3 under
    # `avatar_object_key`; `avatar_content` is the in-DB fallback (used only when
    # S3 is unconfigured), mirroring Screenshot/WorkspaceFile.
    avatar_object_key: Mapped[str | None] = mapped_column(String(512), default=None)
    avatar_content: Mapped[bytes | None] = mapped_column(LargeBinary, default=None)
    avatar_content_type: Mapped[str | None] = mapped_column(String(64), default=None)

    manager: Mapped[Employee | None] = relationship(
        remote_side="Employee.id",
        # Named: `buddy_id` is a second link to `employees.id`.
        foreign_keys="Employee.manager_id",
        backref="reports",
    )

    @property
    def has_avatar(self) -> bool:
        return bool(self.avatar_object_key or self.avatar_content)

    @property
    def circle_linked(self) -> bool:
        return self.circle_linked_at is not None

    @validates("is_active")
    def _rehire_ends_outside_access(self, _key: str, active: bool) -> bool:
        """Back on the payroll means back to normal employment: outside access
        must not outlive a rehire, or a LATER offboard would leave a former
        employee still able to sign in."""
        if active:
            self.outside_access = False
        return active

    @property
    def can_sign_in(self) -> bool:
        """Employed here, or a former employee holding outside access."""
        return self.is_active or self.outside_access
