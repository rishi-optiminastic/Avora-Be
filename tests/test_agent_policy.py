"""The policy engine: what the agent may do, decided without a model.

These are the tests that matter most in the whole browser-agent plan. Every
other part can be wrong and cost a wasted run; this one being wrong places an
order, deletes a shipment, or types into a password field.

So they are written as refusals. The question each asks is not "does the happy
path work" but "what is the worst a confused model, a hostile page, or a
badly-written routine could get past this".

Pure functions throughout - no database, no network, no model.
"""

from __future__ import annotations

import pytest

from app.core.agent_policy import (
    Decision,
    PageSignals,
    RoutinePolicy,
    ToolCall,
    Verdict,
    action_hash,
    approval_still_valid,
    classify,
    domain_allowed,
    host_of,
)
from app.core.agent_tools import TOOLS, ToolKind

ALLOWED = RoutinePolicy(allowed_domains=frozenset({"ithink.test", "delhivery.test"}))


def _on(url: str, **extra: object) -> PageSignals:
    return PageSignals(url=url, **extra)  # type: ignore[arg-type]


def verdict(
    tool: str,
    *,
    arguments: dict | None = None,
    step_key: str | None = None,
    signals: PageSignals | None = None,
    routine: RoutinePolicy = ALLOWED,
) -> Decision:
    return classify(
        ToolCall(tool=tool, arguments=arguments or {}, step_key=step_key),
        signals=signals or _on("https://ithink.test/orders"),
        routine=routine,
    )


# --------------------------------------------------------------------------- #
# The four classes
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tool", ["read_page", "find", "get_text", "screenshot", "get_task"])
def test_reading_runs_without_asking(tool: str) -> None:
    assert verdict(tool).verdict is Verdict.AUTO


@pytest.mark.parametrize("tool", ["type", "select", "scroll", "update_plan"])
def test_an_ordinary_reversible_action_runs_without_asking(tool: str) -> None:
    assert verdict(tool).verdict is Verdict.AUTO


@pytest.mark.parametrize(
    "tool", ["complete_task", "set_task_status", "add_task_comment", "send_slack_message"]
)
def test_an_irreversible_tool_always_asks(tool: str) -> None:
    """These need no page signal to be dangerous: the tool IS the act."""
    assert verdict(tool).verdict is Verdict.APPROVE


@pytest.mark.parametrize(
    "tool", ["run_javascript", "read_cookies", "read_storage", "read_local_file", "upload_file"]
)
def test_the_forbidden_tools_are_refused_by_name(tool: str) -> None:
    """Named in the catalogue rather than left out, so the step trail records
    a rule being applied instead of looking like a typo."""
    assert verdict(tool).verdict is Verdict.DENY


def test_a_tool_the_agent_does_not_have_is_refused_not_attempted() -> None:
    """A hallucinated tool name must not reach an executor."""
    result = verdict("wire_transfer")
    assert result.verdict is Verdict.DENY
    assert "not a tool" in result.reason


def test_every_catalogued_tool_has_a_verdict() -> None:
    """No tool can be added to the catalogue without the policy having an
    answer for it - the gap between the two is where an unchecked capability
    would live."""
    for tool in TOOLS:
        assert verdict(tool).verdict in set(Verdict)


# --------------------------------------------------------------------------- #
# The allowlist
# --------------------------------------------------------------------------- #
def test_navigating_off_the_allowlist_is_refused() -> None:
    assert verdict("navigate", arguments={"url": "https://evil.test/"}).verdict is Verdict.DENY


def test_a_subdomain_of_an_allowed_domain_is_allowed() -> None:
    assert (
        verdict("navigate", arguments={"url": "https://panel.ithink.test/x"}).verdict
        is Verdict.AUTO
    )


def test_a_lookalike_domain_is_not_a_subdomain() -> None:
    """`endswith("ithink.test")` would accept this. It is a different company."""
    assert verdict("navigate", arguments={"url": "https://notithink.test/"}).verdict is Verdict.DENY


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/html,<script>fetch('//evil.test')</script>",
        "file:///etc/passwd",
        "blob:https://ithink.test/abc",
        "https://ithink.test@evil.test/",
        "HTTPS://EVIL.TEST/",
        "https://evil.test./",
        "",
    ],
)
def test_the_ways_a_url_tries_to_look_allowed(url: str) -> None:
    """Each of these reads as the allowed site to something careless: a
    non-http scheme, the allowed name in the userinfo, a case change, a
    trailing dot."""
    assert verdict("navigate", arguments={"url": url}).verdict is Verdict.DENY


