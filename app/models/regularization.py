"""Regularization — a request to correct one day's attendance.

Two shapes, told apart by whether `requested_clock_out_at` is set:

* **Credit** (no times). "Count this day as full anyway." Approval spends one of
  the employee's monthly credits and makes the day classify as FULL_DAY whatever
  the hours say. The original, for a late arrival with a good reason.

* **Time correction** (times given). "I was here until 19:00, I just forgot to
  punch out." Approval writes the stated times onto the work session and lets
  the day re-classify on those real hours. It costs no credit and grants no
  outcome: a correction states a FACT, and the hours bar still has to be cleared
  on its own. Someone who really did six hours still gets a half day.

Keeping them apart matters. Without the split, every forgotten punch-out would
have to be laundered through a credit that silently forces a full day, which
both burns the allowance meant for genuine lateness and leaves the recorded
hours wrong for reports and payroll.

`day` is the local office date as YYYY-MM-DD.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class RegularizationStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class Regularization(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "regularizations"
    __table_args__ = (Index("ix_regularizations_employee_day", "employee_id", "day"),)

    employee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"), index=True
    )
    day: Mapped[str] = mapped_column(String(10))  # YYYY-MM-DD (local office date)
    reason: Mapped[str | None] = mapped_column(String(500), default=None)

    # What the employee says the real punches were, when they forgot one. Stored
    # as the employee's CLAIM; only approval writes them onto the work session.
    # A row with `requested_clock_out_at` set is a time correction (see module
    # docstring) and is excluded from the monthly credit count.
    requested_clock_in_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    requested_clock_out_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    status: Mapped[RegularizationStatus] = mapped_column(
        default=RegularizationStatus.PENDING, index=True
    )
    reviewed_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), default=None
    )
    review_note: Mapped[str | None] = mapped_column(String(500), default=None)
