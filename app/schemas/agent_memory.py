"""The memory API's shapes."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class AgentMemoryRead(BaseModel):
    scope: str
    scope_id: str | None
    content: str
    version: int
    #: The size limit, so the editor can show it rather than let someone
    #: write past it and be refused on save.
    cap: int
    #: Whether THIS caller may change it, so the UI shows the org file
    #: read-only instead of offering an edit the API will refuse.
    can_edit: bool


class AgentMemoryWrite(BaseModel):
    #: `org`, `team` or `person`. The subject is never sent: it is derived
    #: from the caller, so nobody can write another team's file by naming it.
    scope: str
    content: str = Field(max_length=20_000)


class AgentProposalRead(BaseModel):
    id: uuid.UUID
    scope: str
    text: str
    #: Which run suggested it. The text alone never says whether an idea came
    #: from the work or from a page the agent read.
    run_id: uuid.UUID | None
    created_at: datetime


class AgentProposalDecide(BaseModel):
    accept: bool
