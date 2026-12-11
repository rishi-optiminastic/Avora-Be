"""Routines: who may change where an agent is allowed to go.

A routine is the only thing that says where a run may act, and a
pre-approved step is the one place the approval gate is deliberately
skipped. So these tests are about signatures - who gave them, what they
covered, and what invalidates them.

The failure they exist to stop is quiet: somebody edits a published routine's
allowlist after it was signed off, and an agent starts acting unattended on
a site nobody reviewed.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.agent_routine import RoutineStatus
from app.models.employee import Role
from app.repositories.agent_routine import AgentRoutineRepository
from app.schemas.agent_routine import AgentRoutineWrite
from app.schemas.auth import CurrentUser
from app.services.agent_routine_service import AgentRoutineService, policy_of
from tests.conftest import _Seed


def _service(db: AsyncSession) -> AgentRoutineService:
    return AgentRoutineService(AgentRoutineRepository(db))


def _owner(seed: _Seed) -> CurrentUser:
    return CurrentUser(employee_id=seed.report.id, role=Role.EXECUTIVE, manager_id=None)


def _admin(seed: _Seed) -> CurrentUser:
    return CurrentUser(employee_id=seed.admin.id, role=Role.ADMIN, manager_id=None)


def _draft(**over: object) -> AgentRoutineWrite:
    base = {
        "name": "Ship today's orders",
        "steps": "Open iThink, download labels, mark shipped.",
        "allowed_domains": ["ithink.test"],
        "confirm_steps": ["download-labels", "book-awb"],
        "pre_approved_steps": [],
    }
    base.update(over)
    return AgentRoutineWrite(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Publishing
# --------------------------------------------------------------------------- #
async def test_a_routine_with_no_sites_can_be_published_and_reaches_none(
    db: AsyncSession, seed: _Seed
) -> None:
    """A routine that works through integrations names no website at all.
    It publishes, and its policy still lets the browser go nowhere."""
    service = _service(db)
    routine = await service.create(_owner(seed), _draft(allowed_domains=[]))

    published = await service.publish(_owner(seed), routine.id)

    assert published.status == RoutineStatus.PUBLISHED.value
    row = await AgentRoutineRepository(db).get(published.id)
    assert policy_of(row).allowed_domains == frozenset()
    assert policy_of(row).anywhere is False


async def test_publishing_a_new_version_pauses_the_old_one(db: AsyncSession, seed: _Seed) -> None:
    """Two published versions would make "run this routine" ambiguous, and
    the ambiguity would resolve differently per query."""
    service = _service(db)
    caller = _owner(seed)
    first = await service.publish(caller, (await service.create(caller, _draft())).id)
    second = await service.new_version(caller, first.id)

    published = await service.publish(caller, second.id)

    assert published.version == 2
    assert (await service.detail(caller, first.id)).status == RoutineStatus.PAUSED.value
    assert [r.id for r in await service.library(caller)] == [second.id]


async def test_a_published_routine_cannot_be_edited(db: AsyncSession, seed: _Seed) -> None:
    """A run pins the version it followed. Letting the text change underneath
    would make its trail a lie."""
    service = _service(db)
    caller = _owner(seed)
    routine = await service.publish(caller, (await service.create(caller, _draft())).id)

    with pytest.raises(ConflictError):
        await service.update(caller, routine.id, _draft(name="Something else"))


async def test_a_paused_routine_leaves_the_library(db: AsyncSession, seed: _Seed) -> None:
    service = _service(db)
    caller = _owner(seed)
    routine = await service.publish(caller, (await service.create(caller, _draft())).id)

    await service.pause(caller, routine.id)

    assert await service.library(caller) == []


# --------------------------------------------------------------------------- #
# Sign-off: the two-signature rule
# --------------------------------------------------------------------------- #
async def test_pre_approved_steps_need_both_signatures_before_publishing(
    db: AsyncSession, seed: _Seed
) -> None:
    """A pre-approved step runs with nobody watching. One person deciding
    that alone is what the second signature exists to prevent."""
    service = _service(db)
    owner, admin = _owner(seed), _admin(seed)
    routine = await service.create(owner, _draft(pre_approved_steps=["download-labels"]))

    with pytest.raises(ConflictError):
        await service.publish(owner, routine.id)

    await service.sign_off(owner, routine.id)
    with pytest.raises(ConflictError):
        await service.publish(owner, routine.id)  # still only one

    await service.sign_off(admin, routine.id)
    published = await service.publish(owner, routine.id)
    assert published.signed_off is True


async def test_one_person_cannot_sign_both_halves(db: AsyncSession, seed: _Seed) -> None:
    """An owner who is also an admin is still one person."""
    service = _service(db)
    admin_owner = _admin(seed)
    routine = await service.create(admin_owner, _draft(pre_approved_steps=["download-labels"]))
    await service.sign_off(admin_owner, routine.id)

    with pytest.raises(ConflictError):
        await service.sign_off(admin_owner, routine.id)


async def test_changing_the_allowlist_clears_both_signatures(db: AsyncSession, seed: _Seed) -> None:
    """The quiet failure this guards: a routine signed off for one site is
    edited to point at another, and nobody re-reads it."""
    service = _service(db)
    owner, admin = _owner(seed), _admin(seed)
    routine = await service.create(owner, _draft(pre_approved_steps=["download-labels"]))
    await service.sign_off(owner, routine.id)
    await service.sign_off(admin, routine.id)
    assert (await service.detail(owner, routine.id)).signed_off is True

    await service.update(
        owner,
        routine.id,
        _draft(pre_approved_steps=["download-labels"], allowed_domains=["somewhere-else.test"]),
    )

    assert (await service.detail(owner, routine.id)).signed_off is False


async def test_a_new_version_does_not_inherit_a_sign_off(db: AsyncSession, seed: _Seed) -> None:
    """Otherwise an edit inherits approval it never earned."""
    service = _service(db)
    owner, admin = _owner(seed), _admin(seed)
    routine = await service.create(owner, _draft(pre_approved_steps=["download-labels"]))
    await service.sign_off(owner, routine.id)
    await service.sign_off(admin, routine.id)
    await service.publish(owner, routine.id)

    copy = await service.new_version(owner, routine.id)

    assert copy.signed_off is False


async def test_pre_approving_a_step_nobody_marked_irreversible_is_refused(
    db: AsyncSession, seed: _Seed
) -> None:
    """Almost always a typo, and the consequence is an unattended action."""
    with pytest.raises(ValidationError):
        await _service(db).create(
            _owner(seed), _draft(confirm_steps=["a"], pre_approved_steps=["typo"])
        )


async def test_a_routine_may_not_list_the_whole_internet(db: AsyncSession, seed: _Seed) -> None:
    """A flow touching thirty sites is not one routine, and its allowlist
    stops meaning anything."""
    with pytest.raises(ValidationError):
        await _service(db).create(
            _owner(seed), _draft(allowed_domains=[f"site{i}.test" for i in range(11)])
        )


# --------------------------------------------------------------------------- #
# Who may change one
# --------------------------------------------------------------------------- #
async def test_only_the_owner_or_an_admin_may_edit(db: AsyncSession, seed: _Seed) -> None:
    """Not whoever runs it: the person who wrote the flow is accountable for
    where it goes."""
    service = _service(db)
    routine = await service.create(_owner(seed), _draft())
    stranger = CurrentUser(employee_id=uuid.uuid4(), role=Role.EXECUTIVE, manager_id=None)

    with pytest.raises(NotFoundError):
        await service.update(stranger, routine.id, _draft(name="Mine now"))
    with pytest.raises(NotFoundError):
        await service.publish(stranger, routine.id)
    with pytest.raises(NotFoundError):
        await service.pause(stranger, routine.id)


async def test_everyone_sees_the_library(db: AsyncSession, seed: _Seed) -> None:
    """A routine is shared know-how. Hiding one from the person it would help
    is the problem routines exist to solve."""
    service = _service(db)
    owner = _owner(seed)
    await service.publish(owner, (await service.create(owner, _draft())).id)

    stranger = CurrentUser(employee_id=uuid.uuid4(), role=Role.INTERN, manager_id=None)
    assert len(await service.library(stranger)) == 1


# --------------------------------------------------------------------------- #
# What the policy engine is handed
# --------------------------------------------------------------------------- #
async def test_no_routine_means_no_allowlist_at_all(db: AsyncSession, seed: _Seed) -> None:
    """The correct answer to "where may this go?" when nobody has said - not
    a gap to be filled with a default."""
    assert policy_of(None).allowed_domains == frozenset()


async def test_unsigned_pre_approvals_are_not_honoured(db: AsyncSession, seed: _Seed) -> None:
    """A half-reviewed routine still asks every time. The steps stay
    irreversible; only the skipping of the prompt is withheld."""
    service = _service(db)
    owner = _owner(seed)
    created = await service.create(owner, _draft(pre_approved_steps=["download-labels"]))
    routine = await AgentRoutineRepository(db).get(created.id)
    assert routine is not None

    policy = policy_of(routine)

    assert policy.pre_approved_steps == frozenset()
    assert "download-labels" in policy.confirm_steps


async def test_a_signed_routine_hands_over_its_pre_approvals(db: AsyncSession, seed: _Seed) -> None:
    service = _service(db)
    owner, admin = _owner(seed), _admin(seed)
    created = await service.create(owner, _draft(pre_approved_steps=["download-labels"]))
    await service.sign_off(owner, created.id)
    await service.sign_off(admin, created.id)
    routine = await AgentRoutineRepository(db).get(created.id)
    assert routine is not None

    policy = policy_of(routine)

    assert policy.pre_approved_steps == frozenset({"download-labels"})
    assert policy.allowed_domains == frozenset({"ithink.test"})