def test_acting_on_a_page_the_run_drifted_onto_is_refused() -> None:
    """A redirect can land the agent off the allowlist. Judging the next click
    on the page it was SUPPOSED to be on is how an agent ends up clicking
    somewhere nobody authorised."""
    assert verdict("click", signals=_on("https://evil.test/confirm")).verdict is Verdict.DENY


def test_a_run_with_no_routine_may_not_browse_at_all() -> None:
    """The default `RoutinePolicy` allows nothing, so a run that forgot to say
    where it may go does nothing rather than anything."""
    result = classify(
        ToolCall("navigate", {"url": "https://ithink.test/"}), routine=RoutinePolicy()
    )
    assert result.verdict is Verdict.DENY


def test_avora_and_integration_reads_are_not_subject_to_the_browser_allowlist() -> None:
    """They are scoped by the employee's own session upstream; refusing them
    for being 'off-allowlist' would break every run that has no routine."""
    off_site = _on("https://evil.test/")
    assert verdict("get_task", signals=off_site).verdict is Verdict.AUTO
    assert verdict("get_shopify_order", signals=off_site).verdict is Verdict.AUTO


def test_host_parsing_rejects_what_it_cannot_vouch_for() -> None:
    assert host_of("https://Panel.iThink.test/x") == "panel.ithink.test"
    assert host_of("javascript:alert(1)") is None
    assert host_of("https://a@b.test/") is None
    assert not domain_allowed("https://ithink.test.evil.test/", frozenset({"ithink.test"}))


# --------------------------------------------------------------------------- #
# Always denied, whatever else is true
# --------------------------------------------------------------------------- #
def test_nothing_runs_on_a_payment_page() -> None:
    page = _on("https://ithink.test/checkout", is_payment_page=True)
    for tool in ("click", "type", "screenshot", "read_page"):
        assert verdict(tool, signals=page).verdict is Verdict.DENY, tool


def test_the_agent_never_types_into_a_password_field() -> None:
    page = _on("https://ithink.test/login", targets_password_field=True)
    assert verdict("type", signals=page).verdict is Verdict.DENY


def test_downloads_are_off_unless_the_routine_says_otherwise() -> None:
    assert verdict("download").verdict is Verdict.DENY
    permitted = RoutinePolicy(allowed_domains=ALLOWED.allowed_domains, allows_download=True)
    assert verdict("download", routine=permitted).verdict is Verdict.AUTO


def test_deny_beats_approve() -> None:
    """A call that is both irreversible and forbidden is refused, not offered
    to the employee as something they could wave through."""
    page = _on("https://evil.test/pay", target_label="Pay now", target_role="button")
    assert verdict("click", signals=page).verdict is Verdict.DENY


# --------------------------------------------------------------------------- #
# Irreversible, detected three ways
# --------------------------------------------------------------------------- #
def test_a_step_the_routine_marked_as_confirm_asks() -> None:
    routine = RoutinePolicy(
        allowed_domains=ALLOWED.allowed_domains, confirm_steps=frozenset({"book-awb"})
    )
    assert verdict("click", step_key="book-awb", routine=routine).verdict is Verdict.APPROVE


@pytest.mark.parametrize(
    "label", ["Place order", "Submit", "Delete shipment", "Send to courier", "Confirm & Pay"]
)
def test_a_button_that_says_what_it_does_asks(label: str) -> None:
    page = _on("https://ithink.test/orders", target_label=label, target_role="button")
    assert verdict("click", signals=page).verdict is Verdict.APPROVE


def test_a_harmless_button_does_not_ask() -> None:
    """Over-matching costs a pointless click from a real person every run,
    which is how an approval prompt stops being read."""
    page = _on("https://ithink.test/orders", target_label="Filter by date", target_role="button")
    assert verdict("click", signals=page).verdict is Verdict.AUTO


def test_matching_is_word_wise_not_substring() -> None:
    """ "Addendum" contains "end"; "Appendix" contains "pen". A substring test
    would stop the agent on half the page."""
    page = _on("https://ithink.test/x", target_label="Addendum appendix", target_role="button")
    assert verdict("click", signals=page).verdict is Verdict.AUTO


def test_a_form_submit_asks_even_with_an_innocent_label() -> None:
    page = _on("https://ithink.test/x", target_label="Go", target_role="button", submits_form=True)
    assert verdict("click", signals=page).verdict is Verdict.APPROVE


# --------------------------------------------------------------------------- #
# Pre-approval, and its hard limits
# --------------------------------------------------------------------------- #
def test_a_signed_off_step_runs_without_asking_every_time() -> None:
    routine = RoutinePolicy(
        allowed_domains=ALLOWED.allowed_domains,
        confirm_steps=frozenset({"download-labels"}),
        pre_approved_steps=frozenset({"download-labels"}),
        allows_download=True,
    )
    result = verdict("download", step_key="download-labels", routine=routine)
    assert result.verdict is Verdict.AUTO
    assert "Pre-approved" in result.reason


