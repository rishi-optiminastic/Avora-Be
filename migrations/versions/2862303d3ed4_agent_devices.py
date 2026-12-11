"""Agent devices: the browser extensions enrolled to run agent work.

Separate from `devices` (the Go activity agent) on purpose. These hold a far
more dangerous capability - `debugger` access to a browser carrying the
employee's live sessions - and one revocation screen governing both kinds of
trust would be a mistake.

Additive and empty, so it is safe to apply before the code that reads it.

Revision ID: 2862303d3ed4
Revises: e6b2d4f8a0c7
Create Date: 2026-12-10 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "2862303d3ed4"
down_revision: str | None = "e6b2d4f8a0c7"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "agent_devices",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "employee_id",
            sa.Uuid(),
            sa.ForeignKey("employees.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("label", sa.String(length=120), nullable=False, server_default="Chrome"),
        sa.Column("install_id", sa.String(length=128), nullable=False),
        # The raw token is shown once at enrolment and never stored.
        sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("last_sequence", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_seen_at", sa.DateTime(timezone=True)),
        sa.Column("is_revoked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_agent_devices_employee_id", "agent_devices", ["employee_id"])
    op.create_index("ix_agent_devices_install_id", "agent_devices", ["install_id"])
    op.create_index("ix_agent_devices_token_hash", "agent_devices", ["token_hash"], unique=True)
    op.create_index("ix_agent_devices_is_revoked", "agent_devices", ["is_revoked"])
    op.create_index("ix_agent_devices_owner_live", "agent_devices", ["employee_id", "is_revoked"])


def downgrade() -> None:
    op.drop_table("agent_devices")
