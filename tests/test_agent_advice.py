"""The approval card's recommendation: rules, the same every time.

It is advice a person reads right before allowing something irreversible, so
the one thing it must never do is call a risky action safe.
"""

from __future__ import annotations

import json

from app.core.agent_advice import Risk, brief_for


def _act(slug: str, **arguments: object) -> str:
    return json.dumps({"tool": slug, "arguments": arguments})


def test_adding_a_row_is_low_risk_and_says_why() -> None:
    brief = brief_for(
        "integration_act", _act("GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND", range="A1")
    )

    assert brief.risk is Risk.LOW
    assert brief.app == "googlesheets"
    assert "adds" in brief.advice
    assert brief.details == (("Range", "A1"),)


def test_sending_is_never_called_low_risk() -> None:
    """It reaches other people and cannot be unsent."""
    brief = brief_for("integration_act", _act("GMAIL_SEND_EMAIL", to="a@b.test"))

    assert brief.risk is Risk.MEDIUM
    assert "cannot be unsent" in brief.advice


def test_a_deletion_is_high_risk_even_when_the_name_also_says_update() -> None:
    """Worst word wins: an action that both updates and deletes is a deletion."""
    brief = brief_for("integration_act", _act("SHEETS_UPDATE_AND_DELETE_ROWS"))

    assert brief.risk is Risk.HIGH


def test_an_action_we_cannot_place_is_treated_with_caution() -> None:
    brief = brief_for("integration_act", _act("ACME_FROBNICATE_WIDGET"))

    assert brief.risk is Risk.MEDIUM


def test_unreadable_arguments_still_produce_a_card() -> None:
    """A card that failed to build would leave the person approving blind."""
    brief = brief_for("complete_task", "{not json")

    assert brief.title == "Mark a task as done"
    assert brief.details == ()


def test_long_values_are_cut_so_the_card_stays_readable() -> None:
    brief = brief_for("integration_act", _act("GMAIL_CREATE_EMAIL_DRAFT", body="x" * 900))

    assert len(brief.details[0][1]) <= 220
