"""Whether a person may spend more on the assistant right now.

One check, used by chat, by runs and by the loop between turns, so the cap
an admin sets on the usage screen means the same thing everywhere.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.models.agent_run import AgentSettings
from app.repositories.agent_usage import AgentUsageRepository

#: Claude Haiku's list price per million tokens. Only an ESTIMATE, used when
#: the provider does not report what it actually billed.
INPUT_PER_MTOK = 1.0
OUTPUT_PER_MTOK = 5.0
CACHED_PER_MTOK = 0.1


def estimate_cost(input_tokens: int, output_tokens: int, cached_tokens: int = 0) -> float:
    fresh = max(0, input_tokens - cached_tokens)
    return (
        fresh * INPUT_PER_MTOK + cached_tokens * CACHED_PER_MTOK + output_tokens * OUTPUT_PER_MTOK
    ) / 1_000_000


def reported_cost(usage: object) -> float | None:
    """What the provider says it billed, when it says. OpenRouter reports this
    as `usage.cost` once usage accounting is requested."""
    if isinstance(usage, dict):
        cost = usage.get("cost")
        if isinstance(cost, int | float) and cost >= 0:
            return float(cost)
    return None


def month_start(now: datetime | None = None) -> datetime:
    moment = now or datetime.now(UTC)
    return moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


class AgentBudget:
    def __init__(self, usage: AgentUsageRepository) -> None:
        self._usage = usage

    async def cap_for(self, employee_id: uuid.UUID, settings: AgentSettings) -> float:
        """This person's monthly cap: their own if an admin set one, else the
        workspace default."""
        limit = await self._usage.limit_for(employee_id)
        if limit is not None and limit.monthly_cost_usd is not None:
            return float(limit.monthly_cost_usd)
        return float(settings.monthly_employee_cost_usd)

    async def refusal(self, employee_id: uuid.UUID, settings: AgentSettings) -> str | None:
        """Why this person may not spend more right now, or None if they may."""
        limit = await self._usage.limit_for(employee_id)
        if limit is not None and not limit.enabled:
            return "The assistant is switched off for you. Ask an admin to turn it on."
        spent = await self._usage.spent(employee_id, since=month_start())
        if spent >= await self.cap_for(employee_id, settings):
            return "You have used this month's assistant budget. It resets on the 1st."
        return None
