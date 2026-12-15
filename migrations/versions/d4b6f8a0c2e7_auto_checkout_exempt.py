"""Per-person switch to leave someone out of auto-checkout.

Revision ID: d4b6f8a0c2e7
Revises: c7e1a3b5d9f2
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "d4b6f8a0c2e7"
down_revision: str | None = "c7e1a3b5d9f2"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    # Everyone stays in auto-checkout, exactly as today, until HR says otherwise.
    op.add_column(
        "employees",
        sa.Column("auto_checkout_exempt", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("employees", "auto_checkout_exempt")
