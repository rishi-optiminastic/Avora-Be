"""Routines on a clock: once a day, never retroactively, never twice.

The failure this guards is a sheet with two rows for one day, or a job that
fires the instant it is saved. Both are decided by a few lines of date
arithmetic, tested here with nothing but a clock.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_policy import (
    PageSignals,
    RoutinePolicy,
    ToolCall,
    Verdict,
    classify,
    step_key_for,
)
from app.core.agent_schedule import already_past, due_on, parse_time
from app.models.agent_routine import AgentRoutine, RoutineStatus
from app.models.agent_run import AgentRun
from app.services.agent_scheduler import enqueue_due
from tests.conftest import _Seed

# 09:00 in Kolkata is 03:30 UTC.
_BEFORE = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)
_AFTER = datetime(2026, 12, 11, 4, 0, tzinfo=UTC)
_TODAY = date(2026, 12, 11)


def _due(now: datetime, last: date | None = None, days: list[int] | None = None) -> date | None:
    return due_on(
        schedule_time="09:00",
        days=days or [],
        timezone="Asia/Kolkata",
        last_fired=last,
        now=now,
    )


def test_it_waits_for_its_time_then_fires_for_today() -> None:
    assert _due(_BEFORE) is None
    assert _due(_AFTER) == _TODAY


def test_it_fires_once_a_day_however_often_it_is_asked() -> None:
    assert _due(_AFTER, last=_TODAY) is None


def test_a_weekday_routine_skips_the_other_days() -> None:
    friday = _TODAY.weekday()
    assert _due(_AFTER, days=[friday]) == _TODAY
    assert _due(_AFTER, days=[(friday + 1) % 7]) is None


def test_saving_a_time_that_has_passed_starts_tomorrow() -> None:
    """Nobody setting up a daily job at 3pm expects it to run that second."""
    assert already_past("09:00", "Asia/Kolkata", _AFTER) == _TODAY
    assert already_past("09:00", "Asia/Kolkata", _BEFORE) is None


def test_a_bad_time_or_zone_never_fires() -> None:
    assert parse_time("9am") is None and parse_time("24:00") is None
    assert (
        due_on(schedule_time="09:00", days=[], timezone="Mars/Olympus", last_fired=None, now=_AFTER)
        is None
    )


async def _routine(db: AsyncSession, seed: _Seed) -> AgentRoutine:
    routine = AgentRoutine(
        family_id=seed.report.id,
        version=1,
        owner_id=seed.report.id,
        name="Daily ads sheet",
        steps="Pull yesterday's Meta Ads numbers and append them to the sheet.",
        status=RoutineStatus.PUBLISHED,
        schedule_time="09:00",
        schedule_timezone="Asia/Kolkata",
    )
    db.add(routine)
    await db.flush()
    return routine


async def test_a_due_routine_is_queued_once_as_its_owner(db: AsyncSession, seed: _Seed) -> None:
    """Two sweeps in the same morning must leave one run, not two - and the
    run belongs to the routine's owner, whose connections it will use."""
    routine = await _routine(db, seed)

    assert await enqueue_due(db, _AFTER) == 1
    assert await enqueue_due(db, _AFTER) == 0

    runs = (await db.execute(select(AgentRun))).scalars().all()
    assert len(runs) == 1
    assert runs[0].employee_id == seed.report.id
    assert runs[0].routine_id == routine.id


async def test_nothing_is_queued_before_its_time(db: AsyncSession, seed: _Seed) -> None:
    await _routine(db, seed)

    assert await enqueue_due(db, _BEFORE) == 0


# --- running a write with nobody there ------------------------------------- #
_APPEND = "GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND"


def _act(slug: str) -> ToolCall:
    arguments = {"tool": slug, "arguments": {}}
    return ToolCall(
        "integration_act", arguments, step_key=step_key_for("integration_act", arguments)
    )


def test_a_signed_off_integration_action_runs_without_asking() -> None:
    """The point of a scheduled routine: at nine, nobody is there to click."""
    signed = RoutinePolicy(pre_approved_steps=frozenset({_APPEND}))

    assert classify(_act(_APPEND), signals=PageSignals(), routine=signed).verdict is Verdict.AUTO


def test_only_the_named_action_is_pre_approved() -> None:
    """Signing off "append to the sheet" is not signing off every write."""
    signed = RoutinePolicy(pre_approved_steps=frozenset({_APPEND}))

    other = classify(_act("GMAIL_SEND_EMAIL"), signals=PageSignals(), routine=signed)
    assert other.verdict is Verdict.APPROVE


def test_a_deletion_cannot_be_pre_approved_by_listing_it() -> None:
    """Deletions and payments ask every time, whatever a routine says."""
    slug = "GOOGLESHEETS_DELETE_SHEET"
    signed = RoutinePolicy(pre_approved_steps=frozenset({slug}))

    assert classify(_act(slug), signals=PageSignals(), routine=signed).verdict is Verdict.APPROVE
