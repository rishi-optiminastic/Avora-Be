"""Starting the routines that run on a clock.

Called by the agent worker once per workspace per tick. It only ever QUEUES
a run; the worker's ordinary claim loop drives it, so a scheduled run is
exactly the run somebody would have started by hand - same policy, same
caps, same trail.

It runs as the routine's owner. Not as whoever set the time and not as a
service account: the connections it uses are that person's, and the run
history it lands in is theirs.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_schedule import due_on
from app.models.agent_routine import AgentRoutine
from app.repositories.agent_routine import AgentRoutineRepository
from app.repositories.agent_run import AgentRunRepository
from app.services.agent_loop_service import new_run

logger = logging.getLogger(__name__)


def prompt_for(routine: AgentRoutine) -> str:
    """What the agent is asked to do when the clock starts the routine."""
    return f'Run the routine "{routine.name}".\n\n{routine.steps}'.strip()


async def enqueue_due(session: AsyncSession, now: datetime | None = None) -> int:
    """Queue every routine that is due. Returns how many were queued.

    The date is stamped on the routine in the same transaction as the run is
    added, so two workers looking at the same minute cannot both queue it -
    and the idempotency key says the same thing a second way.
    """
    routines = AgentRoutineRepository(session)
    runs = AgentRunRepository(session)
    queued = 0
    for routine in await routines.scheduled():
        if routine.owner_id is None:
            continue
        day = due_on(
            schedule_time=routine.schedule_time,
            days=list(routine.schedule_days or []),
            timezone=routine.schedule_timezone,
            last_fired=routine.last_scheduled_on,
            now=now,
        )
        if day is None:
            continue
        key = f"routine:{routine.id}:{day.isoformat()}"
        routine.last_scheduled_on = day
        if await runs.by_idempotency_key(key) is not None:
            continue
        run = runs.add(
            new_run(
                employee_id=routine.owner_id,
                prompt=prompt_for(routine),
                task_id=None,
                idempotency_key=key,
            )
        )
        run.routine_id = routine.id
        run.routine_version = routine.version
        queued += 1
    await session.flush()
    if queued:
        logger.info("queued %d scheduled routine run(s)", queued)
    return queued
