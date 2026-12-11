"""Verification: proving a run did what it claims, before it says so.

Skyvern's browser agent runs Planner → Actor → **Validator**, where the
validator checks the goal was actually met and sends the run back to planning
when it was not. Arrived at independently by people doing this full time on
real portals, which is good evidence it is not optional. (Their code is
AGPL-3.0 and is not used here; this is the idea, written for Avora.)

The failure it prevents is specific and common: an agent reports success
because it *believes* it succeeded. It clicked something that looked like
Confirm, got no error, and said the order was placed. The model is the least
reliable witness to its own work, and a report is not evidence.

Two levels, both deterministic - no model is asked whether the model did well.

**Per write: a post-condition.** A write tool declares what must be true
afterwards, and the runtime re-reads the record and checks it. `complete_task`
is followed by reading that task and asserting its status really is done.

**Per run: the definition of done.** A run may not reach `succeeded` with an
unmet goal or an unverified write. It ends `needs_review` instead, which is
the honest state: something happened, and a person should look.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class CheckOutcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    #: The check itself could not run - the record was unreadable, the page
    #: was gone. Distinct from FAILED: "it did not work" and "I could not
    #: tell" need different endings, and collapsing them is how an agent
    #: reports success it never confirmed.
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class CheckResult:
    outcome: CheckOutcome
    #: What was expected and what was found, for the trail and for the model.
    detail: str

    @property
    def confirmed(self) -> bool:
        return self.outcome is CheckOutcome.PASSED


#: Reads the world again and says whether the write landed. Async because
#: every real check is a read: another query, another `read_page`.
PostCondition = Callable[[], Awaitable[CheckResult]]


def expect_equal(what: str, expected: Any, found: Any) -> CheckResult:
    """The common shape: something should now hold a particular value."""
    if found is None:
        return CheckResult(CheckOutcome.UNKNOWN, f"Could not read {what} back.")
    if found == expected:
        return CheckResult(CheckOutcome.PASSED, f"{what} is {expected!r}, as intended.")
    return CheckResult(
        CheckOutcome.FAILED,
        f"{what} should be {expected!r} but is {found!r}. The change did not take effect.",
    )


@dataclass(frozen=True)
class Goal:
    """One clause of "done" for a whole run.

    A routine states these up front. A run without a routine gets the one
    implicit goal - that every write it made verified - which is weaker but
    still far better than taking the agent's word.
    """

    description: str
    check: PostCondition


@dataclass(frozen=True)
class Verification:
    """What a run's verification pass concluded."""

    passed: bool
    #: True when nothing could be checked either way. The run must not claim
    #: success on this.
    inconclusive: bool
    results: tuple[tuple[str, CheckResult], ...]

    def report(self) -> str:
        lines = [f"- {name}: {r.detail}" for name, r in self.results]
        head = "Verified." if self.passed else "Not verified."
        return "\n".join([head, *lines])


async def verify(goals: Sequence[Goal]) -> Verification:
    """Run every check. All must pass; an UNKNOWN is never a pass.

    Every check runs even after one fails, because the employee reading the
    trail wants the whole picture, not the first thing that went wrong.
    """
    results: list[tuple[str, CheckResult]] = []
    for goal in goals:
        try:
            results.append((goal.description, await goal.check()))
        except Exception as exc:
            results.append(
                (
                    goal.description,
                    CheckResult(CheckOutcome.UNKNOWN, f"The check could not run: {exc!s}"),
                )
            )
    outcomes = [r.outcome for _, r in results]
    return Verification(
        passed=bool(results) and all(o is CheckOutcome.PASSED for o in outcomes),
        inconclusive=any(o is CheckOutcome.UNKNOWN for o in outcomes),
        results=tuple(results),
    )


def ending_for(verification: Verification, *, wrote_anything: bool) -> str:
    """Which run state a finished run actually deserves.

    Returns a `RunStatus` value as a string, so this stays importable by the
    pure tests without dragging in the ORM.

    The rule that matters: a run that changed something it could not confirm
    ends `needs_review`, not `succeeded`. That is the plan's own state for
    "we do not know what happened", and an unverified write is exactly that.
    """
    if not wrote_anything:
        # A read-only run has nothing to confirm and nothing to be wrong about.
        return "succeeded"
    if verification.passed:
        return "succeeded"
    if verification.inconclusive:
        return "needs_review"
    return "failed"
