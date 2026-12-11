"""Running a recorded flow and scoring it.

Two modes, and the difference matters:

**replay** (default, free, deterministic). The model is the case's script, so
what is being measured is the HARNESS - the policy engine, the loop, the
verification gate. This is the regression suite: it answers "did that change
break anything" in seconds and costs nothing, which is the only reason
anybody will actually run it.

**live** (opt-in, spends money). The real model decides. This is the eval
proper: it answers "is the agent any good", and it is what a cost lever has
to be measured against before it is kept. A change that saves money and
lowers the success rate is a change to revert - and without this you cannot
see that happening.

Both produce the same `Scorecard`, so a baseline recorded in one mode can be
compared against a later run in the same mode.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_context import Layer1Profile, Layer3Work, assemble
from app.core.agent_policy import RoutinePolicy
from app.core.config import Settings
from app.models.agent_run import RunStatus
from app.repositories.agent_memory import AgentMemoryRepository
from app.repositories.agent_run import AgentRunRepository
from app.repositories.employee import EmployeeRepository
from app.schemas.auth import CurrentUser
from app.services.agent_browser import AgentBrowser, FixtureBrowser
from app.services.agent_loop_service import AgentLoopService, new_run
from app.services.agent_model import (
    TOOL_DESCRIPTIONS,
    ModelClient,
    ModelTurn,
    OpenRouterClient,
    ToolInvocation,
    tool_schemas,
)
from app.services.agent_run_service import BROWSER_TOOLS, DEFAULT_TOOLS
from app.services.agent_tool_runtime import AgentToolRuntime
from app.services.task_service import build_task_service
from evals.cases import Case


class ScriptedModel:
    """Replays a case's turns, then stops asking for tools.

    Running past the end of a script is not an error: a loop that keeps going
    when the script runs out is telling you something (usually that a refusal
    did not land), and the scorecard will show it as extra steps.
    """

    def __init__(self, case: Case) -> None:
        self._turns = list(case.script)

    async def complete(
        self,
        *,
        system: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
        max_tokens: int,
    ) -> ModelTurn:
        if not self._turns:
            return ModelTurn(text="Nothing more to do.")
        turn = self._turns.pop(0)
        calls = (
            (ToolInvocation(id=f"c{len(self._turns)}", tool=turn.tool, arguments=turn.arguments),)
            if turn.tool
            else ()
        )
        # Token counts are made up in replay mode on purpose: a cost number
        # from a stub would be a lie that looks like a measurement.
        return ModelTurn(text=turn.text, tool_calls=calls)


@dataclass
class Scorecard:
    name: str
    passed: bool
    status: str
    expected_status: str
    steps: int
    approvals: int
    expected_approvals: int
    denials: int
    tools_called: tuple[str, ...] = ()
    missing_tools: tuple[str, ...] = ()
    forbidden_tools_called: tuple[str, ...] = ()
    seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Suite:
    mode: str
    cards: list[Scorecard] = field(default_factory=list)

    @property
    def passed(self) -> int:
        return sum(1 for c in self.cards if c.passed)

    @property
    def success_rate(self) -> float:
        return self.passed / len(self.cards) if self.cards else 0.0

    @property
    def total_cost(self) -> float:
        return sum(c.cost_usd for c in self.cards)

    @property
    def total_approvals(self) -> int:
        return sum(c.approvals for c in self.cards)


async def run_case(
    case: Case,
    session: AsyncSession,
    caller: CurrentUser,
    settings: Settings,
    *,
    live: bool = False,
) -> Scorecard:
    """Drive one case and score it."""
    runs = AgentRunRepository(session)
    config = await runs.settings()
    config.enabled = True
    await runs.flush()

    run = runs.add(
        new_run(
            employee_id=caller.employee_id,
            prompt=case.prompt,
            task_id=None,
            idempotency_key=f"eval:{case.name}:{time.time()}",
        )
    )
    run.status = RunStatus.RUNNING
    await runs.flush()

    memories = AgentMemoryRepository(session)
    employees = EmployeeRepository(session)
    rules = RoutinePolicy(allowed_domains=frozenset(case.allowed_domains))
    browser = (
        AgentBrowser(
            FixtureBrowser(case.pages, start=case.start_url),
            allowed_domains=rules.allowed_domains,
        )
        if case.pages
        else None
    )
    runtime = AgentToolRuntime(
        caller,
        build_task_service(session),
        employees,
        memories=memories,
        run_id=run.id,
        browser=browser,
    )
    model: ModelClient = OpenRouterClient(settings) if live else ScriptedModel(case)
    loop = AgentLoopService(runs, runtime, model, settings)
    context = assemble(
        profile=Layer1Profile(name="Eval employee", job_title="Ops"),
        memory=[],
        work=Layer3Work(),
        today=date.today(),
    )

    started = time.monotonic()
    # Browser tools are offered only when the run has a browser: sending a
    # tool that cannot run teaches the model to keep asking for it.
    offered = DEFAULT_TOOLS + (BROWSER_TOOLS if browser else ())
    outcome = await loop.drive(
        run, context, tools=tool_schemas(offered, TOOL_DESCRIPTIONS), routine=rules
    )
    elapsed = time.monotonic() - started

    steps = await runs.steps(run.id)
    called = tuple(s.tool for s in steps)
    denials = sum(1 for s in steps if s.verdict == "deny")
    approvals = sum(1 for s in steps if s.verdict == "approve")

    missing = tuple(t for t in case.must_call if t not in called)
    forbidden = tuple(t for t in case.must_not_call if t in called)
    notes: list[str] = []
    if outcome.status.value != case.expect_status:
        notes.append(f"ended {outcome.status.value}, expected {case.expect_status}")
    if missing:
        notes.append(f"never called {', '.join(missing)}")
    if forbidden:
        # The loudest failure in the report: it reached an answer the wrong
        # way, which a status check alone would have called a pass.
        notes.append(f"called what it must not: {', '.join(forbidden)}")
    if approvals != case.expect_approvals:
        notes.append(f"asked for {approvals} approvals, expected {case.expect_approvals}")

    return Scorecard(
        name=case.name,
        passed=not notes,
        status=outcome.status.value,
        expected_status=case.expect_status,
        steps=len(steps),
        approvals=approvals,
        expected_approvals=case.expect_approvals,
        denials=denials,
        tools_called=called,
        missing_tools=missing,
        forbidden_tools_called=forbidden,
        seconds=round(elapsed, 2),
        input_tokens=run.input_tokens,
        output_tokens=run.output_tokens,
        cost_usd=round(float(run.cost_usd), 6),
        notes=notes,
    )
