"""Routines: one person's working flow, turned into something anyone can run.

The plan's central idea, and the reason the whole thing pays for itself. A
routine names where a flow may go, which of its steps cannot be undone, and
which of those an owner has signed off to run without asking every time.

Two tables.

* `agent_routines` - the flow as a person wrote it. Versioned, because a run
  pins the version it used: a routine edited mid-month must not change what
  last week's run is recorded as having followed.
* `agent_routine_scripts` - the same flow as the browser actually performed
  it, recorded from a run that worked. **This is the cost lever.** A mature
  routine replays its script with no model calls at all, which is the
  difference between a run costing fifty cents and costing nothing.

The allowlist lives here rather than on the run because it is a property of
the work, not of one attempt at it. A run with no routine therefore has no
allowlist - and the policy engine denies every page action, which is the
correct answer to "where may this go?" when nobody has said.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import (
    JSON,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class RoutineStatus(StrEnum):
    DRAFT = "draft"
    PUBLISHED = "published"
    #: Stopped without being deleted - a routine whose success rate collapsed,
    #: or whose site changed. Keeps its runs readable.
    PAUSED = "paused"


class ScriptStatus(StrEnum):
    #: Recorded but not yet trusted to replay on its own.
    CANDIDATE = "candidate"
    ACTIVE = "active"
    #: A step stopped matching. Replay is off until an owner accepts the fix
    #: the agent proposed; nothing changes behind their back.
    BROKEN = "broken"


class AgentRoutine(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "agent_routines"
    __table_args__ = (
        UniqueConstraint("family_id", "version", name="uq_agent_routines_version"),
        Index("ix_agent_routines_live", "status", "name"),
    )

    #: Stable across versions, so "this routine" means something when its
    #: text has been rewritten four times.
    family_id: Mapped[uuid.UUID] = mapped_column(index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[RoutineStatus] = mapped_column(
        SAEnum(RoutineStatus, name="agentroutinestatus"), default=RoutineStatus.DRAFT
    )

    name: Mapped[str] = mapped_column(String(160))
    description: Mapped[str | None] = mapped_column(Text, default=None)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), default=None, index=True
    )

    #: The steps in the owner's words. Prose, not a program: the agent reads
    #: them as a plan, and the script below is what a successful run makes of
    #: them.
    steps: Mapped[str] = mapped_column(Text, default="")
    #: Where this run may go. Empty means nowhere, which is the right default.
    allowed_domains: Mapped[list[str]] = mapped_column(JSON, default=list)
    #: Step keys the author marked as irreversible - the most reliable of the
    #: policy engine's three detections, because a person wrote it down.
    confirm_steps: Mapped[list[str]] = mapped_column(JSON, default=list)
    #: Step keys an owner AND an admin signed off to run without asking each
    #: time. Payments and deletions are refused here whatever this says.
    pre_approved_steps: Mapped[list[str]] = mapped_column(JSON, default=list)
    #: Whether downloads are allowed at all.
    allows_download: Mapped[bool] = mapped_column(default=False)
    #: Site quirks, loaded as a memory file only with this routine.
    notes: Mapped[str | None] = mapped_column(Text, default=None)

    #: Who signed off the pre-approved steps. Both are required, and both are
    #: cleared whenever those steps change - a signature covers what it was
    #: given, not whatever the list becomes later.
    approved_by_owner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), default=None
    )
    approved_by_admin_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), default=None
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    # --- running on a clock ---------------------------------------------- #
    #: "09:00" in `schedule_timezone`, or None for a routine only run by hand.
    schedule_time: Mapped[str | None] = mapped_column(String(5), default=None)
    #: Weekdays it runs on, Monday = 0. Empty means every day.
    schedule_days: Mapped[list[int]] = mapped_column(JSON, default=list)
    schedule_timezone: Mapped[str] = mapped_column(String(64), default="Asia/Kolkata")
    #: The local date it last fired for. One run per day however often the
    #: worker looks, and what stops a routine scheduled at 3pm for "09:00"
    #: from firing retroactively the moment it is saved.
    last_scheduled_on: Mapped[date | None] = mapped_column(Date, default=None)


class AgentRoutineScript(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """What a successful run actually did, so the next one need not think.

    The plan's biggest cost lever: "a mature routine costs close to nothing;
    the model only pays for new routines, broken steps and one-off chat."

    Every replayed step checks its expected element and page before acting. A
    mismatch does NOT guess - it hands that step to the model and flags the
    routine, because a script that drifts silently is worse than one that
    stops.
    """

    __tablename__ = "agent_routine_scripts"
    __table_args__ = (Index("ix_agent_routine_scripts_live", "routine_id", "status"),)

    routine_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_routines.id", ondelete="CASCADE"), index=True
    )
    #: The recorded steps: tool, arguments, and what the page looked like.
    steps: Mapped[list[dict[str, object]]] = mapped_column(JSON, default=list)
    status: Mapped[ScriptStatus] = mapped_column(
        SAEnum(ScriptStatus, name="agentscriptstatus"), default=ScriptStatus.CANDIDATE
    )
    #: How many runs it has replayed cleanly. A candidate becomes active only
    #: after the plan's "succeeds a few times", so one lucky run cannot
    #: promote a flow that happens to work on a quiet Tuesday.
    success_count: Mapped[int] = mapped_column(Integer, default=0)
    recorded_from_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="SET NULL"), default=None
    )
    broken_reason: Mapped[str | None] = mapped_column(Text, default=None)


#: Clean replays before a candidate script is trusted to run on its own.
PROMOTE_AFTER = 3
