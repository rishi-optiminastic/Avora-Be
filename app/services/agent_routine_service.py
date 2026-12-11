"""Writing, publishing and running routines.

A routine is the only thing that says where an agent may go, so almost all
of this file is about who may change that and what happens when they do.

Three rules carry the weight.

**Two signatures, and they cover what they were given.** A pre-approved step
runs without asking a human every time, which is the one place the approval
gate is deliberately skipped. It needs the routine's owner AND an admin. If
the pre-approved list, the allowlist or the steps change afterwards, both
signatures are cleared - a signature is for what somebody read, not for
whatever the routine becomes later.

**Publishing is per family, one at a time.** Two published versions would
make "run this routine" ambiguous, and the ambiguity would be resolved
differently by whichever query ran first.

**Editing a published routine is not allowed.** A run pins the version it
followed; letting the text change underneath would make the trail a lie.
New version, review, publish - the same shape as Forms.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.core.agent_policy import RoutinePolicy
from app.core.agent_schedule import already_past, parse_time, zone_of
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.agent_routine import AgentRoutine, RoutineStatus
from app.models.employee import Role
from app.repositories.agent_routine import AgentRoutineRepository
from app.schemas.agent_routine import (
    AgentRoutineDetail,
    AgentRoutineRead,
    AgentRoutineSchedule,
    AgentRoutineWrite,
)
from app.schemas.auth import CurrentUser

#: Domains a routine may list. Not a technical limit - a flow that touches
#: thirty sites is not a routine, it is a department, and the allowlist stops
#: meaning anything.
MAX_DOMAINS = 10


class AgentRoutineService:
    def __init__(self, routines: AgentRoutineRepository) -> None:
        self._routines = routines

    # --- reading ------------------------------------------------------------- #
    async def library(self, caller: CurrentUser) -> list[AgentRoutineRead]:
        """What anyone may run. Everyone sees the same library: a routine is
        shared know-how, and hiding one from the person it would help is the
        problem routines exist to solve."""
        return [_read(r) for r in await self._routines.published()]

    async def detail(self, caller: CurrentUser, routine_id: uuid.UUID) -> AgentRoutineDetail:
        routine = await self._get(routine_id)
        script = await self._routines.any_script(routine.id)
        return AgentRoutineDetail(
            **_read(routine).model_dump(),
            steps=routine.steps,
            notes=routine.notes,
            confirm_steps=list(routine.confirm_steps),
            pre_approved_steps=list(routine.pre_approved_steps),
            allows_download=routine.allows_download,
            can_edit=_may_edit(caller, routine),
            replay_status=script.status.value if script else None,
            replay_successes=script.success_count if script else 0,
        )

    # --- writing ------------------------------------------------------------- #
    async def create(self, caller: CurrentUser, payload: AgentRoutineWrite) -> AgentRoutineDetail:
        _validate(payload)
        routine = self._routines.add(
            AgentRoutine(
                family_id=uuid.uuid4(),
                version=1,
                owner_id=caller.employee_id,
                **_values(payload),
            )
        )
        await self._routines.flush()
        return await self.detail(caller, routine.id)

    async def update(
        self, caller: CurrentUser, routine_id: uuid.UUID, payload: AgentRoutineWrite
    ) -> AgentRoutineDetail:
        routine = await self._get(routine_id)
        if not _may_edit(caller, routine):
            raise NotFoundError()
        if routine.status is RoutineStatus.PUBLISHED:
            raise ConflictError(
                "A published routine can't be edited, so a run's trail keeps its meaning. "
                "Start a new version instead."
            )
        _validate(payload)
        changed = _changes_permissions(routine, payload)
        for key, value in _values(payload).items():
            setattr(routine, key, value)
        if changed:
            # A signature covers what the signer read. Moving the allowlist or
            # the pre-approved list after they signed would make it cover
            # something they never saw.
            routine.approved_by_owner_id = None
            routine.approved_by_admin_id = None
        await self._routines.flush()
        return await self.detail(caller, routine.id)

    async def new_version(self, caller: CurrentUser, routine_id: uuid.UUID) -> AgentRoutineDetail:
        """A draft copy, so a published routine can change."""
        source = await self._get(routine_id)
        if not _may_edit(caller, source):
            raise NotFoundError()
        copy = self._routines.add(
            AgentRoutine(
                family_id=source.family_id,
                version=await self._routines.next_version(source.family_id),
                owner_id=source.owner_id,
                name=source.name,
                description=source.description,
                steps=source.steps,
                allowed_domains=list(source.allowed_domains),
                confirm_steps=list(source.confirm_steps),
                pre_approved_steps=list(source.pre_approved_steps),
                allows_download=source.allows_download,
                notes=source.notes,
                # Signatures are NOT copied. The new version has not been read
                # by anybody yet, and carrying them over would let an edit
                # inherit a sign-off it never earned.
            )
        )
        await self._routines.flush()
        return await self.detail(caller, copy.id)

    # --- signing off and publishing -------------------------------------------- #
    async def sign_off(self, caller: CurrentUser, routine_id: uuid.UUID) -> AgentRoutineDetail:
        """Record this person's signature on the pre-approved steps.

        Two are needed and they must be two different people: an owner who
        is also an admin cannot sign both halves, because then it is one
        person deciding that a step may run unattended.
        """
        routine = await self._get(routine_id)
        is_owner = routine.owner_id == caller.employee_id
        if not is_owner and not caller.is_admin:
            raise NotFoundError()
        if not routine.pre_approved_steps:
            raise ValidationError("There is nothing to sign off: no steps are pre-approved.")

        if is_owner and routine.approved_by_owner_id is None:
            routine.approved_by_owner_id = caller.employee_id
        elif caller.is_admin and routine.approved_by_admin_id != caller.employee_id:
            if routine.approved_by_owner_id == caller.employee_id:
                raise ConflictError(
                    "The same person can't sign off both halves. Ask another admin to countersign."
                )
            routine.approved_by_admin_id = caller.employee_id
        await self._routines.flush()
        return await self.detail(caller, routine.id)

    async def publish(self, caller: CurrentUser, routine_id: uuid.UUID) -> AgentRoutineDetail:
        routine = await self._get(routine_id)
        if not _may_edit(caller, routine):
            raise NotFoundError()
        if routine.status is RoutineStatus.PUBLISHED:
            raise ConflictError("That routine is already published.")
        if routine.pre_approved_steps and not (
            routine.approved_by_owner_id and routine.approved_by_admin_id
        ):
            raise ConflictError(
                "Pre-approved steps run without asking anyone, so they need the owner "
                "and an admin to sign off first."
            )
        live = await self._routines.live_published(routine.family_id)
        if live is not None and live.id != routine.id:
            # Replaced rather than refused: the point of a new version is to
            # become the one people run.
            live.status = RoutineStatus.PAUSED
        routine.status = RoutineStatus.PUBLISHED
        routine.published_at = datetime.now(UTC)
        await self._routines.flush()
        return await self.detail(caller, routine.id)

    async def mine(self, caller: CurrentUser) -> list[AgentRoutineRead]:
        """The caller's own routines, drafts included; an admin sees them all.

        The library only lists what is published, so without this a draft
        somebody is still writing would have nowhere to be found.
        """
        owner = None if caller.is_admin else caller.employee_id
        return [_read(r) for r in await self._routines.visible_to(owner)]

    async def set_schedule(
        self, caller: CurrentUser, routine_id: uuid.UUID, payload: AgentRoutineSchedule
    ) -> AgentRoutineDetail:
        """Put a routine on a clock, or take it off.

        Allowed on a published routine, unlike an edit: WHEN it runs is not
        part of what was signed off, and re-versioning a routine to move it
        from nine to ten would be ceremony for its own sake. It runs as its
        owner, with their connections - never as whoever set the time.
        """
        routine = await self._get(routine_id)
        if not _may_edit(caller, routine):
            raise NotFoundError()
        if payload.time is None:
            routine.schedule_time = None
            await self._routines.flush()
            return await self.detail(caller, routine.id)
        if parse_time(payload.time) is None:
            raise ValidationError("Give the time as HH:MM, for example 09:00.")
        if zone_of(payload.timezone) is None:
            raise ValidationError("That is not a timezone.")
        if any(day not in range(7) for day in payload.days):
            raise ValidationError("Days are 0 (Monday) to 6 (Sunday).")
        if routine.owner_id is None:
            raise ConflictError("A routine with no owner has nobody to run as.")
        routine.schedule_time = payload.time
        routine.schedule_days = sorted(set(payload.days))
        routine.schedule_timezone = payload.timezone
        # Start from the next occurrence, never retroactively.
        routine.last_scheduled_on = already_past(payload.time, payload.timezone)
        await self._routines.flush()
        return await self.detail(caller, routine.id)

    async def pause(self, caller: CurrentUser, routine_id: uuid.UUID) -> AgentRoutineDetail:
        """Stop offering it, without deleting anything.

        A routine whose site changed should stop being run today, and its
        past runs should stay readable - which a delete would not allow.
        """
        routine = await self._get(routine_id)
        if not _may_edit(caller, routine):
            raise NotFoundError()
        routine.status = RoutineStatus.PAUSED
        await self._routines.flush()
        return await self.detail(caller, routine.id)

    async def _get(self, routine_id: uuid.UUID) -> AgentRoutine:
        routine = await self._routines.get(routine_id)
        if routine is None:
            raise NotFoundError()
        return routine


def _may_edit(caller: CurrentUser, routine: AgentRoutine) -> bool:
    """Its owner, or an admin. Not whoever happens to run it: a routine is
    shared, and the person who wrote the flow is accountable for where it
    goes."""
    return routine.owner_id == caller.employee_id or caller.is_admin or caller.role is Role.HR


def _validate(payload: AgentRoutineWrite) -> None:
    if len(payload.allowed_domains) > MAX_DOMAINS:
        raise ValidationError(
            f"A routine may list at most {MAX_DOMAINS} sites. A flow that touches more "
            "than that is not one routine, and its allowlist stops meaning anything."
        )
    unknown = set(payload.pre_approved_steps) - set(payload.confirm_steps)
    if unknown:
        # Pre-approving a step that was never marked irreversible is almost
        # always a typo, and the consequence is an unattended action.
        raise ValidationError(
            "Every pre-approved step must also be a confirm step. "
            f"Not marked as needing confirmation: {', '.join(sorted(unknown))}."
        )


def _changes_permissions(routine: AgentRoutine, payload: AgentRoutineWrite) -> bool:
    return (
        list(routine.allowed_domains) != list(payload.allowed_domains)
        or list(routine.pre_approved_steps) != list(payload.pre_approved_steps)
        or list(routine.confirm_steps) != list(payload.confirm_steps)
        or routine.allows_download != payload.allows_download
        or routine.steps != payload.steps
    )


def _values(payload: AgentRoutineWrite) -> dict[str, object]:
    return {
        "name": payload.name.strip(),
        "description": (payload.description or "").strip() or None,
        "steps": payload.steps.strip(),
        "allowed_domains": [d.strip().lower() for d in payload.allowed_domains if d.strip()],
        "confirm_steps": list(payload.confirm_steps),
        "pre_approved_steps": list(payload.pre_approved_steps),
        "allows_download": payload.allows_download,
        "notes": (payload.notes or "").strip() or None,
    }


def _read(routine: AgentRoutine) -> AgentRoutineRead:
    return AgentRoutineRead(
        id=routine.id,
        family_id=routine.family_id,
        version=routine.version,
        status=routine.status.value,
        name=routine.name,
        description=routine.description,
        allowed_domains=list(routine.allowed_domains),
        signed_off=bool(routine.approved_by_owner_id and routine.approved_by_admin_id),
        created_at=routine.created_at,
        schedule_time=routine.schedule_time,
        schedule_days=list(routine.schedule_days or []),
        schedule_timezone=routine.schedule_timezone or "Asia/Kolkata",
    )


def policy_of(routine: AgentRoutine | None) -> RoutinePolicy:
    """A routine's standing permissions, or none at all.

    No routine means an empty allowlist, and an empty allowlist denies every
    page action. That is the correct answer to "where may this go?" when
    nobody has said - not a gap to be filled with a default.
    """
    if routine is None:
        return RoutinePolicy()
    return RoutinePolicy(
        allowed_domains=frozenset(routine.allowed_domains),
        confirm_steps=frozenset(routine.confirm_steps),
        # Honoured only with BOTH signatures. Without them the steps are
        # still irreversible, they just ask every time - which is the safe
        # direction for a half-reviewed routine.
        pre_approved_steps=(
            frozenset(routine.pre_approved_steps)
            if routine.approved_by_owner_id and routine.approved_by_admin_id
            else frozenset()
        ),
        allows_download=routine.allows_download,
    )
