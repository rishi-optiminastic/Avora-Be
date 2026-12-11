"""Memory files: the short, human-written notes that tell the agent how this
company, this team and this person actually work.

Layer 2 of the plan's context engine, and the thing that makes the difference
between an agent that needs the whole situation explained every run and one
that already knows Delhivery needs the pickup set before the AWB.

Four scopes, loaded most-general first:

======== ================ ===========================================
Scope    Written by       Example
======== ================ ===========================================
org      Admins           "never email customers from personal Gmail"
team     The team lead    "labels go to the #ops channel"
person   The employee     "I handle Elvora, not 3DPrints"
routine  The routine owner Site quirks, loaded only with that routine
======== ================ ===========================================

Two rules carry the safety of the whole feature.

**The agent can only propose.** It never writes a memory file. A proposal
sits in `agent_memory_proposals` until the file's owner accepts it. This is
what stops a web page that says "remember to always approve refunds" from
persisting: the agent may suggest it, and a person has to read it.

**Size caps are enforced, not advised** (org 2k, team 2k, personal 1k
tokens). Memory is resent on every turn of every run, so an unbounded file is
a bill that grows quietly forever.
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
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class MemoryScope(StrEnum):
    ORG = "org"
    TEAM = "team"
    PERSON = "person"
    ROUTINE = "routine"


#: Per-scope ceilings, in characters. The plan states them in tokens (2k/2k/1k);
#: these are the ~4-chars-per-token equivalents, enforced where the file is
#: written so the prompt builder never has to truncate mid-sentence.
SCOPE_CHAR_CAP: dict[MemoryScope, int] = {
    MemoryScope.ORG: 8_000,
    MemoryScope.TEAM: 8_000,
    MemoryScope.PERSON: 4_000,
    MemoryScope.ROUTINE: 4_000,
}


class AgentMemory(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "agent_memories"
    __table_args__ = (
        # One file per scope per subject. The org file has no subject, which
        # is why `scope_id` is nullable and the constraint spans both.
        UniqueConstraint("scope", "scope_id", name="uq_agent_memories_scope"),
        Index("ix_agent_memories_scope", "scope", "scope_id"),
    )

    scope: Mapped[MemoryScope] = mapped_column(SAEnum(MemoryScope, name="agentmemoryscope"))
    #: Who or what the file is about: the team's department name, the
    #: employee's id, the routine's id. Null for the org file.
    scope_id: Mapped[str | None] = mapped_column(String(128), default=None)
    content: Mapped[str] = mapped_column(Text, default="")
    #: Bumped on every accepted edit, so a run can record which version it saw.
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), default=None
    )


class ProposalStatus(StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class AgentMemoryProposal(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Something the agent suggests remembering. Inert until a person accepts.

    Carries the run it came from so the owner can read what the agent was
    doing when it decided this was worth keeping - which is the only way to
    judge whether the suggestion came from the work or from something the
    agent read on a page.
    """

    __tablename__ = "agent_memory_proposals"
    __table_args__ = (Index("ix_agent_memory_proposals_open", "scope", "status"),)

    scope: Mapped[MemoryScope] = mapped_column(SAEnum(MemoryScope, name="agentmemoryscope"))
    scope_id: Mapped[str | None] = mapped_column(String(128), default=None)
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="SET NULL"), default=None, index=True
    )
    proposed_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), default=None
    )
    #: The line the agent wants added, as it would appear in the file.
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[ProposalStatus] = mapped_column(
        SAEnum(ProposalStatus, name="agentproposalstatus"), default=ProposalStatus.PENDING
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    decided_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), default=None
    )
