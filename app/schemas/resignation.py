"""Resignation request/response schemas (Golden rule #5)."""

from __future__ import annotations

import uuid
from datetime import date, datetime

from pydantic import BaseModel, Field

from app.models.resignation import ResignationStatus
from app.schemas.common import ORMModel


class ResignationCreate(BaseModel):
    """An employee submits their own resignation."""

    reason: str | None = Field(default=None, max_length=2000)
    # Ignored: the server sets the last working day from the notice period.
    # Still accepted so an older client does not fail validation.
    last_working_day: date | None = None


class ResignationNotice(BaseModel):
    """What the caller's notice period would be if they resigned today."""

    on_probation: bool
    notice_days: int
    last_working_day: date


class ResignationDecision(BaseModel):
    """HR/Admin accept or reject a submitted resignation."""

    accept: bool
    note: str | None = Field(default=None, max_length=1000)


class ResignationRead(ORMModel):
    id: uuid.UUID
    employee_id: uuid.UUID
    # `reason` and `decision_note` are None for a reporting manager reading a
    # report's resignation (`resignation_service.read_for`): only the resigner
    # and HR/Admin see them.
    reason: str | None
    last_working_day: date
    status: ResignationStatus
    reviewer_id: uuid.UUID | None
    decided_at: datetime | None
    decision_note: str | None
    created_at: datetime
    updated_at: datetime
