"""Effective-dated strict hours + regularization punch corrections

Two columns, both nullable, both no-ops until someone sets them.

`attendance_policy.strict_hours_from` is the date the full-day hours bar stops
granting `full_day_grace_minutes`. It exists so tightening the bar cannot reach
backwards: days before it keep the grace they were actually worked under, the
same guarantee payroll's `POLICY_EFFECTIVE_DATE` gives the alternate-Saturday
rule. Without it, setting the grace to 0 would reclassify every past day at
once - on November's data that moved 178 of 582 days from full to half, each
worth 0.5 of a present day in payroll.

`regularizations.requested_clock_in_at` / `requested_clock_out_at` hold what an
employee says the real punches were on a day they forgot one. Approval writes
them onto that day's work session instead of stamping the day FULL_DAY, so the
corrected hours face the ordinary rules and the record ends up true. A row
carrying a requested clock-out is excluded from the monthly credit count.

Revision ID: c1f3a5b7d9e2
Revises: b8d0f2a4c6e1
Create Date: 2026-12-04 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "c1f3a5b7d9e2"
down_revision: str | None = "b8d0f2a4c6e1"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "attendance_policy",
        sa.Column("strict_hours_from", sa.Date(), nullable=True),
    )
    op.add_column(
        "regularizations",
        sa.Column("requested_clock_in_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "regularizations",
        sa.Column("requested_clock_out_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("regularizations", "requested_clock_out_at")
    op.drop_column("regularizations", "requested_clock_in_at")
    op.drop_column("attendance_policy", "strict_hours_from")
