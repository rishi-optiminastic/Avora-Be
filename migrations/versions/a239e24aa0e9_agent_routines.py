"""Routines: a working flow anyone on the team can run.

Two tables. `agent_routines` is the flow as a person wrote it, versioned so
a run pins what it followed; `agent_routine_scripts` is the same flow as the
browser actually performed it, which is what lets a mature routine replay
with no model calls at all.

Additive and empty. Enum type names are prefixed and pinned explicitly: this
database is schema-per-workspace, and an implicitly-named type lands in
whichever schema is first on the search_path.

Revision ID: a239e24aa0e9
Revises: 2862303d3ed4
Create Date: 2026-12-10 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "a239e24aa0e9"
down_revision: str | None = "2862303d3ed4"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    routine_status = sa.Enum("DRAFT", "PUBLISHED", "PAUSED", name="agentroutinestatus")
    script_status = sa.Enum("CANDIDATE", "ACTIVE", "BROKEN", name="agentscriptstatus")

    op.create_table(
        "agent_routines",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("family_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("status", routine_status, nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("employees.id", ondelete="SET NULL")),
        sa.Column("steps", sa.Text(), nullable=False),
        # Empty means nowhere, which is the right default for "where may this
        # agent go": the policy engine denies every page action without it.
        sa.Column("allowed_domains", sa.JSON(), nullable=False),
        sa.Column("confirm_steps", sa.JSON(), nullable=False),
        sa.Column("pre_approved_steps", sa.JSON(), nullable=False),
        sa.Column("allows_download", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("notes", sa.Text()),
        sa.Column(
            "approved_by_owner_id", sa.Uuid(), sa.ForeignKey("employees.id", ondelete="SET NULL")
        ),
        sa.Column(
            "approved_by_admin_id", sa.Uuid(), sa.ForeignKey("employees.id", ondelete="SET NULL")
        ),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("family_id", "version", name="uq_agent_routines_version"),
    )
    op.create_index("ix_agent_routines_family_id", "agent_routines", ["family_id"])
    op.create_index("ix_agent_routines_owner_id", "agent_routines", ["owner_id"])
    op.create_index("ix_agent_routines_live", "agent_routines", ["status", "name"])

    op.create_table(
        "agent_routine_scripts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "routine_id",
            sa.Uuid(),
            sa.ForeignKey("agent_routines.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("steps", sa.JSON(), nullable=False),
        sa.Column("status", script_status, nullable=False),
        sa.Column("success_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "recorded_from_run_id", sa.Uuid(), sa.ForeignKey("agent_runs.id", ondelete="SET NULL")
        ),
        sa.Column("broken_reason", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_agent_routine_scripts_routine_id", "agent_routine_scripts", ["routine_id"])
    op.create_index(
        "ix_agent_routine_scripts_live", "agent_routine_scripts", ["routine_id", "status"]
    )

    # The run records which routine AND which version it followed, so a
    # routine edited next month does not rewrite what last week's run did.
    op.add_column("agent_runs", sa.Column("routine_id", sa.Uuid(), nullable=True))
    op.add_column("agent_runs", sa.Column("routine_version", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_agent_runs_routine",
        "agent_runs",
        "agent_routines",
        ["routine_id"],
        ["id"],
        ondelete="SET NULL",
    )
    # Whether this run was replayed from a script - the number the cost
    # section lives or dies by.
    op.add_column(
        "agent_runs",
        sa.Column("replayed", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_constraint("fk_agent_runs_routine", "agent_runs", type_="foreignkey")
    op.drop_column("agent_runs", "replayed")
    op.drop_column("agent_runs", "routine_version")
    op.drop_column("agent_runs", "routine_id")
    op.drop_table("agent_routine_scripts")
    op.drop_table("agent_routines")
    for name in ("agentscriptstatus", "agentroutinestatus"):
        sa.Enum(name=name).drop(op.get_bind(), checkfirst=True)
