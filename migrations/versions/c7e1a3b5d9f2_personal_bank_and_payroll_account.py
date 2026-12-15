"""Personal bank account from Circle, and which account payroll pays into.

Revision ID: c7e1a3b5d9f2
Revises: 9ee619150e27
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "c7e1a3b5d9f2"
down_revision: str | None = "9ee619150e27"
branch_labels: str | None = None
depends_on: str | None = None

_COLUMNS = (
    "personal_bank_name",
    "personal_account_number_encrypted",
    "personal_ifsc_code",
    "personal_synced_at",
    "salary_account_created",
    "payroll_account",
)


def upgrade() -> None:
    # All nullable and additive: every existing record keeps paying into the
    # salary account it already has (a null choice means "automatic").
    op.add_column("compensations", sa.Column("personal_bank_name", sa.String(128), nullable=True))
    op.add_column(
        "compensations",
        sa.Column("personal_account_number_encrypted", sa.String(512), nullable=True),
    )
    op.add_column("compensations", sa.Column("personal_ifsc_code", sa.String(16), nullable=True))
    op.add_column(
        "compensations",
        sa.Column("personal_synced_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("compensations", sa.Column("salary_account_created", sa.Boolean(), nullable=True))
    op.add_column("compensations", sa.Column("payroll_account", sa.String(16), nullable=True))


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        op.drop_column("compensations", name)