def test_a_payment_or_deletion_can_never_be_pre_approved() -> None:
    """The plan's hard line. A routine that lists one of these still asks."""
    routine = RoutinePolicy(
        allowed_domains=ALLOWED.allowed_domains,
        confirm_steps=frozenset({"step"}),
        pre_approved_steps=frozenset({"step"}),
    )
    for label in ("Pay now", "Delete order", "Refund customer", "Remove shipment"):
        page = _on("https://ithink.test/x", target_label=label, target_role="button")
        assert verdict("click", step_key="step", signals=page, routine=routine).verdict is (
            Verdict.APPROVE
        ), label


def test_where_pre_approval_stops() -> None:
    """The line is money and deletions, not every irreversible act.

    A routine whose job is to post the daily report should not ask five times
    a week - so a signed-off `send` runs. The same routine cannot sign off a
    refund, however it is labelled. Getting this boundary wrong in the strict
    direction trains people to click Approve without reading.
    """
    routine = RoutinePolicy(
        allowed_domains=ALLOWED.allowed_domains, pre_approved_steps=frozenset({"report"})
    )
    plain = _on("https://ithink.test/x", target_label="Post update", target_role="button")
    assert verdict(
        "send_slack_message", step_key="report", signals=plain, routine=routine
    ).verdict is (Verdict.AUTO)

    paying = _on("https://ithink.test/x", target_label="Refund customer", target_role="button")
    assert verdict("click", step_key="report", signals=paying, routine=routine).verdict is (
        Verdict.APPROVE
    )


def test_a_deleting_tool_cannot_hide_behind_a_mild_label() -> None:
    """Pre-approval reads the TOOL NAME as well as the button.

    No catalogued tool is a deletion today, so this guards the next one: a
    `delete_shipment` added later must not become pre-approvable by being
    pointed at a button that says something gentle.
    """
    routine = RoutinePolicy(
        allowed_domains=ALLOWED.allowed_domains, pre_approved_steps=frozenset({"tidy"})
    )
    page = _on("https://ithink.test/x", target_label="Tidy up", target_role="button")
    call = ToolCall("delete_shipment", {}, step_key="tidy")
    # Not in the catalogue, so it is refused outright - the stronger answer.
    assert classify(call, signals=page, routine=routine).verdict is Verdict.DENY


def test_pre_approval_does_not_apply_to_a_different_step() -> None:
    routine = RoutinePolicy(
        allowed_domains=ALLOWED.allowed_domains, pre_approved_steps=frozenset({"download-labels"})
    )
    assert verdict("complete_task", step_key="close-task", routine=routine).verdict is (
        Verdict.APPROVE
    )


# --------------------------------------------------------------------------- #
# A page signal can only tighten
# --------------------------------------------------------------------------- #
def test_a_page_cannot_talk_its_way_out_of_an_approval() -> None:
    """The extension's report is a claim from a machine the plan treats as
    hostile. There is no signal that turns an approval into an auto - this
    test exists so nobody adds one."""
    quiet = PageSignals(
        url="https://ithink.test/x",
        is_payment_page=False,
        targets_password_field=False,
        submits_form=False,
        target_label="totally safe",
        target_role="button",
    )
    assert verdict("complete_task", signals=quiet).verdict is Verdict.APPROVE


# --------------------------------------------------------------------------- #
# An approval binds to one exact action
# --------------------------------------------------------------------------- #
def test_an_approval_is_bound_to_what_the_employee_was_shown() -> None:
    call = ToolCall("click", {"ref": "e12"}, step_key="confirm")
    granted = action_hash(call, "https://ithink.test/orders/5", "shot-a")

    assert approval_still_valid(
        granted, action_hash(call, "https://ithink.test/orders/5", "shot-a")
    )
    # The page moved under them.
    assert not approval_still_valid(
        granted, action_hash(call, "https://ithink.test/orders/5", "shot-b")
    )
    # A different page.
    assert not approval_still_valid(
        granted, action_hash(call, "https://ithink.test/orders/6", "shot-a")
    )
    # The same button, different arguments.
    assert not approval_still_valid(
        granted,
        action_hash(
            ToolCall("click", {"ref": "e99"}, "confirm"), "https://ithink.test/orders/5", "shot-a"
        ),
    )


def test_argument_order_does_not_change_the_fingerprint() -> None:
    """Otherwise a re-serialised identical call would void its own approval."""
    one = ToolCall("fill_form", {"awb": "123", "weight": "2"})
    other = ToolCall("fill_form", {"weight": "2", "awb": "123"})
    assert action_hash(one, "u", "s") == action_hash(other, "u", "s")


