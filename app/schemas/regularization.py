"""Regularization request/response schemas (Golden rule #5)."""

from __future__ import annotations

import datetime
import uuid

from pydantic import BaseModel, Field, model_validator

from app.models.regularization import RegularizationStatus

_DATE = r"^\d{4}-\d{2}-\d{2}$"


class RegularizationCreate(BaseModel):
    """Either a credit request (times omitted) or a time correction (times
    given). See `app.models.regularization` for what the two mean."""

    day: str = Field(pattern=_DATE)
    reason: str | None = Field(default=None, max_length=500)
    # What the real punches were, for a day someone forgot to clock out of (or
    # in to). Both are instants, sent as UTC; the service checks they fall on
    # `day` in the office timezone, which it alone knows.
    requested_clock_in_at: datetime.datetime | None = None
    requested_clock_out_at: datetime.datetime | None = None

    @model_validator(mode="after")
    def _check_times(self) -> RegularizationCreate:
        cin, cout = self.requested_clock_in_at, self.requested_clock_out_at
        if cin is not None and cout is None:
            # A clock-in alone cannot be applied: without an end the day has no
            # hours, so this would silently do nothing on approval.
            raise ValueError("Give the clock-out time too, or neither.")
        if cin is not None and cout is not None and cout <= cin:
            raise ValueError("Clock-out must be after clock-in.")
        return self


class RegularizationReview(BaseModel):
    approve: bool
    review_note: str | None = Field(default=None, max_length=500)


class RegularizationRead(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    employee_id: uuid.UUID
    day: str
    reason: str | None
    requested_clock_in_at: datetime.datetime | None = None
    requested_clock_out_at: datetime.datetime | None = None
    status: RegularizationStatus
    reviewed_by_id: uuid.UUID | None
    review_note: str | None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    # Whether the CALLER may approve/reject it now, from the same server rule the
    # review endpoint enforces - so the UI never offers a button that 403s.
    can_decide: bool = False
