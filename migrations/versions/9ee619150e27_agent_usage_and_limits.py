"""Assistant spending: chat usage records and per-person limits.

Revision ID: 9ee619150e27
Revises: 9fdebfd4bf25
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "9ee619150e27"
down_revision: str | None = "9fdebfd4bf25"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "agent_usage",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "employee_id",
            sa.Uuid(),
            sa.ForeignKey("employees.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(16), nullable=False, server_default="chat"),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Numeric(10, 6), nullable=False, server_default="0"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_agent_usage_employee_id", "agent_usage", ["employee_id"])
    op.create_index("ix_agent_usage_created_at", "agent_usage", ["created_at"])
    op.create_table(
        "agent_user_limits",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "employee_id",
            sa.Uuid(),
            sa.ForeignKey("employees.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("monthly_cost_usd", sa.Numeric(10, 2), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_agent_user_limits_employee_id", "agent_user_limits", ["employee_id"])


def downgrade() -> None:
    op.drop_table("agent_user_limits")
    op.drop_index("ix_agent_usage_created_at", table_name="agent_usage")
    op.drop_index("ix_agent_usage_employee_id", table_name="agent_usage")
    op.drop_table("agent_usage")
