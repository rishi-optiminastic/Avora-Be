"""Employee business rules.

Services contain authorization and business logic but NO FastAPI objects
(Layering §4). Every read is scoped to the caller; every privilege change is
admin-only and audited.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from botocore.exceptions import BotoCoreError, ClientError

from app.core import storage
from app.core.config import Settings
from app.core.exceptions import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    StorageError,
    ValidationError,
)
from app.core.logging import get_logger
from app.models.employee import UNPRIVILEGED_ROLES, Employee, Role, TrackingMode
from app.models.ping import PingKind
from app.repositories.assignment_grant import AssignmentGrantRepository
from app.repositories.audit import AuditRepository
from app.repositories.auth_identity import AuthIdentityRepository
from app.repositories.employee import EmployeeRepository
from app.repositories.ping import PingRepository
from app.schemas.auth import CurrentUser
from app.schemas.employee import (
    AdminProfileUpdate,
    EmployeeCreate,
    SelfProfileUpdate,
    WorkEmailUpdate,
)
from app.services.circle_ownership import refuse_circle_owned_changes

logger = get_logger("app.employee")

_MODE_COMMAND = {
    TrackingMode.WORK: PingKind.MODE_WORK,
    TrackingMode.PERSONAL: PingKind.MODE_PERSONAL,
}

ALLOWED_AVATAR_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
MAX_AVATAR_BYTES = 2 * 1024 * 1024  # 2 MB — matches the UI hint.


def _clean_profile_fields(fields: dict[str, object]) -> None:
    """Normalise profile text in place: trim names, and collapse blank strings to
    NULL so an emptied input clears the column instead of storing ''."""
    if "full_name" in fields:
        fields["full_name"] = str(fields["full_name"]).strip()
    for key in ("department", "location", "job_title", "timezone", "biometric_id"):
        value = fields.get(key)
        if isinstance(value, str):
            fields[key] = value.strip() or None


class EmployeeService:
    def __init__(
        self,
        employees: EmployeeRepository,
        grants: AssignmentGrantRepository,
        pings: PingRepository,
        audit: AuditRepository,
        settings: Settings,
        auth_identities: AuthIdentityRepository,
    ) -> None:
        self._employees = employees
        self._grants = grants
        self._pings = pings
        self._audit = audit
        self._settings = settings
        self._auth_identities = auth_identities

    async def get_for_caller(self, caller: CurrentUser, target_id: uuid.UUID) -> Employee:
        # Prefer 404 over 403 so we don't reveal existence to an out-of-scope
        # caller (API conventions §7).
        if not await self._employees.can_read(caller, target_id):
            raise NotFoundError()
        employee = await self._employees.get(target_id)
        if employee is None:
            raise NotFoundError()
        await self._audit.append(
            actor=str(caller.employee_id),
            action="employee.read",
            target=f"employee:{target_id}",
        )
        return employee

    async def get_self(self, caller: CurrentUser) -> Employee:
        """The caller's own record — always in scope, no audit needed."""
        employee = await self._employees.get(caller.employee_id)
        if employee is None:
            raise NotFoundError()
        return employee

    async def leads_team(self, caller: CurrentUser) -> bool:
        """Whether anyone reports to the caller - what the UI gates team views on.

        Deliberately not the role: a person can run a team while carrying the
        `employee` or `executive` role, and their scope already includes their
        reports (see `EmployeeRepository._scope_clause`). Gating the UI on the
        role instead left those leads looking at a personal view of data that
        was already theirs to manage.
        """
        return await self._employees.has_reports(caller.employee_id)

    async def list_for_caller(
        self, caller: CurrentUser, *, offset: int, limit: int
    ) -> tuple[Sequence[Employee], int]:
        return await self._employees.list_for_scope(caller, offset=offset, limit=limit)

    async def list_guests(self, caller: CurrentUser) -> Sequence[Employee]:
        """Who from outside this workspace holds an account in it.

        HR/Admin only. Every other roster hides guests, so this is the only way
        anyone here can find out who outside the company can read their payroll
        and attendance - and the people responsible for that data are exactly
        who should be able to ask.
        """
        if not (caller.is_admin or caller.role is Role.HR):
            raise AuthorizationError()
        return await self._employees.list_guests()

    async def list_assignable(self, caller: CurrentUser) -> Sequence[Employee]:
        """Everyone this caller may put a task on — their reporting scope plus any
        explicitly granted people (see `AssignmentGrant`). Mirrors exactly what
        `TaskService._can_assign_to` allows, so the assignee picker never offers a
        person the API would then reject. Individual contributors get just
        themselves, which is what the picker treats as "no one to assign to".

        Scope is read unconditionally: `all_in_scope` already returns only the
        caller for someone with no reports, so the `is_manager` guard it used to
        carry bought nothing and cost a lead carrying the `employee`/`executive`
        role their entire team - an empty picker, and an empty team view.
        """
        # A Head of Business assigns across every department: the whole staff list.
        if caller.assigns_org_wide:
            in_scope = await self._employees.list_all_active()
        else:
            in_scope = await self._employees.all_in_scope(caller)
        granted = await self._grants.assignees_for(caller.employee_id)
        by_id = {e.id: e for e in (*in_scope, *granted)}
        if caller.employee_id not in by_id:
            me = await self._employees.get(caller.employee_id)
            if me is not None:
                by_id[me.id] = me
        return sorted(by_id.values(), key=lambda e: e.full_name)

    async def list_grants(self, caller: CurrentUser, employee_id: uuid.UUID) -> Sequence[Employee]:
        """The extra people `employee_id` may assign work to. Admin/HR only — it
        is a privilege listing, not directory data."""
        if caller.role not in (Role.ADMIN, Role.HR):
            raise AuthorizationError()
        if await self._employees.get(employee_id) is None:
            raise NotFoundError()
        return await self._grants.assignees_for(employee_id)

    async def set_grants(
        self, caller: CurrentUser, employee_id: uuid.UUID, assignee_ids: Sequence[uuid.UUID]
    ) -> Sequence[Employee]:
        """Replace `employee_id`'s grants with exactly `assignee_ids` (admin/HR).

        Idempotent: we diff against what's stored and only touch the difference,
        so re-saving an unchanged list writes nothing.
        """
        if caller.role not in (Role.ADMIN, Role.HR):
            raise AuthorizationError()
        if await self._employees.get(employee_id) is None:
            raise NotFoundError()

        wanted = set(assignee_ids)
        if employee_id in wanted:
            raise ValidationError(
                "An employee always has their own work — remove them from the list."
            )
        for target_id in wanted:
            if await self._employees.get(target_id) is None:
                raise ValidationError("One of the selected people no longer exists.")

        current = await self._grants.assignee_ids_for(employee_id)
        for assignee_id in wanted - current:
            await self._grants.add(
                assigner_id=employee_id,
                assignee_id=assignee_id,
                granted_by_id=caller.employee_id,
            )
        for assignee_id in current - wanted:
            await self._grants.remove(employee_id, assignee_id)

        if wanted != current:
            await self._audit.append(
                actor=str(caller.employee_id),
                action="employee.assignment_grants",
                target=f"employee:{employee_id}:count:{len(wanted)}",
            )
        return await self._grants.assignees_for(employee_id)

    async def set_my_avatar(self, caller: CurrentUser, data: bytes, content_type: str) -> Employee:
        """The employee uploads their own profile photo (image, ≤2 MB)."""
        media = (content_type or "").split(";")[0].strip().lower()
        if media not in ALLOWED_AVATAR_TYPES:
            raise ValidationError("Photo must be a PNG, JPG, or WebP image.")
        if not data:
            raise ValidationError("Photo is empty.")
        if len(data) > MAX_AVATAR_BYTES:
            raise ValidationError("Photo is too large (max 2 MB).")

        employee = await self._employees.get(caller.employee_id)
        if employee is None:
            raise NotFoundError()

        object_key: str | None = None
        stored: bytes | None = data
        if self._settings.s3_enabled:
            object_key = storage.avatar_object_key(str(caller.employee_id), media)
            try:
                await storage.put_object(object_key, data, media)
            except (ClientError, BotoCoreError) as exc:
                logger.warning("avatar_s3_put_failed", extra={"key": object_key})
                raise StorageError() from exc
            stored = None

        await self._employees.set_avatar(
            employee, object_key=object_key, content=stored, content_type=media
        )
        await self._audit.append(
            actor=str(caller.employee_id),
            action="employee.avatar",
            target=f"employee:{caller.employee_id}",
        )
        return employee

    async def update_self_profile(
        self, caller: CurrentUser, payload: SelfProfileUpdate
    ) -> Employee:
        """The employee edits their own display fields (name/title/timezone) plus
        the required date_of_birth / gender (see SelfProfileUpdate)."""
        employee = await self._employees.get(caller.employee_id)
        if employee is None:
            raise NotFoundError()
        await self._employees.update_profile(
            employee,
            full_name=payload.full_name.strip(),
            job_title=(payload.job_title or None),
            timezone=(payload.timezone or None),
            date_of_birth=payload.date_of_birth,
            gender=payload.gender,
        )
        await self._audit.append(
            actor=str(caller.employee_id),
            action="employee.profile_update",
            target=f"employee:{caller.employee_id}",
        )
        return employee

    async def get_avatar(self, caller: CurrentUser, employee_id: uuid.UUID) -> Employee:
        """An employee's profile photo — visible to any signed-in colleague (a
        directory photo, not sensitive). 404 when there's no photo."""
        employee = await self._employees.get(employee_id)
        if employee is None or not employee.has_avatar:
            raise NotFoundError()
        return employee

    async def set_tracking_mode(self, caller: CurrentUser, mode: TrackingMode) -> Employee:
        """The employee toggles their own work/personal mode. We persist it (the
        ingest gate's source of truth) and queue a command so their agent reacts
        promptly. Even if the agent never gets the command, the server gate still
        drops anything captured while PERSONAL — that's the real guarantee."""
        employee = await self._employees.get(caller.employee_id)
        if employee is None:
            raise NotFoundError()
        await self._employees.set_tracking_mode(employee, mode)
        await self._pings.create(
            target_employee_id=caller.employee_id,
            issued_by_id=caller.employee_id,
            message=None,
            kind=_MODE_COMMAND[mode],
        )
        await self._audit.append(
            actor=str(caller.employee_id),
            action="tracking.mode_change",
            target=f"employee:{caller.employee_id}:{mode.value}",
        )
        return employee

    # ---- admin / HR user management --------------------------------------- #
    # Profile, status, and tracking changes for OTHER employees are admin OR HR.
    # Role changes are NOT here — they stay admin-only in `set_role` (rule 5.5).
    @staticmethod
    def _require_user_manager(caller: CurrentUser) -> None:
        if caller.role not in (Role.ADMIN, Role.HR):
            raise AuthorizationError()

    async def create_direct(self, caller: CurrentUser, payload: EmployeeCreate) -> Employee:
        """Admin/HR adds a person to the roster directly — no invite, no email.

        For people we only need a record of. The row is an ordinary employee in
        every respect; the only difference from the invite path is that nobody was
        asked to accept anything. Setting the role here is admin-authorised and
        in-PMS, which is what rule 5.5 permits (the HR webhook still may not).
        """
        self._require_user_manager(caller)
        work_email = payload.work_email.strip().lower()
        if await self._employees.get_by_work_email(work_email) is not None:
            # Covers offboarded rows too: reactivating an existing person is a
            # different, deliberate action (status endpoint), not a silent create.
            raise ConflictError("Someone with that work email is already on the roster.")

        fields = payload.model_dump(exclude_unset=True, exclude={"work_email", "role"})
        full_name = str(fields.pop("full_name", "")).strip()
        if not full_name:
            raise ValidationError("Name is required.")
        manager_id = fields.get("manager_id")
        if manager_id is not None and await self._employees.get(manager_id) is None:
            raise ValidationError("Manager not found.")
        _clean_profile_fields(fields)
        await self._assert_biometric_id_free(fields, None)

        employee = await self._employees.create_direct(
            work_email=work_email, full_name=full_name, role=payload.role, profile=fields
        )
        await self._audit.append(
            actor=str(caller.employee_id),
            action="employee.create_direct",
            target=f"employee:{employee.id}",
        )
        return employee

    async def admin_update_profile(
        self, caller: CurrentUser, target_id: uuid.UUID, payload: AdminProfileUpdate
    ) -> Employee:
        self._require_user_manager(caller)
        employee = await self._employees.get(target_id)
        if employee is None:
            raise NotFoundError()
        # PATCH: write only the fields the client actually sent (a name-only edit
        # must not blank department/manager/hire_date). An explicit null DOES clear
        # a field — that's how the editor removes a manager or timezone.
        fields = payload.model_dump(exclude_unset=True)
        manager_id = fields.get("manager_id")
        if manager_id is not None:
            if manager_id == target_id:
                raise ValidationError("An employee cannot report to themselves.")
            if await self._employees.get(manager_id) is None:
                raise ValidationError("Manager not found.")
        _clean_profile_fields(fields)
        await self._assert_biometric_id_free(fields, target_id)
        if "location" in fields:
            refuse_circle_owned_changes(
                employee,
                {"location": employee.location},
                {"location": fields["location"]},
                label="Work location",
            )
        await self._employees.admin_update_profile(employee, fields)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="employee.admin_profile_update",
            target=f"employee:{target_id}",
        )
        return employee

    async def admin_change_work_email(
        self, caller: CurrentUser, target_id: uuid.UUID, payload: WorkEmailUpdate
    ) -> Employee:
        """Move an employee to a new work address, roster and sign-in together.

        Two rows have to change or the person is locked out: `work_email` is
        what Avora authorises on, `auth_user.email` is what they type to sign
        in. Both happen in the request's one transaction, so a failure on
        either leaves the old address intact rather than half-moved.

        Their password is untouched. `auth_account` keys the credential on the
        Better Auth user id, not the address, so nobody needs a reset.

        The accepted `invitations` row is deliberately left alone: it records
        the invite that was actually sent, and the sign-in gate only consults
        that table while an invite is still PENDING.
        """
        self._require_user_manager(caller)
        employee = await self._employees.get(target_id)
        if employee is None:
            raise NotFoundError()

        new_email = payload.work_email.strip().lower()
        old_email = employee.work_email
        if old_email.lower() == new_email:
            # Idempotent: re-sending the address someone already has is not an
            # error, and must not write a misleading "changed" audit row.
            return employee

        holder = await self._employees.find_by_work_email_insensitive(new_email)
        if holder is not None and holder.id != target_id:
            # Named, not generic: an operator swapping two people's addresses
            # has to move them one at a time, and needs to know who is in the way.
            raise ConflictError(f"{holder.full_name} already uses that work email.")

        self._guard_privileged_email_change(caller, employee)

        await self._employees.set_work_email(employee, new_email)

        auth_id = await self._auth_identities.find_id_by_email(old_email)
        if auth_id is not None:
            await self._auth_identities.set_email(user_id=auth_id, new_email=new_email)
        # No identity row means they were invited and never signed up. The
        # roster moves anyway; their first sign-in creates the account under
        # the new address, which the invite-only gate admits on this row.

        await self._audit.append(
            actor=str(caller.employee_id),
            action="employee.work_email_change",
            # Both addresses in the target, because AuditLog records only
            # actor/action/target - without them the row says somebody changed
            # an email and not what it was, which answers no question later.
            target=f"employee:{target_id}:{old_email}->{new_email}",
        )
        logger.info(
            "work_email_changed",
            extra={"employee_id": str(target_id), "actor": str(caller.employee_id)},
        )
        return employee

    @staticmethod
    def _guard_privileged_email_change(caller: CurrentUser, employee: Employee) -> None:
        """Only a full admin may move a privileged account's address.

        An email change hands the account, and the role it carries, to whoever
        controls the new address. For an intern or executive that is ordinary HR
        work. On an admin, HR, manager or payroll-manager account it is a
        privilege transfer, which rule 5.3 keeps with admins - the same line
        `hr_service._guard_email_change` draws when it refuses the HR webhook
        and says the change "must be made in Avora by an admin".
        """
        if caller.role is Role.ADMIN:
            return
        if employee.role not in UNPRIVILEGED_ROLES or employee.payroll_manager:
            raise AuthorizationError(
                "Changing the work email on a privileged account is admin-only."
            )

    async def _assert_biometric_id_free(
        self, fields: dict[str, object], target_id: uuid.UUID | None
    ) -> None:
        """Refuse a device id another active employee already holds.

        `uq_employees_active_biometric_id` enforces this in Postgres, but an
        IntegrityError surfaces as a dead 500/503 with nothing on screen - the
        editor just appears to do nothing, which is indistinguishable from "HR is
        not allowed to change this". Checking first turns it into a 409 that names
        the person holding the id, which is also the clue the operator needs: two
        people with swapped ids have to be moved one at a time.
        """
        value = fields.get("biometric_id")
        if not isinstance(value, str) or not value:
            return
        holder = await self._employees.get_by_biometric_id(value)
        if holder is None or holder.id == target_id or not holder.is_active:
            return
        raise ConflictError(
            f"Biometric ID {value} is already assigned to {holder.full_name}. "
            "Clear it there first, then set it here."
        )

    async def set_avatar_for(
        self, caller: CurrentUser, target_id: uuid.UUID, data: bytes, content_type: str
    ) -> Employee:
        """Admin/HR uploads another employee's profile photo (image, ≤2 MB). Mirrors
        `set_my_avatar` but scoped to a target id; the storage key stays server-assigned."""
        self._require_user_manager(caller)
        media = (content_type or "").split(";")[0].strip().lower()
        if media not in ALLOWED_AVATAR_TYPES:
            raise ValidationError("Photo must be a PNG, JPG, or WebP image.")
        if not data:
            raise ValidationError("Photo is empty.")
        if len(data) > MAX_AVATAR_BYTES:
            raise ValidationError("Photo is too large (max 2 MB).")

        employee = await self._employees.get(target_id)
        if employee is None:
            raise NotFoundError()

        object_key: str | None = None
        stored: bytes | None = data
        if self._settings.s3_enabled:
            object_key = storage.avatar_object_key(str(target_id), media)
            try:
                await storage.put_object(object_key, data, media)
            except (ClientError, BotoCoreError) as exc:
                logger.warning("avatar_s3_put_failed", extra={"key": object_key})
                raise StorageError() from exc
            stored = None

        await self._employees.set_avatar(
            employee, object_key=object_key, content=stored, content_type=media
        )
        await self._audit.append(
            actor=str(caller.employee_id),
            action="employee.admin_avatar",
            target=f"employee:{target_id}",
        )
        return employee

    async def set_active(
        self, caller: CurrentUser, target_id: uuid.UUID, is_active: bool
    ) -> Employee:
        self._require_user_manager(caller)
        if target_id == caller.employee_id and not is_active:
            # Don't let an admin/HR lock themselves out.
            raise ValidationError("You can't deactivate your own account.")
        employee = await self._employees.get(target_id)
        if employee is None:
            raise NotFoundError()
        await self._employees.set_active(employee, is_active)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="employee.activate" if is_active else "employee.deactivate",
            target=f"employee:{target_id}",
        )
        return employee

    async def set_tracking_mode_for(
        self, caller: CurrentUser, target_id: uuid.UUID, mode: TrackingMode
    ) -> Employee:
        """Admin/HR sets another employee's capture mode (the self path is
        `set_tracking_mode`). Persists the gate's source of truth + commands the agent."""
        self._require_user_manager(caller)
        employee = await self._employees.get(target_id)
        if employee is None:
            raise NotFoundError()
        await self._employees.set_tracking_mode(employee, mode)
        await self._pings.create(
            target_employee_id=target_id,
            issued_by_id=caller.employee_id,
            message=None,
            kind=_MODE_COMMAND[mode],
        )
        await self._audit.append(
            actor=str(caller.employee_id),
            action="tracking.mode_change",
            target=f"employee:{target_id}:{mode.value}",
        )
        return employee

    async def set_role(self, caller: CurrentUser, target_id: uuid.UUID, role: Role) -> Employee:
        # Privilege changes happen only inside PMS, by an admin (rule 5.5).
        if not caller.is_admin:
            raise AuthorizationError()
        employee = await self._employees.get(target_id)
        if employee is None:
            raise NotFoundError()
        # Don't let an admin demote themselves out of admin — mirrors the
        # self-deactivation guard. Since only an admin can reach this path, blocking
        # self-demotion guarantees at least one admin always remains (no lockout).
        if (
            target_id == caller.employee_id
            and employee.role is Role.ADMIN
            and role is not Role.ADMIN
        ):
            raise ValidationError("You can't remove your own admin role — ask another admin.")
        updated = await self._employees.set_role(employee, role)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="employee.role_change",
            target=f"employee:{target_id}:{role.value}",
        )
        return updated

    async def set_payroll_manager(
        self, caller: CurrentUser, target_id: uuid.UUID, granted: bool
    ) -> Employee:
        # A capability grant is a privilege change — admin-only (rule 5.5).
        if not caller.is_admin:
            raise AuthorizationError()
        employee = await self._employees.get(target_id)
        if employee is None:
            raise NotFoundError()
        updated = await self._employees.set_payroll_manager(employee, granted)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="employee.payroll_manager_change",
            target=f"employee:{target_id}:{granted}",
        )
        return updated

    async def set_assigns_org_wide(
        self, caller: CurrentUser, target_id: uuid.UUID, granted: bool
    ) -> Employee:
        # A capability grant is a privilege change - admin-only (rule 5.5).
        if not caller.is_admin:
            raise AuthorizationError()
        employee = await self._employees.get(target_id)
        if employee is None:
            raise NotFoundError()
        updated = await self._employees.set_assigns_org_wide(employee, granted)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="employee.assigns_org_wide_change",
            target=f"employee:{target_id}:{granted}",
        )
        return updated

    async def set_founders_office(
        self, caller: CurrentUser, target_id: uuid.UUID, granted: bool
    ) -> Employee:
        # A capability grant is a privilege change - admin-only (rule 5.5).
        if not caller.is_admin:
            raise AuthorizationError()
        employee = await self._employees.get(target_id)
        if employee is None:
            raise NotFoundError()
        updated = await self._employees.set_founders_office(employee, granted)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="employee.founders_office_change",
            target=f"employee:{target_id}:{granted}",
        )
        return updated

    async def set_auto_checkout_exempt(
        self, caller: CurrentUser, target_id: uuid.UUID, exempt: bool
    ) -> Employee:
        # Attendance policy for one person, like the geofence exemption: HR owns
        # attendance across the org, so HR may set it as well as admins. Audited.
        if caller.role not in (Role.ADMIN, Role.HR):
            raise AuthorizationError()
        employee = await self._employees.get(target_id)
        if employee is None:
            raise NotFoundError()
        updated = await self._employees.set_auto_checkout_exempt(employee, exempt)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="employee.auto_checkout_exempt_change",
            target=f"employee:{target_id}:{exempt}",
        )
        return updated

    async def set_location_check_exempt(
        self, caller: CurrentUser, target_id: uuid.UUID, exempt: bool
    ) -> Employee:
        # A geofence exemption is attendance policy for one person, so HR - who
        # own attendance across the org - may set it as well as admins. Audited.
        if caller.role not in (Role.ADMIN, Role.HR):
            raise AuthorizationError()
        employee = await self._employees.get(target_id)
        if employee is None:
            raise NotFoundError()
        updated = await self._employees.set_location_check_exempt(employee, exempt)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="employee.location_exempt_change",
            target=f"employee:{target_id}:{exempt}",
        )
        return updated
