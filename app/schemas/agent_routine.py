"""Routine shapes for the API."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class AgentRoutineWrite(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=2_000)
    #: The steps in the owner's words. Prose the agent reads as a plan, not a
    #: program - the recorded script is what a successful run makes of it.
    steps: str = Field(default="", max_length=20_000)
    #: Where runs of this routine may go. Empty means nowhere.
    allowed_domains: list[str] = Field(default_factory=list)
    #: Steps the author says cannot be undone.
    confirm_steps: list[str] = Field(default_factory=list)
    #: Of those, the ones signed off to run without asking every time.
    pre_approved_steps: list[str] = Field(default_factory=list)
    allows_download: bool = False
    notes: str | None = Field(default=None, max_length=4_000)


class AgentRoutineRead(BaseModel):
    id: uuid.UUID
    family_id: uuid.UUID
    version: int
    status: str
    name: str
    description: str | None
    allowed_domains: list[str]
    #: Whether both signatures are on the pre-approved steps.
    signed_off: bool
    created_at: datetime
    #: "09:00", or None for a routine only run by hand.
    schedule_time: str | None = None
    schedule_days: list[int] = Field(default_factory=list)
    schedule_timezone: str = "Asia/Kolkata"
    #: Who it runs as when it runs on a clock.
    owner_name: str | None = None


class AgentRoutineDetail(AgentRoutineRead):
    steps: str
    notes: str | None
    confirm_steps: list[str]
    pre_approved_steps: list[str]
    allows_download: bool
    can_edit: bool
    #: Whether a recorded script exists and whether it may replay. `active`
    #: is the one that costs nothing to run.
    replay_status: str | None = None
    replay_successes: int = 0


class AgentRoutineSchedule(BaseModel):
    """When a routine runs by itself. `time` None takes it off the clock."""

    time: str | None = Field(default=None, max_length=5)
    days: list[int] = Field(default_factory=list, max_length=7)
    timezone: str = Field(default="Asia/Kolkata", max_length=64)
