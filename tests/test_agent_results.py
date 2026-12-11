"""The tool result contract, the budget note, and verification.

These three are the difference between an agent that demos and one that
works, and all three are places where being sloppy is invisible until step
twenty of a real run.

Pure functions: no database, no model, no network.
"""

from __future__ import annotations

import pytest

from app.core.agent_results import (
    Failure,
    ResultBudget,
    RunBudget,
    Scratchpad,
    ToolResult,
    as_text,
    budget_note,
    render,
)
from app.core.agent_verify import (
    CheckOutcome,
    CheckResult,
    Goal,
    Verification,
    ending_for,
    expect_equal,
    verify,
)


# --------------------------------------------------------------------------- #
# Results are capped, in one place
# --------------------------------------------------------------------------- #
def test_a_huge_result_is_cut_and_says_so() -> None:
    """A tool returning the whole page does not just cost money - it pushes
    the earlier turns out of the window, which is why a long run starts
    behaving worse."""
    shaped = render(ToolResult.success("x" * 100_000), ResultBudget(max_tokens=100))
    assert shaped.truncated
    assert shaped.tokens <= 200
    assert "cut to fit" in as_text(shaped)


def test_a_list_is_cut_by_whole_items() -> None:
    """Half a JSON object is worse than ten of twenty rows: the model will
    try to read the half."""
    rows = [{"id": i, "title": f"Task {i}"} for i in range(500)]
    shaped = render(ToolResult.success(rows), ResultBudget(max_tokens=200, max_items=50))
    assert isinstance(shaped.data, list)
    assert 0 < len(shaped.data) < 500
    assert all(isinstance(row, dict) and "id" in row for row in shaped.data)
    assert shaped.truncated


def test_a_result_that_fits_is_left_alone() -> None:
    shaped = render(ToolResult.success({"status": "done"}))
    assert shaped.truncated is False
    assert shaped.data == {"status": "done"}


def test_the_cut_result_tells_the_model_how_to_get_the_rest() -> None:
    shaped = render(
        ToolResult.success("y" * 50_000, more="search_tasks(query=…, page=2)"),
        ResultBudget(max_tokens=50),
    )
    assert "page=2" in as_text(shaped)


def test_every_result_reports_what_it_cost() -> None:
    """`result_tokens` on the step row is how a greedy tool gets caught."""
    assert render(ToolResult.success({"a": 1})).tokens > 0


# --------------------------------------------------------------------------- #
# Errors are prompts
# --------------------------------------------------------------------------- #
def test_a_failure_names_what_to_do_next() -> None:
    """`{"error": "not found"}` wastes a turn. Naming the recovery usually
    saves it."""
    text = as_text(
        render(
            ToolResult.failed(
                Failure.SEMANTIC,
                "No element labelled 'Download labels'.",
                nearest=("Download manifest", "Download invoice"),
            )
        )
    )
    assert "Download manifest" in text
    assert "look at the current state again" in text.lower()


def test_a_refusal_tells_the_agent_not_to_find_another_door() -> None:
    """Models are good at achieving a denied goal with a different tool. The
    wording has to close that off explicitly, because the policy engine
    cannot see intent - only calls."""
    text = as_text(
        render(ToolResult.failed(Failure.FORBIDDEN, "Not allowed on this domain."))
    ).lower()
    assert "do not retry" in text
    assert "another tool" in text


def test_an_ambiguous_failure_is_never_retried() -> None:
    """The plan's `needs_review` case: it may already have happened."""
    text = as_text(
        render(ToolResult.failed(Failure.AMBIGUOUS, "The response never arrived."))
    ).lower()
    assert "do not retry" in text
    assert "a person will check" in text


@pytest.mark.parametrize("failure", list(Failure))
def test_every_failure_kind_carries_a_recovery(failure: Failure) -> None:
    """A kind with no stated recovery lets the model invent one, and its
    favourite is to try again slightly differently."""
    text = as_text(render(ToolResult.failed(failure, "something")))
    assert len(text.splitlines()) >= 2


def test_a_failure_cannot_be_mistaken_for_data() -> None:
    """`ok` is separate from the payload, so a page whose text contains the
    word "error" is not read as one."""
    shaped = render(ToolResult.success({"body": "FAILED (semantic): nothing"}))
    assert shaped.ok is True


