"""Routines on a clock: a daily time, weekdays, and the last date fired.

Revision ID: 9fdebfd4bf25
Revises: a239e24aa0e9
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "9fdebfd4bf25"
down_revision: str | None = "a239e24aa0e9"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column("agent_routines", sa.Column("schedule_time", sa.String(5), nullable=True))
    op.add_column(
        "agent_routines",
        sa.Column("schedule_days", sa.JSON(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "agent_routines",
        sa.Column(
            "schedule_timezone", sa.String(64), nullable=False, server_default="Asia/Kolkata"
        ),
    )
    op.add_column("agent_routines", sa.Column("last_scheduled_on", sa.Date(), nullable=True))


def downgrade() -> None:
    for column in ("last_scheduled_on", "schedule_timezone", "schedule_days", "schedule_time"):
        op.drop_column("agent_routines", column)
