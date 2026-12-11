"""The assistant reads attendance and leave exactly as its user could.

These are written against the rules on the Roles & Access page, not against
this module: if the module ever started deciding scope itself, these are the
tests that would catch it disagreeing with the page.

Cast (from the shared seed): Ada is an admin, Max a manager, Remy reports to
Max, Olive reports to nobody here.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError
from app.models.employee import Role
from app.models.leave import Leave, LeaveStatus, LeaveType
from app.schemas.auth import CurrentUser
from app.services.agent_people_reads import PersonNotFound, build_people_reads
from tests.conftest import _Seed


def _as(person: object, role: Role) -> CurrentUser:
    return CurrentUser(employee_id=person.id, role=role, manager_id=None)  # type: ignore[attr-defined]


async def _leave(db: AsyncSession, who: object, reason: str) -> None:
    start = datetime.now(UTC) + timedelta(days=10)
    db.add(
        Leave(
            employee_id=who.id,  # type: ignore[attr-defined]
            leave_type=LeaveType.SICK,
            start_date=start,
            end_date=start,
            reason=reason,
            status=LeaveStatus.SUBMITTED,
        )
    )
    await db.flush()


# --- who can be asked about -------------------------------------------------- #
async def test_with_no_name_it_is_always_yourself(db: AsyncSession, seed: _Seed) -> None:
    reads = build_people_reads(db)

    me = await reads.resolve(_as(seed.report, Role.EXECUTIVE), None)

    assert me.id == seed.report.id


async def test_a_manager_can_ask_about_their_report(db: AsyncSession, seed: _Seed) -> None:
    """Manager: themselves plus everyone below them on the org chart."""
    reads = build_people_reads(db)

    found = await reads.resolve(_as(seed.manager, Role.MANAGER), "Remy Report")

    assert found.id == seed.report.id


async def test_an_executive_cannot_ask_about_anyone_else(db: AsyncSession, seed: _Seed) -> None:
    """Executive: their own data only. A colleague's name reads as nobody by
    that name, never as "not allowed", which would confirm they exist."""
    reads = build_people_reads(db)

    with pytest.raises(PersonNotFound) as raised:
        await reads.resolve(_as(seed.report, Role.EXECUTIVE), "Olive Outsider")
    assert "Olive Outsider" not in raised.value.nearest


async def test_a_manager_cannot_reach_outside_their_tree(db: AsyncSession, seed: _Seed) -> None:
    reads = build_people_reads(db)

    with pytest.raises(PersonNotFound):
        await reads.resolve(_as(seed.manager, Role.MANAGER), "Olive")


async def test_an_admin_can_ask_about_anyone(db: AsyncSession, seed: _Seed) -> None:
    reads = build_people_reads(db)

    found = await reads.resolve(_as(seed.admin, Role.ADMIN), "Olive")

    assert found.id == seed.outsider.id


# --- leave: narrower than everything else, on purpose ------------------------ #
async def test_an_admin_does_not_see_other_peoples_leave(db: AsyncSession, seed: _Seed) -> None:
    """The page: admin is deliberately not org-wide for personal matters.
    Leave goes to the reporting manager and HR."""
    await _leave(db, seed.outsider, "family matter")
    reads = build_people_reads(db)

    seen = await reads.leaves(_as(seed.admin, Role.ADMIN), None)

    assert all(row["person"] != seed.outsider.full_name for row in seen)


async def test_hr_sees_everyones_leave_but_not_why(db: AsyncSession, seed: _Seed) -> None:
    """HR administers leave org-wide, so it sees the request. The reason is
    still kept out of what the assistant repeats - see the module note."""
    await _leave(db, seed.outsider, "family matter")
    reads = build_people_reads(db)

    seen = await reads.leaves(_as(seed.admin, Role.HR), None)

    rows = [row for row in seen if row["person"] == seed.outsider.full_name]
    assert rows and "reason" not in rows[0]


async def test_your_own_leave_carries_your_own_reason(db: AsyncSession, seed: _Seed) -> None:
    await _leave(db, seed.report, "dentist")
    reads = build_people_reads(db)

    seen = await reads.leaves(_as(seed.report, Role.EXECUTIVE), None)

    assert seen[0]["reason"] == "dentist"


async def test_a_manager_sees_their_reports_leave(db: AsyncSession, seed: _Seed) -> None:
    await _leave(db, seed.report, "dentist")
    reads = build_people_reads(db)

    seen = await reads.leaves(_as(seed.manager, Role.MANAGER), None)

    assert [row["person"] for row in seen] == [seed.report.full_name]
    assert "reason" not in seen[0]


# --- balances and attendance go through the same gates ----------------------- #
async def test_a_balance_outside_your_scope_is_refused(db: AsyncSession, seed: _Seed) -> None:
    """Even if a person were somehow resolved, the service re-checks."""
    reads = build_people_reads(db)

    with pytest.raises(NotFoundError):
        await reads.balance(_as(seed.report, Role.EXECUTIVE), seed.outsider)


async def test_attendance_outside_your_scope_is_refused(db: AsyncSession, seed: _Seed) -> None:
    reads = build_people_reads(db)

    with pytest.raises(NotFoundError):
        await reads.attendance(_as(seed.report, Role.EXECUTIVE), seed.outsider, None, None)


async def test_your_own_attendance_comes_back_with_counts(db: AsyncSession, seed: _Seed) -> None:
    reads = build_people_reads(db)

    seen = await reads.attendance(_as(seed.report, Role.EXECUTIVE), seed.report, None, None)

    assert seen["person"] == seed.report.full_name
    assert "summary" in seen and "late_days" in seen
