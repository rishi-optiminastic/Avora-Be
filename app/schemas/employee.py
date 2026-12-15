"""Employee request/response schemas.

Separate Create / Update / Read shapes. An ORM model is NEVER returned directly
(Golden rule #5). Note the *Read* schema deliberately omits nothing sensitive
here, but privilege-changing fields are absent from HR-sourced inputs.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

from pydantic import BaseModel, EmailStr, Field, field_validator

from app.models.employee import EmployeeStatus, Gender, Role, TrackingMode
from app.schemas.common import ORMModel


class EmployeeRead(ORMModel):
    id: uuid.UUID
    hr_external_id: str
    work_email: str
    full_name: str
    department: str | None
    location: str | None
    job_title: str | None
    timezone: str | None
    manager_id: uuid.UUID | None
    # The onboarding buddy, synced from Circle.
    buddy_id: uuid.UUID | None = None
    role: Role
    payroll_manager: bool = False
    assigns_org_wide: bool = False
    founders_office: bool = False
    location_check_exempt: bool = False
    auto_checkout_exempt: bool = False
    # Holds an account here on behalf of another workspace: full role, but not
    # this workspace's personnel. Defaulted so existing callers are unaffected.
    is_guest: bool = False
    status: EmployeeStatus
    is_active: bool
    tracking_mode: TrackingMode
    biometric_id: str | None
    hire_date: date | None
    probation_months: int | None = None
    # True once the person is in Circle: pay, bank, work location, employee
    # code and personal details are then edited in Circle, not here.
    circle_linked: bool = False
    date_of_birth: date | None
    gender: Gender | None
    has_avatar: bool
    # Whether anyone reports to this person. Populated only on `/employees/me`
    # (it costs a query, and no other read needs it); elsewhere it stays False.
    # The UI gates its team views on this rather than on the role, so a lead who
    # carries the `employee`/`executive` role gets the views their scope already
    # allows - see EmployeeRepository._scope_clause.
    leads_team: bool = False
    created_at: datetime
    updated_at: datetime


class EmployeeRoleUpdate(BaseModel):
    """Admin-only privilege change — the ONLY way a role is ever set."""

    role: Role


class PayrollManagerUpdate(BaseModel):
    """Admin-only capability grant: turn payroll-cluster management on/off for one
    person (e.g. a finance executive doing salary processing)."""

    payroll_manager: bool


class OrgWideAssignUpdate(BaseModel):
    """Admin-only capability grant: let one person assign tasks to anyone in the
    workspace (a Head of Business), without HR or admin access."""

    assigns_org_wide: bool


class FoundersOfficeUpdate(BaseModel):
    """Admin-only capability grant: let one person triage the CEO's meeting
    queue (the Founder's Office), without HR or admin access."""

    founders_office: bool


class AssignmentGrantsUpdate(BaseModel):
    """Admin/HR replacing who an employee may assign work to beyond their own
    reports. The full desired list — anything omitted is revoked."""

    assignee_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100)


class TrackingModeUpdate(BaseModel):
    """An employee toggling their own work/personal capture mode."""

    mode: TrackingMode


class SelfProfileUpdate(BaseModel):
    """Fields a person may edit on their OWN profile — display/preference only.

    Deliberately excludes email, role, department, and manager: email is the
    identity key, role is admin-only (rule 5.5), and department/manager are org
    structure that drive scope, so HR/admin own them — not self-service.

    `date_of_birth` and `gender` are REQUIRED — every employee must record them
    (they gate birthday / maternity / paternity leave), and the dashboard blocks
    on a completion gate until they're set, so the profile save enforces them too.
    """

    full_name: str = Field(min_length=1, max_length=256)
    job_title: str | None = Field(default=None, max_length=128)
    timezone: str | None = Field(default=None, max_length=64)
    date_of_birth: date
    gender: Gender

    @field_validator("date_of_birth")
    @classmethod
    def _dob_in_past(cls, value: date) -> date:
        if value >= datetime.now(UTC).date():
            raise ValueError("Date of birth must be in the past.")
        return value


