"""The browser extensions enrolled to run agent work.

One row per Chrome install, per employee. Separate from `devices` (the Go
activity agent) on purpose: these hold a far more dangerous capability -
`debugger` access to a browser carrying the employee's live sessions - and
mixing them would mean one revocation screen governing two very different
kinds of trust.

Everything about this follows the plan's hostile-machine assumption
(CLAUDE.md 5.1, 5.4): the token is stored only as a hash, every message is
HMAC-signed, the sequence is monotonic so a replay is rejected, and
revoking a row ends its socket immediately.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class AgentDevice(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "agent_devices"
    __table_args__ = (Index("ix_agent_devices_owner_live", "employee_id", "is_revoked"),)

    employee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"), index=True
    )
    #: What the person calls it - "work laptop". Theirs to set; never trusted
    #: for anything.
    label: Mapped[str] = mapped_column(String(120), default="Chrome")
    #: The extension's own install id, so re-enrolling the same browser
    #: replaces its row instead of accumulating one per sign-in.
    install_id: Mapped[str] = mapped_column(String(128), index=True)
    #: SHA-256 with the server pepper. The raw token is shown once, at
    #: enrolment, and never stored or logged.
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    #: The highest sequence number seen. A message at or below it is a replay
    #: and is dropped - the same rule as the activity agent's ingest.
    last_sequence: Mapped[int] = mapped_column(Integer, default=0)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    is_revoked: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
