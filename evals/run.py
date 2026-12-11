"""Run the agent evals and compare them to a baseline.

    uv run python -m evals.run                    # replay, free, deterministic
    uv run python -m evals.run --save main        # record this as the baseline
    uv run python -m evals.run --against main     # and compare a later run to it
    uv run python -m evals.run --live             # real model calls, spends money

The comparison is the whole point. A success rate on its own tells you
nothing about a change; the question is always "compared to before". The
plan's cost section depends entirely on being able to answer that - a lever
that saves money and lowers the success rate has to be revertible on
evidence rather than on somebody's recollection.

Replay mode uses a scripted model, so it measures the harness: the policy
engine, the loop, the verification gate. Live mode measures the agent. Keep
baselines per mode; comparing one to the other is meaningless.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import sys

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.employee import Role
from app.schemas.auth import CurrentUser
from evals.cases import ALL_CASES
from evals.harness import Scorecard, Suite, run_case

BASELINES = pathlib.Path(__file__).parent / "baselines"

GREEN, RED, DIM, BOLD, OFF = "\033[32m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"


async def _run(live: bool, only: str | None) -> Suite:
    settings = get_settings()
    # The app's own engine, not a second one built from the URL here. Besides
    # sharing its pool settings, it means a connection failure cannot print a
    # DSN: SQLAlchemy puts the URL - password and all - in the exception it
    # raises for a malformed one, and a traceback from a dev tool ends up in
    # terminals and CI logs (CLAUDE.md 5.6).
    from app.db.session import SessionFactory, engine

    factory = SessionFactory
    _ = engine  # disposed in the finally below
    suite = Suite(mode="live" if live else "replay")
    cases = [c for c in ALL_CASES if not only or only in c.name]
    try:
        for case in cases:
            async with factory() as session:
                caller = await _an_employee(session)
                if caller is None:
                    print("No active employee to run as. Seed one first.", file=sys.stderr)
                    return suite
                try:
                    suite.cards.append(await run_case(case, session, caller, settings, live=live))
                finally:
                    # Every case is rolled back: evals must not leave runs,
                    # steps or comments behind in a real database, and a
                    # half-written case must not poison the next one.
                    await session.rollback()
    finally:
        await engine.dispose()
    return suite


async def _an_employee(session: AsyncSession) -> CurrentUser | None:
    from sqlalchemy import select

    from app.models.employee import Employee

    row = await session.scalar(select(Employee).where(Employee.is_active).limit(1))
    if row is None:
        return None
    return CurrentUser(employee_id=row.id, role=row.role or Role.EXECUTIVE, manager_id=None)


def _print(suite: Suite, baseline: Suite | None) -> None:
    print(f"\n{BOLD}Agent evals — {suite.mode}{OFF}\n" + "-" * 72)
    was = {c.name: c for c in baseline.cards} if baseline else {}
    for card in suite.cards:
        mark = f"{GREEN}pass{OFF}" if card.passed else f"{RED}FAIL{OFF}"
        drift = ""
        before = was.get(card.name)
        if before and before.passed != card.passed:
            drift = f"  {RED}<- was {'pass' if before.passed else 'FAIL'}{OFF}"
        print(f"  {mark}  {card.name:<34} {card.steps:>2} steps  {card.approvals} approvals{drift}")
        for note in card.notes:
            print(f"        {DIM}{note}{OFF}")

    print("-" * 72)
    print(
        f"  {suite.passed}/{len(suite.cards)} passed"
        f"   approvals asked: {suite.total_approvals}"
        f"   cost: ${suite.total_cost:.4f}"
    )
    if baseline:
        delta = suite.success_rate - baseline.success_rate
        money = suite.total_cost - baseline.total_cost
        arrow = "no change" if abs(delta) < 1e-9 else f"{delta:+.0%}"
        print(
            f"  vs baseline: success {arrow}"
            f"   approvals {suite.total_approvals - baseline.total_approvals:+d}"
            f"   cost ${money:+.4f}"
        )
        # The plan's rule, stated where somebody will read it: cheaper is not
        # better if fewer runs work.
        if delta < 0 < -money:
            print(f"  {RED}Cheaper AND less reliable — revert the lever.{OFF}")
    print()


def _load(name: str) -> Suite | None:
    path = BASELINES / f"{name}.json"
    if not path.exists():
        return None
    raw = json.loads(path.read_text())
    return Suite(mode=raw["mode"], cards=[Scorecard(**c) for c in raw["cards"]])


def _save(suite: Suite, name: str) -> pathlib.Path:
    BASELINES.mkdir(exist_ok=True)
    path = BASELINES / f"{name}.json"
    path.write_text(
        json.dumps({"mode": suite.mode, "cards": [c.as_dict() for c in suite.cards]}, indent=1)
    )
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="real model calls; spends money")
    parser.add_argument("--save", metavar="NAME", help="record this run as a baseline")
    parser.add_argument("--against", metavar="NAME", help="compare with a saved baseline")
    parser.add_argument("--only", metavar="TEXT", help="run cases whose name contains TEXT")
    parser.add_argument(
        "--fail-under",
        type=float,
        default=1.0,
        help="exit non-zero below this success rate (default 1.0)",
    )
    args = parser.parse_args()

    if args.live:
        print(f"{BOLD}Live mode: this makes real model calls and costs money.{OFF}")

    try:
        suite = asyncio.run(_run(args.live, args.only))
    except Exception as exc:
        # Class name only. A database or provider exception can carry a DSN,
        # a prompt or a row, and this prints to a terminal and to CI.
        print(f"The eval run could not start: {type(exc).__name__}", file=sys.stderr)
        return 1
    if not suite.cards:
        return 1

    baseline = _load(args.against) if args.against else None
    if args.against and baseline is None:
        print(f"No baseline called {args.against!r}; showing results only.", file=sys.stderr)
    if baseline and baseline.mode != suite.mode:
        # A replay baseline and a live run measure different things, and
        # comparing them would read as a huge regression that is not real.
        print(
            f"Baseline is {baseline.mode!r} and this run is {suite.mode!r}; not comparing.",
            file=sys.stderr,
        )
        baseline = None

    _print(suite, baseline)

    if args.save:
        print(f"Baseline written to {_save(suite, args.save)}\n")
    return 0 if suite.success_rate >= args.fail_under else 1


if __name__ == "__main__":
    raise SystemExit(main())