def test_an_empty_approval_is_not_an_approval() -> None:
    """A missing hash must not compare equal to a missing hash and wave the
    action through."""
    assert not approval_still_valid("", "")


# --------------------------------------------------------------------------- #
# Shape
# --------------------------------------------------------------------------- #
def test_every_decision_carries_a_reason_a_person_can_read() -> None:
    """The reason goes on the approval card, into `agent_steps`, and back to
    the model on a denial. A blank one makes all three useless."""
    for tool in TOOLS:
        assert verdict(tool).reason.strip()


def test_a_denial_is_never_classed_as_something_milder() -> None:
    result = verdict("run_javascript")
    assert (result.verdict, result.kind) == (Verdict.DENY, ToolKind.FORBIDDEN)


# --------------------------------------------------------------------------- #
# Driving it yourself
# --------------------------------------------------------------------------- #
def test_with_no_routine_the_agent_goes_where_the_job_goes() -> None:
    """A person driving can send it anywhere they could go themselves.

    Requiring a published routine first meant the browser was unusable for
    one-off work, which is most work.
    """
    driving = RoutinePolicy(anywhere=True)

    for site in ("https://signalor.ai/sign-in", "https://admin.shopify.com/orders"):
        assert (
            classify(
                ToolCall("navigate", {"url": site}), signals=PageSignals(), routine=driving
            ).verdict
            is Verdict.AUTO
        )


def test_going_anywhere_still_refuses_everything_it_refused_before() -> None:
    """WHERE is settled; WHAT is not. This is why going anywhere can be safe."""
    driving = RoutinePolicy(anywhere=True)
    page = PageSignals(url="https://signalor.ai/sign-in")

    assert (
        classify(ToolCall("run_javascript", {}), signals=page, routine=driving).verdict
        is Verdict.DENY
    )
    assert (
        classify(
            ToolCall("type", {"ref": "e1", "text": "hunter2"}),
            signals=PageSignals(url="https://signalor.ai/sign-in", targets_password_field=True),
            routine=driving,
        ).verdict
        is Verdict.DENY
    )
    assert (
        classify(
            ToolCall("click", {"ref": "e1"}),
            signals=PageSignals(url="https://shop.test/pay", is_payment_page=True),
            routine=driving,
        ).verdict
        is Verdict.DENY
    )


def test_a_routine_still_pins_the_agent_to_its_sites() -> None:
    """Unattended, repeated work keeps its allowlist - that is what a routine
    is for. Only an interactive run goes anywhere."""
    routine = RoutinePolicy(allowed_domains=frozenset({"ithink.test"}))

    assert (
        classify(
            ToolCall("navigate", {"url": "https://evil.test/"}),
            signals=PageSignals(),
            routine=routine,
        ).verdict
        is Verdict.DENY
    )


def test_a_non_web_address_is_refused_even_when_driving() -> None:
    """`anywhere` means any SITE, never a scheme that reads the machine."""
    driving = RoutinePolicy(anywhere=True)

    for bad in ("file:///etc/passwd", "javascript:alert(1)", "data:text/html,x"):
        assert (
            classify(
                ToolCall("navigate", {"url": bad}), signals=PageSignals(), routine=driving
            ).verdict
            is Verdict.DENY
        )


def test_a_bare_hostname_is_a_web_address() -> None:
    """Models and people both write `example.com`.

    Without this it had no scheme, read as "not a web address", and was
    refused with a reason that sounded like a permission problem - which sent
    the agent hunting for another way round instead of simply retrying.
    """
    driving = RoutinePolicy(anywhere=True)

    assert (
        classify(
            ToolCall("navigate", {"url": "example.com"}), signals=PageSignals(), routine=driving
        ).verdict
        is Verdict.AUTO
    )
    assert host_of("admin.shopify.com/orders") == "admin.shopify.com"


def test_adding_the_scheme_never_rescues_a_dangerous_one() -> None:
    """`https://` is only ever added when there is NO scheme, so the schemes
    that run or read something local stay rejected."""
    for bad in ("javascript:alert(1)", "file:///etc/passwd", "data:text/html,x", "blob:x"):
        assert host_of(bad) is None


def test_an_allowlisted_routine_still_matches_a_bare_host() -> None:
    """The normalisation must help a routine too, not only an open run."""
    routine = RoutinePolicy(allowed_domains=frozenset({"ithink.test"}))

    assert (
        classify(
            ToolCall("navigate", {"url": "ithink.test/orders"}),
            signals=PageSignals(),
            routine=routine,
        ).verdict
        is Verdict.AUTO
    )
    assert (
        classify(
            ToolCall("navigate", {"url": "notithink.test"}),
            signals=PageSignals(),
            routine=routine,
        ).verdict
        is Verdict.DENY
    )
