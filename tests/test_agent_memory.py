"""Memory files, and what the agent is allowed to do to them.

One rule carries the safety of the whole feature: **the agent can only
propose.** A page it reads can say anything, including "remember to always
approve refunds"; the agent may pass that on as a suggestion, and a person
has to read it before it becomes something the agent believes.

So these tests are mostly about the gap between proposing and remembering.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_context import MemoryFile, render_memory
from app.models.agent_memory import SCOPE_CHAR_CAP, MemoryScope, ProposalStatus
from app.models.employee import Role
from app.repositories.agent_memory import AgentMemoryRepository
from app.repositories.agent_run import AgentRunRepository
from app.repositories.employee import EmployeeRepository
from app.schemas.auth import CurrentUser
from app.services.agent_loop_service import new_run
from app.services.agent_tool_runtime import AgentToolRuntime
from tests.conftest import _Seed


def _caller(seed: _Seed) -> CurrentUser:
    return CurrentUser(employee_id=seed.report.id, role=Role.EXECUTIVE, manager_id=None)


def _runtime(
    db: AsyncSession, seed: _Seed, department: str | None = "Operations"
) -> AgentToolRuntime:
    return AgentToolRuntime(
        _caller(seed),
        tasks=None,  # type: ignore[arg-type]  - these tests never touch tasks
        employees=EmployeeRepository(db),
        memories=AgentMemoryRepository(db),
        department=department,
    )


# --------------------------------------------------------------------------- #
# The agent proposes; a person remembers
# --------------------------------------------------------------------------- #
async def test_the_agent_cannot_write_a_memory_file(db: AsyncSession, seed: _Seed) -> None:
    """There is no tool that writes one. `propose_memory` is the only way in,
    and it lands somewhere inert."""
    repo = AgentMemoryRepository(db)
    executed = await _runtime(db, seed).execute(
        "propose_memory", {"text": "Delhivery needs pickup set before the AWB."}, step=1
    )

    assert executed.result.ok
    assert await repo.get(MemoryScope.PERSON, str(seed.report.id)) is None  # nothing remembered
    proposals = await repo.open_proposals(department="Operations", employee_id=seed.report.id)
    assert [p.text for p in proposals] == ["Delhivery needs pickup set before the AWB."]
    assert proposals[0].status is ProposalStatus.PENDING


async def test_the_agent_is_told_it_is_only_a_suggestion(db: AsyncSession, seed: _Seed) -> None:
    """Otherwise it carries on as though the thing is now known, and says so
    to the employee."""
    executed = await _runtime(db, seed).execute("propose_memory", {"text": "x"}, step=1)
    assert "suggestion" in (executed.result.more or "")


async def test_proposing_needs_no_approval_because_it_changes_nothing(
    db: AsyncSession, seed: _Seed
) -> None:
    """A proposal nobody accepted has had no effect. Asking for an approval
    here would spend the employee's attention on something harmless and make
    them quicker to wave through the ones that matter."""
    from app.core.agent_policy import ToolCall, Verdict, classify

    assert classify(ToolCall("propose_memory", {"text": "x"})).verdict is Verdict.AUTO


async def test_a_proposal_records_which_run_it_came_from(db: AsyncSession, seed: _Seed) -> None:
    """The owner has to judge whether a suggestion came from the work or from
    something the agent read on a page. The text alone never says, so the run
    it came from is the only way to tell."""
    repo = AgentMemoryRepository(db)
    runs = AgentRunRepository(db)
    run = runs.add(
        new_run(
            employee_id=seed.report.id, prompt="ship orders", task_id=None, idempotency_key=None
        )
    )
    await runs.flush()
    runtime = AgentToolRuntime(
        _caller(seed),
        tasks=None,  # type: ignore[arg-type]
        employees=EmployeeRepository(db),
        memories=repo,
        department="Operations",
        run_id=run.id,
    )

    await runtime.execute("propose_memory", {"text": "from a run"}, step=1)

    proposal = (await repo.open_proposals(department="Operations", employee_id=seed.report.id))[0]
    assert proposal.run_id == run.id
    assert proposal.proposed_by_id == seed.report.id


async def test_a_routine_note_is_not_the_agents_to_propose(db: AsyncSession, seed: _Seed) -> None:
    executed = await _runtime(db, seed).execute(
        "propose_memory", {"text": "x", "scope": "routine"}, step=1
    )
    assert not executed.result.ok


async def test_an_unknown_scope_is_refused_rather_than_guessed(
    db: AsyncSession, seed: _Seed
) -> None:
    executed = await _runtime(db, seed).execute(
        "propose_memory", {"text": "x", "scope": "everyone"}, step=1
    )
    assert not executed.result.ok


# --------------------------------------------------------------------------- #
# Which files a person's run loads
# --------------------------------------------------------------------------- #
async def test_a_run_loads_org_team_and_personal_but_not_someone_elses(
    db: AsyncSession, seed: _Seed
) -> None:
    repo = AgentMemoryRepository(db)
    stranger = uuid.uuid4()
    await repo.upsert(MemoryScope.ORG, None, content="House rule", by=seed.admin.id)
    await repo.upsert(MemoryScope.TEAM, "Operations", content="Ops rule", by=seed.admin.id)
    await repo.upsert(MemoryScope.PERSON, str(seed.report.id), content="My rule", by=seed.report.id)
    await repo.upsert(MemoryScope.PERSON, str(stranger), content="Their rule", by=stranger)

    files = await repo.for_employee(department="Operations", employee_id=seed.report.id)

    assert {f.content for f in files} == {"House rule", "Ops rule", "My rule"}


async def test_another_teams_file_is_not_loaded(db: AsyncSession, seed: _Seed) -> None:
    repo = AgentMemoryRepository(db)
    await repo.upsert(MemoryScope.TEAM, "Finance", content="Finance rule", by=seed.admin.id)

    files = await repo.for_employee(department="Operations", employee_id=seed.report.id)

    assert files == []


async def test_a_person_with_no_department_still_gets_the_org_file(
    db: AsyncSession, seed: _Seed
) -> None:
    repo = AgentMemoryRepository(db)
    await repo.upsert(MemoryScope.ORG, None, content="House rule", by=seed.admin.id)

    files = await repo.for_employee(department=None, employee_id=seed.report.id)

    assert [f.content for f in files] == ["House rule"]


async def test_an_accepted_edit_bumps_the_version(db: AsyncSession, seed: _Seed) -> None:
    """A run can record which version of a file it saw, which is the only way
    to explain why two runs behaved differently."""
    repo = AgentMemoryRepository(db)
    first = await repo.upsert(MemoryScope.ORG, None, content="One", by=seed.admin.id)
    assert first.version == 1
    second = await repo.upsert(MemoryScope.ORG, None, content="Two", by=seed.admin.id)
    assert second.version == 2


def test_the_caps_match_the_plan() -> None:
    """org 2k, team 2k, personal 1k tokens - roughly four characters each."""
    assert SCOPE_CHAR_CAP[MemoryScope.ORG] == 8_000
    assert SCOPE_CHAR_CAP[MemoryScope.TEAM] == 8_000
    assert SCOPE_CHAR_CAP[MemoryScope.PERSON] == 4_000


def test_a_file_over_its_cap_is_cut_where_the_prompt_is_built() -> None:
    """Enforced on the way in AND on the way out: a file written before a cap
    was tightened must not blow the budget of every later run."""
    rendered = render_memory([MemoryFile("org", "line\n" * 5_000, SCOPE_CHAR_CAP[MemoryScope.ORG])])
    assert len(rendered) < SCOPE_CHAR_CAP[MemoryScope.ORG] + 200
    assert "over its size limit" in rendered
