"""Agent runs: one task attempt, for one employee, and its trail.

The browser-agent plan's data model, built to its shape. Four tables here;
routines, memories, recommendations and the rest arrive with the phases that
need them.

* `agent_runs` - one per attempt. Carries the saved conversation, so a run
  that pauses for an approval resumes from the database rather than from a
  process that may not exist any more.
* `agent_steps` - append-only. Every tool call, what the policy engine said
  about it, and what came back. This is the record a routine owner debugs a
  failed run from, and the one an auditor reads.
* `agent_approvals` - one per pause. Bound to an exact action by hash.
* `agent_settings` - the switches an admin holds: the org kill switch, who is
  enabled, and what a month may cost.

Two things are deliberate.

**The saved conversation is encrypted at rest.** It is the employee's own
words plus whatever the agent read on their screen, which is the most
sensitive column the agent writes. Stored through the same Fernet helper as
Env Sync, so a database dump is not a transcript.

**Steps and approvals are never updated in place**, except for an approval's
one decision. A trail that can be rewritten is not a trail.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class RunStatus(StrEnum):
    """Every state a run can be in, from the plan.

    `waiting_browser` and `expired` exist here although nothing reaches them
    yet: the loop that would set them is the extension's, and leaving them out
    would mean a migration to add an enum member later - the exact change that
    is awkward in a schema-per-workspace database.
    """

    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_INPUT = "waiting_input"
    WAITING_BROWSER = "waiting_browser"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    #: Died after an irreversible action but before saving its result. Never
    #: retried blindly - a person checks what actually happened.
    NEEDS_REVIEW = "needs_review"
    EXPIRED = "expired"


#: Runs that are over. Nothing claims or resumes one of these.
TERMINAL_STATUSES = frozenset(
    {
        RunStatus.SUCCEEDED,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
        RunStatus.NEEDS_REVIEW,
        RunStatus.EXPIRED,
    }
)


class ApprovalDecision(StrEnum):
    PENDING = "pending"
    GRANTED = "granted"
    DECLINED = "declined"
    #: Nobody answered in time, or the page changed and voided the binding.
    EXPIRED = "expired"


class AgentRun(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        # The worker's claim query: oldest queued run first.
        Index("ix_agent_runs_claimable", "status", "created_at"),
        Index("ix_agent_runs_owner_recent", "employee_id", "created_at"),
        # Two clicks on "Run with agent" are one run, not two attempts at the
        # same irreversible work.
        UniqueConstraint("idempotency_key", name="uq_agent_runs_idempotency"),
    )

    employee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"), index=True
    )
    #: The task this run is for, when it was started from one.
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL"), default=None, index=True
    )
    #: What the employee asked for.
    prompt: Mapped[str] = mapped_column(Text)
    # The Postgres type name is pinned and prefixed: this database is
    # schema-per-workspace and already has an `approvaldecision` from another
    # feature, so an implicitly-named type collides on the second migration.
    status: Mapped[RunStatus] = mapped_column(
        SAEnum(RunStatus, name="agentrunstatus"), default=RunStatus.QUEUED, index=True
    )
    #: The conversation so far, Fernet-encrypted JSON. Written at every pause
    #: so resuming never depends on a process still being alive.
    messages_encrypted: Mapped[str | None] = mapped_column(Text, default=None)

    step_count: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    #: USD. Numeric, not float: this is money and it is summed per employee.
    cost_usd: Mapped[float] = mapped_column(Numeric(12, 6), default=0)

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    #: Why it stopped, in the words the employee sees. Never a stack trace.
    failure_reason: Mapped[str | None] = mapped_column(Text, default=None)
    #: The final report, when it finished.
    report: Mapped[str | None] = mapped_column(Text, default=None)

    idempotency_key: Mapped[str | None] = mapped_column(String(128), default=None)
    #: Which routine this run followed, and which VERSION of it. The version
    #: is pinned because a routine edited next month must not rewrite what
    #: last week's run is recorded as having done.
    routine_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("agent_routines.id", ondelete="SET NULL"), default=None
    )
    routine_version: Mapped[int | None] = mapped_column(Integer, default=None)
    #: Whether this run replayed a saved script instead of calling the model.
    #: The plan's headline cost number is the share of runs where this is true.
    replayed: Mapped[bool] = mapped_column(default=False)


class AgentStep(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One tool call. Append-only."""

    __tablename__ = "agent_steps"
    __table_args__ = (
        UniqueConstraint("run_id", "number", name="uq_agent_steps_run_number"),
        Index("ix_agent_steps_run_order", "run_id", "number"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True
    )
    number: Mapped[int] = mapped_column(Integer)
    tool: Mapped[str] = mapped_column(String(64))
    #: The call's arguments as JSON text, with anything secret removed before
    #: it is written (CLAUDE.md 5.6 - never log a token).
    arguments_redacted: Mapped[str] = mapped_column(Text)
    #: What the policy engine said, and why. Stored rather than recomputed:
    #: the rules will change, and the trail has to say what was decided THEN.
    verdict: Mapped[str] = mapped_column(String(16))
    policy_class: Mapped[str] = mapped_column(String(16))
    policy_reason: Mapped[str] = mapped_column(Text)
    #: What the model said it was doing, in its own words, before the call.
    #: Without this a failed run is guesswork: the trail shows four clicks and
    #: nothing about why the third one was supposed to help.
    intent: Mapped[str | None] = mapped_column(Text, default=None)
    #: A short summary of the result, not the whole page.
    result_summary: Mapped[str | None] = mapped_column(Text, default=None)
    #: How much of the window this call's result ate, and whether it had to be
    #: cut. One greedy tool quietly crowding out the conversation is the
    #: commonest reason a long run starts behaving worse at step 20, and it is
    #: invisible unless it is measured per call.
    result_tokens: Mapped[int] = mapped_column(Integer, default=0)
    truncated: Mapped[bool] = mapped_column(default=False)
    #: Whether the post-condition check passed after a write. Null for reads
    #: and for anything with nothing to verify.
    verified: Mapped[bool | None] = mapped_column(default=None)
    #: Both wait for the extension.
    page_url: Mapped[str | None] = mapped_column(Text, default=None)
    screenshot_key: Mapped[str | None] = mapped_column(String(512), default=None)


class AgentApproval(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One pause for a human. The decision column is the only field that moves."""

    __tablename__ = "agent_approvals"
    __table_args__ = (Index("ix_agent_approvals_run", "run_id", "decision"),)

    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True
    )
    step_number: Mapped[int] = mapped_column(Integer)
    tool: Mapped[str] = mapped_column(String(64))
    arguments_redacted: Mapped[str] = mapped_column(Text)
    #: What the employee is being asked to allow, in one line.
    summary: Mapped[str] = mapped_column(Text)
    #: Binds the grant to this exact action: tool, arguments, page, screenshot.
    #: Re-checked when the decision comes back.
    action_hash: Mapped[str] = mapped_column(String(64), index=True)
    page_url: Mapped[str | None] = mapped_column(Text, default=None)
    screenshot_key: Mapped[str | None] = mapped_column(String(512), default=None)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decision: Mapped[ApprovalDecision] = mapped_column(
        SAEnum(ApprovalDecision, name="agentapprovaldecision"), default=ApprovalDecision.PENDING
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    decided_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), default=None
    )


class AgentSettings(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The admin switches. One row per workspace, like the other policy tables."""

    __tablename__ = "agent_settings"

    #: The org kill switch, checked before every model call. Off by default:
    #: an agent that can change data should not arrive switched on.
    enabled: Mapped[bool] = mapped_column(default=False)
    #: Per-run ceilings from the plan.
    max_steps: Mapped[int] = mapped_column(Integer, default=60)
    max_wall_clock_seconds: Mapped[int] = mapped_column(Integer, default=20 * 60)
    max_run_cost_usd: Mapped[float] = mapped_column(Numeric(10, 4), default=1.0)
    #: What one employee may spend in a month, across every run.
    monthly_employee_cost_usd: Mapped[float] = mapped_column(Numeric(10, 2), default=25.0)
    #: An approval nobody answers in this long stops being valid.
    approval_expiry_minutes: Mapped[int] = mapped_column(Integer, default=30)
    #: The hard ceiling on one tool result. A tool that returns the whole DOM
    #: does not just cost money - it crowds out fourteen turns of reasoning,
    #: which is how a run that was working stops working.
    max_result_tokens: Mapped[int] = mapped_column(Integer, default=2_000)
