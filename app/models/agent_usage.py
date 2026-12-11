"""What the assistant costs, and who may spend how much.

A run already carries its own cost on `agent_runs`. Chat replies have no run,
so each one is recorded here; together the two are everything the assistant
spent, which is what a monthly cap has to be measured against - a cap that
only counted jobs would let a person chat past it without limit.
"""

from __future__ import annotations

import uuid

from sqlalchemy import ForeignKey, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class AgentUsage(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One chat reply's cost. Never its content."""

    __tablename__ = "agent_usage"

    employee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16), default="chat")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Numeric(10, 6), default=0)


class AgentUserLimit(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One person's override of the workspace defaults.

    No row means "use the defaults". `monthly_cost_usd` None means the same,
    for the cap alone, so an admin can switch somebody off without also
    having to pick a number.
    """

    __tablename__ = "agent_user_limits"

    employee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"), unique=True, index=True
    )
    enabled: Mapped[bool] = mapped_column(default=True)
    monthly_cost_usd: Mapped[float | None] = mapped_column(Numeric(10, 2), default=None)