class AdminProfileUpdate(BaseModel):
    """Admin/HR editing another employee's profile incl. org + HR-operational fields.

    Email + role + hr_external_id are still excluded: email and hr_external_id are
    identity / HR-sync keys, and role is the admin-only privilege path (rule 5.5).
    NOTE: department/manager/hire_date may be overwritten by the next HR sync, which
    is the system of record for org structure. `hire_date` moves the leave-year
    anniversary; `biometric_id` is the office-device punch-matching key.
    """

    full_name: str = Field(min_length=1, max_length=256)
    department: str | None = Field(default=None, max_length=128)
    location: str | None = Field(default=None, max_length=128)
    job_title: str | None = Field(default=None, max_length=128)
    manager_id: uuid.UUID | None = None
    timezone: str | None = Field(default=None, max_length=64)
    hire_date: date | None = None
    date_of_birth: date | None = None
    gender: Gender | None = None
    biometric_id: str | None = Field(default=None, max_length=64)
    # Probation length negotiated for this person. None clears the override and
    # falls back to the org-wide leave policy. Capped at 2 years — longer is a
    # data-entry slip that would pin someone to the lowest leave band.
    probation_months: int | None = Field(default=None, ge=0, le=24)


class WorkEmailUpdate(BaseModel):
    """Moving an employee to a new work address.

    Its own endpoint rather than a field on `AdminProfileUpdate`, because this
    is not a profile edit: the work email is the identity key, so changing it
    moves the account - and whatever role it holds - to whoever owns the new
    address. That deserves a deliberate action, its own authorisation, and an
    audit row recording both addresses, which a PATCH of mixed profile fields
    cannot give. `hr_service._guard_email_change` already defers a privileged
    account's email change to "an admin inside Avora"; this is that path.
    """

    work_email: EmailStr


class EmployeeCreate(AdminProfileUpdate):
    """Admin/HR adding a person straight to the roster — no invite, no email, no
    account. Used for people we only need a *record* of (contractors, staff who
    never sign in), and for backfilling the existing team.

    Inherits every profile field from `AdminProfileUpdate`
    so a directly-added person is describable exactly like anyone else, and adds
    the three things an invite would otherwise have supplied: their email (the
    identity key), their name (no Google profile to derive it from), and their
    role. Role is set here for the same reason it is on invite accept — this is an
    admin-authorised in-PMS path, not the HR webhook (rule 5.5).

    The resulting row is a completely ordinary employee: it appears in the
    directory, attendance, leave and payroll like any other, and if the person
    ever does sign in with this email the invite-only gate lets them through.
    """

    work_email: EmailStr
    role: Role = Role.EXECUTIVE


class EmployeeStatusUpdate(BaseModel):
    """Admin/HR activating or deactivating (soft-delete / offboard) an employee."""

    is_active: bool


class HREmployeeUpsert(BaseModel):
    """Payload the HR webhook may send.

    Crucially, there is NO `role`, `admin`, or privilege field here — the schema
    makes it structurally impossible for HR to escalate privilege (rule 5.5).
    """

    hr_external_id: str = Field(min_length=1, max_length=128)
    work_email: EmailStr
    full_name: str = Field(min_length=1, max_length=256)
    department: str | None = Field(default=None, max_length=128)
    # Omitted = leave the current manager alone; explicit null = clear it. An HR
    # system that can't resolve managers must omit it, or every sync would wipe
    # the reporting edges that drive approval scope.
    manager_external_id: str | None = Field(default=None, max_length=128)
    status: EmployeeStatus
    start_date: datetime | None = None
    # Optional biometric-device enrollment id, so HR can map a person to their
    # attendance-device id in the same sync. Never a privilege field (rule 5.5).
    biometric_id: str | None = Field(default=None, max_length=64)
    # Designation. Only overwritten when HR sends one, so a title an admin set
    # by hand survives a sync from a system that doesn't track it.
    job_title: str | None = Field(default=None, max_length=128)
    # Work location; overwritten only when sent.
    location: str | None = Field(default=None, max_length=128)
    # HR's employee code (payslips, payroll exports). Only fills an EMPTY
    # employee number, never replaces one payroll has already set.
    employee_number: str | None = Field(default=None, max_length=32)
