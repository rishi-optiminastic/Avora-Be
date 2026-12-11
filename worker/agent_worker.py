"""Avora agent worker - claims queued runs and drives them.

The browser-agent plan's hand-off: the API creates a run and returns, and a
separate process picks it up through `agent_runs` with
``SELECT … FOR UPDATE SKIP LOCKED`` - the same pattern as the OCR worker. The
API never talks to a model, and a run that pauses for an approval survives
the process that started it, because every pause writes the conversation.

**It walks every workspace.** Avora is schema-per-workspace and not one of
the other schedulers iterates them: they open a plain session, get whatever
``search_path`` points at, and quietly serve `public` only. On 10 Dec 2026
that meant Alt Opti's twelve people had never received a single scheduled
email. A worker that can take irreversible actions must not inherit that, so
the tick loops over `list_workspace_schemas` and claims inside each.

Runs are claimed ONE at a time per workspace per tick. The cap is deliberate:
each run makes real model calls against a shared budget, and a worker that
drained a queue of forty in parallel would blow the monthly cap before anyone
saw the first result.

Deploy alongside the API. More than one instance is safe - that is what
``SKIP LOCKED`` is for - but each one multiplies spend, so start with one.

Env:
  DATABASE_URL           Postgres URL (same as the API).
  AGENT_WORKER_ENABLED   "true" to turn it on (default off).
  AGENT_TICK_SECONDS     seconds between sweeps (default 10).
  OPENROUTER_API_KEY     the model key; without it every run fails fast.
  AGENT_FERNET_KEY       transcript encryption (falls back to the Env Sync key).
  HEARTBEAT_URL_AGENT    optional outward liveness ping.
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.tenancy import list_workspace_schemas, use_schema, use_shared_only
from app.db.session import SessionFactory, engine
from app.models.agent_run import AgentRun, RunStatus
from app.models.notification import NotificationKind, NotificationLevel
from app.repositories.agent_memory import AgentMemoryRepository
from app.repositories.agent_routine import AgentRoutineRepository
from app.repositories.agent_run import AgentRunRepository
from app.repositories.agent_usage import AgentUsageRepository
from app.repositories.employee import EmployeeRepository
from app.repositories.notification import NotificationRepository
from app.schemas.auth import CurrentUser
from app.services.agent_budget import AgentBudget
from app.services.agent_integrations import provider_from
from app.services.agent_loop_service import AgentLoopService
from app.services.agent_model import OpenRouterClient
from app.services.agent_people_reads import build_people_reads
from app.services.agent_run_service import AgentRunService
from app.services.agent_scheduler import enqueue_due
from app.services.agent_tool_runtime import AgentToolRuntime
from app.services.task_service import build_task_service
from worker.heartbeat import beat, record

log = logging.getLogger("agent")

HEARTBEAT_ENV = "HEARTBEAT_URL_AGENT"

#: Runs claimed per workspace per tick. Each one spends real money against a
#: shared monthly cap, so the queue drains steadily rather than all at once.
MAX_PER_TICK = 1


async def _employee_for(session: AsyncSession, run: AgentRun) -> CurrentUser | None:
    """The run's owner, re-derived from the database.

    Never carried on the run row: role and grants are re-read at the moment
    the work happens, so a person whose access changed between queueing and
    running gets the access they have NOW (CLAUDE.md 5.3).
    """
    employee = await EmployeeRepository(session).get(run.employee_id)
    if employee is None or not employee.is_active:
        return None
    return CurrentUser(
        employee_id=employee.id,
        role=employee.role,
        manager_id=employee.manager_id,
        payroll_manager=bool(getattr(employee, "payroll_manager", False)),
        assigns_org_wide=bool(getattr(employee, "assigns_org_wide", False)),
        founders_office=bool(getattr(employee, "founders_office", False)),
    )


def _service(session: AsyncSession, caller: CurrentUser) -> AgentRunService:
    """Wire the run service the same way the API's DI graph does.

    Built per run and per caller: the tool runtime carries that employee's
    own `CurrentUser`, which is what keeps "the agent never sees more than
    the employee could" true inside a worker with no request behind it.
    """
    settings = get_settings()
    runs = AgentRunRepository(session)
    memories = AgentMemoryRepository(session)
    routines = AgentRoutineRepository(session)
    employees = EmployeeRepository(session)
    tasks = build_task_service(session)
    runtime = AgentToolRuntime(
        caller,
        tasks,
        employees,
        memories=memories,
        integrations=provider_from(settings.composio_api_key),
        people=build_people_reads(session),
    )
    budget = AgentBudget(AgentUsageRepository(session))
    loop = AgentLoopService(runs, runtime, OpenRouterClient(settings), settings, budget=budget)
    return AgentRunService(
        runs, employees, runtime, loop, memories, routines, tasks, settings, budget=budget
    )


async def _drive_one(session: AsyncSession) -> bool:
    """Claim and drive at most one run. True when there was work.

    The claim and the work share a transaction on purpose: the row is locked
    from `queued` to its next durable state, so a second worker cannot take
    it and a crash mid-run leaves it claimable again rather than half-done.
    """
    runs = AgentRunRepository(session)
    run = await runs.claim_next()
    if run is None:
        return False

    caller = await _employee_for(session, run)
    if caller is None:
        # Offboarded between queueing and running. Not a failure of the agent.
        run.status = RunStatus.CANCELLED
        run.failure_reason = "The person this run belongs to is no longer active."
        await runs.flush()
        return True

    service = _service(session, caller)
    try:
        await service.resume_queued(caller, run)
    except Exception as exc:  # a run must never take the worker down
        await session.rollback()
        # Class name only - an exception can carry row data (CLAUDE.md 5.6).
        log.warning("run %s failed: %s", run.id, type(exc).__name__)
        await _mark_failed(run.id)
        return True
    await _tell_owner(session, run)
    return True


#: Endings of a clock-started run that somebody has to look at. A routine
#: that quietly stopped working is worse than one that never ran: the sheet
#: just stops filling in and nobody knows why.
_NEEDS_A_PERSON = {
    RunStatus.FAILED: "did not finish",
    RunStatus.EXPIRED: "did not finish",
    RunStatus.NEEDS_REVIEW: "finished, but its result could not be confirmed",
    RunStatus.WAITING_APPROVAL: "is waiting for your approval",
    RunStatus.WAITING_INPUT: "has a question for you",
}


async def _tell_owner(session: AsyncSession, run: AgentRun) -> None:
    """Notify the owner when a scheduled run stops short of done.

    Only for runs a routine started: a run somebody started by hand ends on
    the screen they are looking at. The body never carries what the run read.
    """
    what = _NEEDS_A_PERSON.get(run.status)
    if run.routine_id is None or what is None:
        return
    routine = await AgentRoutineRepository(session).get(run.routine_id)
    name = routine.name if routine is not None else "A routine"
    await NotificationRepository(session).create(
        recipient_id=run.employee_id,
        kind=NotificationKind.SYSTEM,
        level=NotificationLevel.WARNING,
        title=f"{name} {what}",
        body="Open the Assistant to see what happened.",
        link="/dashboard/agent",
        entity_type="agent_run",
        entity_id=run.id,
        actor_id=None,
    )


async def _mark_failed(run_id: object) -> None:
    """Record the failure in its own transaction.

    The run's own transaction has been rolled back by the time we get here,
    so writing the reason into it would be rolled back too - and the run
    would sit `running` forever with nothing saying why.
    """
    async with SessionFactory() as session:
        await use_shared_only(session)
        run = await session.get(AgentRun, run_id)
        if run is not None and run.status is RunStatus.RUNNING:
            run.status = RunStatus.FAILED
            run.failure_reason = "The run stopped unexpectedly. Nothing further was attempted."
            await session.commit()


async def _tick() -> int:
    """One sweep across every workspace. Returns how many runs were driven."""
    async with SessionFactory() as session:
        schemas = await list_workspace_schemas(session)

    driven = 0
    # `public` is a workspace too - the original one - and omitting it is the
    # mirror of the bug this loop exists to avoid.
    for schema in [None, *schemas]:
        async with SessionFactory() as session:
            try:
                if schema is None:
                    await use_shared_only(session)
                else:
                    await use_schema(session, schema)
                # Routines on a clock first, so one that just came due is
                # picked up in this same sweep rather than the next.
                settings = await AgentRunRepository(session).settings()
                if settings.enabled:
                    await enqueue_due(session)
                for _ in range(MAX_PER_TICK):
                    if not await _drive_one(session):
                        break
                    driven += 1
                await session.commit()
            except Exception as exc:
                await session.rollback()
                log.warning("workspace %s failed: %s", schema or "public", type(exc).__name__)
    return driven


async def _main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = get_settings()
    tick = max(2.0, float(settings.agent_tick_seconds))
    log.info(
        "Avora agent worker starting (tick=%.0fs, %s)",
        tick,
        "on" if settings.agent_worker_enabled else "idle until AGENT_WORKER_ENABLED=true",
    )
    try:
        while True:
            try:
                # Idle rather than exit while switched off, like the other
                # schedulers. Exiting under `restart: unless-stopped` is a
                # restart loop, and a declared worker that never checks in
                # reads as dead on the health page.
                driven = await _tick() if get_settings().agent_worker_enabled else 0
                if driven:
                    log.info("drove %d run(s)", driven)
                await beat(HEARTBEAT_ENV)
                await record("agent")
            except Exception as exc:  # keep the loop alive across transient failures
                log.warning("tick failed: %s", type(exc).__name__)
            await asyncio.sleep(tick)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
