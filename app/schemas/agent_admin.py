"""The admin screen for assistant spending and limits."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class AgentAdminSettings(BaseModel):
    enabled: bool
    max_run_cost_usd: float = Field(gt=0, le=50)
    monthly_employee_cost_usd: float = Field(gt=0, le=1000)
    max_steps: int = Field(ge=5, le=200)


class AgentPersonUsage(BaseModel):
    employee_id: uuid.UUID
    name: str
    department: str | None
    runs: int
    chats: int
    spent_usd: float
    cap_usd: float
    #: True when an admin set this person's cap, False when it is the default.
    custom_cap: bool
    enabled: bool
    last_used_at: datetime | None


class AgentDaySpend(BaseModel):
    date: str
    cost_usd: float


class AgentUsageOverview(BaseModel):
    month: str
    settings: AgentAdminSettings
    total_usd: float
    runs: int
    chats: int
    #: People who used it at all this month.
    active_people: int
    by_day: list[AgentDaySpend]
    people: list[AgentPersonUsage]


class AgentUserLimitWrite(BaseModel):
    enabled: bool = True
    #: None puts the person back on the workspace default.
    monthly_cost_usd: float | None = Field(default=None, gt=0, le=1000)