# --------------------------------------------------------------------------- #
# The budget the model can see
# --------------------------------------------------------------------------- #
def test_the_budget_note_says_what_is_left() -> None:
    note = budget_note(
        RunBudget(steps_used=10, max_steps=60, seconds_left=900, usd_spent=0.2, max_usd=1.0)
    )
    assert "50 of 60 steps" in note
    assert "$0.80" in note


def test_the_agent_is_told_to_wrap_up_before_it_is_cut_off() -> None:
    """Being stopped mid-task wastes the whole run. Being told to converge
    turns the last few steps into a report."""
    for budget in (
        RunBudget(58, 60, 900, 0.2, 1.0),
        RunBudget(10, 60, 60, 0.2, 1.0),
        RunBudget(10, 60, 900, 0.95, 1.0),
    ):
        assert "wrap up now" in budget_note(budget).lower()


def test_a_comfortable_budget_does_not_nag() -> None:
    assert "wrap up" not in budget_note(RunBudget(1, 60, 1_100, 0.01, 1.0)).lower()


def test_the_scratchpad_keeps_what_compaction_would_throw_away() -> None:
    pad = Scratchpad()
    pad.write("awbs", "123, 124, 125")
    pad.write("awbs", "123, 124, 125, 126")
    assert pad.lines() == ("awbs: 123, 124, 125, 126",)


# --------------------------------------------------------------------------- #
# Verification
# --------------------------------------------------------------------------- #
async def _passing() -> CheckResult:
    return expect_equal("task status", "done", "done")


async def _failing() -> CheckResult:
    return expect_equal("task status", "done", "in_progress")


async def _unreadable() -> CheckResult:
    return expect_equal("task status", "done", None)


async def _crashing() -> CheckResult:
    raise RuntimeError("the record vanished")


async def test_a_write_that_landed_verifies() -> None:
    result = await verify([Goal("task closed", _passing)])
    assert result.passed and not result.inconclusive


async def test_a_write_that_did_not_land_fails_with_what_was_found() -> None:
    """The detail is the point: "should be done but is in_progress" tells
    both the model and the person what happened."""
    result = await verify([Goal("task closed", _failing)])
    assert not result.passed
    assert "in_progress" in result.report()


async def test_could_not_tell_is_never_a_pass() -> None:
    """The failure this whole module exists to stop: reporting success
    because nothing contradicted it."""
    result = await verify([Goal("task closed", _unreadable)])
    assert not result.passed
    assert result.inconclusive


async def test_a_check_that_crashes_is_could_not_tell_not_success() -> None:
    result = await verify([Goal("task closed", _crashing)])
    assert not result.passed
    assert result.inconclusive


async def test_every_check_runs_even_after_one_fails() -> None:
    """The person reading the trail wants the whole picture, not the first
    thing that went wrong."""
    result = await verify([Goal("a", _failing), Goal("b", _passing), Goal("c", _unreadable)])
    assert len(result.results) == 3


async def test_no_checks_at_all_is_not_a_pass() -> None:
    """An empty goal list must not mean "everything is fine"."""
    assert not (await verify([])).passed


# --------------------------------------------------------------------------- #
# What a finished run is allowed to claim
# --------------------------------------------------------------------------- #
def _verification(passed: bool, inconclusive: bool) -> Verification:
    outcome = CheckOutcome.PASSED if passed else CheckOutcome.FAILED
    if inconclusive:
        outcome = CheckOutcome.UNKNOWN
    return Verification(passed, inconclusive, (("goal", CheckResult(outcome, "detail")),))


def test_an_unconfirmed_write_ends_in_needs_review_not_succeeded() -> None:
    """The plan's own state for "we do not know what happened". An agent
    saying "done" about something it could not read back is the single
    failure that erodes trust fastest."""
    assert ending_for(_verification(False, True), wrote_anything=True) == "needs_review"


def test_a_write_that_demonstrably_did_not_land_is_a_failure() -> None:
    assert ending_for(_verification(False, False), wrote_anything=True) == "failed"


def test_a_confirmed_write_succeeds() -> None:
    assert ending_for(_verification(True, False), wrote_anything=True) == "succeeded"


def test_a_read_only_run_has_nothing_to_confirm() -> None:
    """Asking "what is on my plate" must not need a verification pass to be
    allowed to answer."""
    assert ending_for(_verification(False, True), wrote_anything=False) == "succeeded"
