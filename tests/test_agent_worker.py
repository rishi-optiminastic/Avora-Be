"""The agent worker: claiming, scoping, and surviving a bad run.

The behaviour worth pinning is mostly about what the OTHER schedulers get
wrong. Not one of them iterates workspaces - they open a plain session, take
whatever `search_path` points at, and silently serve `public`. On 10 Dec 2026
that meant Alt Opti's twelve people had never had a single scheduled email.

A worker that can take irreversible actions must not inherit that, so the
first test here is the one that would have caught it.
"""

from __future__ import annotations

import inspect

from sqlalchemy.ext.asyncio import AsyncSession
from worker import agent_worker

from app.models.agent_run import RunStatus
from app.repositories.agent_run import AgentRunRepository
from app.services.agent_loop_service import new_run
from tests.conftest import _Seed


# --------------------------------------------------------------------------- #
# The bug every other scheduler has
# --------------------------------------------------------------------------- #
def test_the_tick_walks_every_workspace_not_just_public() -> None:
    """Read as source rather than run, because the alternative needs a real
    multi-schema Postgres and the thing being asserted is structural: the
    tick must ask which workspaces exist, and must include `public` among
    them. A tick that opens one session and works is the bug."""
    source = inspect.getsource(agent_worker._tick)
    assert "list_workspace_schemas" in source
    assert "use_schema" in source
    # `public` is a workspace too - the original one - and leaving it out is
    # the exact mirror of the bug this guards.
    assert "[None, *schemas]" in source


def test_a_failed_workspace_does_not_stop_the_others() -> None:
    """One workspace with a broken row must not deny every other workspace
    its agent for the rest of the day."""
    source = inspect.getsource(agent_worker._tick)
    assert "rollback" in source and "continue" not in source.split("except")[0]


def test_only_a_bounded_number_of_runs_go_per_tick() -> None:
    """Each run spends real money against a shared monthly cap. A worker that
    drained a queue of forty in parallel would blow the cap before anybody
    saw the first result."""
    assert agent_worker.MAX_PER_TICK == 1


# --------------------------------------------------------------------------- #
# Claiming
# --------------------------------------------------------------------------- #
async def test_a_queued_run_is_claimed_exactly_once(db: AsyncSession, seed: _Seed) -> None:
    """`FOR UPDATE SKIP LOCKED`. Two workers polling at the same moment must
    take different rows, not both run the same irreversible work."""
    repo = AgentRunRepository(db)
    repo.add(new_run(employee_id=seed.report.id, prompt="go", task_id=None, idempotency_key="w1"))
    await repo.flush()

    first = await repo.claim_next()
    second = await repo.claim_next()

    assert first is not None and first.status is RunStatus.RUNNING
    assert second is None


async def test_a_run_whose_owner_left_is_cancelled_not_attempted(
    db: AsyncSession, seed: _Seed
) -> None:
    """Offboarded between queueing and running. Acting as a former employee
    is worse than not acting, and it is not a failure of the agent."""
    repo = AgentRunRepository(db)
    run = repo.add(
        new_run(employee_id=seed.report.id, prompt="go", task_id=None, idempotency_key="w2")
    )
    await repo.flush()
    seed.report.is_active = False
    await db.flush()

    handled = await agent_worker._drive_one(db)

    assert handled is True
    assert run.status is RunStatus.CANCELLED
    assert "no longer active" in (run.failure_reason or "")


async def test_an_empty_queue_is_not_work(db: AsyncSession) -> None:
    assert await agent_worker._drive_one(db) is False


# --------------------------------------------------------------------------- #
# Scope
# --------------------------------------------------------------------------- #
async def test_the_caller_is_rebuilt_from_the_database_not_the_run(
    db: AsyncSession, seed: _Seed
) -> None:
    """Role and grants are re-read at the moment the work happens, so someone
    whose access changed while their run sat in the queue gets the access
    they have NOW - not what they had when they asked."""
    repo = AgentRunRepository(db)
    run = repo.add(
        new_run(employee_id=seed.admin.id, prompt="go", task_id=None, idempotency_key="w3")
    )
    await repo.flush()

    caller = await agent_worker._employee_for(db, run)

    assert caller is not None
    assert caller.employee_id == seed.admin.id
    assert caller.is_admin


def test_the_worker_is_off_until_somebody_turns_it_on() -> None:
    """An agent that can change data should not start running because a
    container was deployed."""
    from app.core.config import Settings

    assert Settings.model_fields["agent_worker_enabled"].default is False
