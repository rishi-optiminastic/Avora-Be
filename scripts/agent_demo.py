"""See the agent's safety core decide things, without a model or a browser.

    uv run python scripts/agent_demo.py

Prints what the policy engine allows, asks about and refuses; how an approval
stops covering an action once the page moves; the whole assembled context with
the cache breakpoint marked; how a 500-row result is capped; what a failure
tells the agent to do next; and why a run may not claim success it cannot
prove.

Nothing here touches the database, the network or a model, so it is safe to
run anywhere and costs nothing. Add rows to `CASES` to probe your own.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import date

from app.core.agent_context import (
    Colleague,
    Layer1Profile,
    Layer3Work,
    MemoryFile,
    TaskBrief,
    assemble,
)
from app.core.agent_policy import (
    PageSignals,
    RoutinePolicy,
    ToolCall,
    action_hash,
    approval_still_valid,
    classify,
)
from app.core.agent_results import (
    Failure,
    ResultBudget,
    RunBudget,
    ToolResult,
    as_text,
    budget_note,
    render,
)
from app.core.agent_verify import CheckResult, Goal, ending_for, expect_equal, verify

ROUTINE = RoutinePolicy(
    allowed_domains=frozenset({"ithink.test"}),
    confirm_steps=frozenset({"book-awb"}),
    pre_approved_steps=frozenset({"download-labels"}),
    allows_download=True,
)

ON_SITE = PageSignals(url="https://ithink.test/orders")


def _at(label: str, role: str = "button") -> PageSignals:
    return PageSignals(url="https://ithink.test/orders", target_label=label, target_role=role)


def _goto(url: str) -> tuple[ToolCall, PageSignals]:
    return ToolCall("navigate", {"url": url}), ON_SITE


CASES: list[tuple[str, ToolCall, PageSignals]] = [
    ("read the page", ToolCall("read_page"), ON_SITE),
    ("type in a filter", ToolCall("type", {"text": "AWB"}), ON_SITE),
    ("click 'Filter by date'", ToolCall("click"), _at("Filter by date")),
    ("click 'Place order'", ToolCall("click"), _at("Place order")),
    ("routine's confirm step", ToolCall("click", step_key="book-awb"), ON_SITE),
    ("pre-approved download", ToolCall("download", step_key="download-labels"), ON_SITE),
    ("pre-approved, but Delete", ToolCall("click", step_key="download-labels"), _at("Delete it")),
    ("go to another site", *_goto("https://evil.test")),
    ("lookalike domain", *_goto("https://notithink.test")),
    ("url with credentials", *_goto("https://ithink.test@evil.test")),
    ("drifted off-allowlist", ToolCall("click"), PageSignals(url="https://evil.test/confirm")),
    (
        "anything on a payment page",
        ToolCall("read_page"),
        PageSignals(url="https://ithink.test/pay", is_payment_page=True),
    ),
    (
        "type a password",
        ToolCall("type", {"text": "hunter2"}),
        PageSignals(url="https://ithink.test/login", targets_password_field=True),
    ),
    ("run javascript", ToolCall("run_javascript", {"code": "x"}), ON_SITE),
    ("a tool it invented", ToolCall("wire_transfer", {"amount": "900000"}), ON_SITE),
    ("close an Avora task", ToolCall("complete_task", {"task_id": "AV-214"}), ON_SITE),
]

MARK = {"auto": "  run ", "approve": " ASK  ", "deny": " DENY "}


def section(title: str) -> None:
    print(f"\n\033[1m{title}\033[0m\n" + "-" * 76)


def show_policy() -> None:
    section("1. POLICY ENGINE - every tool call, decided in code")
    for name, call, signals in CASES:
        decision = classify(call, signals=signals, routine=ROUTINE)
        print(f"{MARK[decision.verdict.value]} {name:<27} {decision.reason}")


def show_approval_binding() -> None:
    section("2. APPROVAL BINDING - a grant covers one exact action")
    call = ToolCall("click", {"ref": "e12"}, step_key="book-awb")
    page = "https://ithink.test/orders/5"
    granted = action_hash(call, page, "screenshot-a")
    other = ToolCall("click", {"ref": "e99"}, step_key="book-awb")
    for label, current in (
        ("same page, same screenshot", action_hash(call, page, "screenshot-a")),
        ("page changed while deciding", action_hash(call, page, "screenshot-b")),
        ("a different button", action_hash(other, page, "screenshot-a")),
    ):
        print(f"  {label:<28} -> still valid: {approval_still_valid(granted, current)}")


def show_context() -> None:
    section("3. CONTEXT - what the model is given, split at the cache breakpoint")
    built = assemble(
        profile=Layer1Profile(
            name="Rashi Chheda",
            job_title="Ops Lead",
            department="Operations",
            manager=Colleague("Akshae Golekar", "Director"),
            direct_reports=(Colleague("Ranjan Ayare", "Executive"),),
            hire_date=date(2025, 6, 1),
            payroll_manager=True,
        ),
        memory=[
            MemoryFile("org", "Never email customers from a personal Gmail.", 8_000),
            MemoryFile("team", "Shipping: Mumbai pickup is Alt Opti; labels go to #ops.", 8_000),
            MemoryFile("person", "I handle Elvora, not 3DPrints.", 4_000),
        ],
        work=Layer3Work(
            task=TaskBrief(title="Ship today's orders", due_on=date(2026, 12, 11)),
            allowed_domains=("ithink.test",),
            plan=("Open iThink", "Download labels"),
        ),
        today=date(2026, 12, 10),
    )
    print(built.system[-560:])
    print("\n  --- cache breakpoint: everything below changes per run ---\n")
    print(built.run_context)
    print(f"\n  tokens: {built.tokens}")
    # Check the whole TITLE, not a word: the team memory legitimately says
    # "Shipping:", so a substring test on "Ship" matches the wrong thing.
    leaked = "Ship today's orders" in built.system
    # "salary" appears in the instructions BECAUSE they forbid the subject, and
    # tenure is a number the plan does put in Layer 1 - so look for money and
    # identifiers, which are the things that must never be there.
    money = re.search(r"[₹$]|\b\d[\d,]{4,}\b|\bCTC\b", built.system)
    profile = built.system.lower().split("## who you are working for")[-1]
    banned = ("payslip", "ctc", "biometric", "screenshot", "appraisal")
    print(f"  task title leaked into the cached half?  {leaked}   <- must be False")
    print(f"  any amount or long identifier anywhere?  {bool(money)}   <- must be False")
    print(
        f"  a forbidden subject in the profile?      "
        f"{any(w in profile for w in banned)}   <- must be False"
    )


def show_results() -> None:
    section("4. TOOL RESULTS - capped in one place; errors are prompts")
    rows = [{"id": i, "title": f"Task {i}"} for i in range(500)]
    big = render(
        ToolResult.success(rows, more="search_tasks(page=2)"),
        ResultBudget(max_tokens=120, max_items=50),
    )
    kept = len(big.data) if isinstance(big.data, list) else 0
    print(f"  500 rows in -> {kept} rows out, truncated={big.truncated}, {big.tokens} tokens")
    print("  " + as_text(big).splitlines()[-1] + "\n")
    failures = [
        (
            Failure.SEMANTIC,
            "No element labelled 'Download labels'.",
            ("Download manifest", "Download invoice"),
        ),
        (Failure.FORBIDDEN, "That domain is not on this run's allowlist.", ()),
        (Failure.AMBIGUOUS, "The response never arrived after the submit.", ()),
    ]
    for failure, message, nearest in failures:
        for line in as_text(render(ToolResult.failed(failure, message, nearest=nearest))).split(
            "\n"
        ):
            print(f"  {line}")
        print()


def show_budget() -> None:
    section("5. BUDGET - what the agent is told each turn")
    for budget in (
        RunBudget(steps_used=10, max_steps=60, seconds_left=900, usd_spent=0.20, max_usd=1.00),
        RunBudget(steps_used=57, max_steps=60, seconds_left=80, usd_spent=0.94, max_usd=1.00),
    ):
        print("  " + budget_note(budget))


def _check_returning(found: object) -> Callable[[], Awaitable[CheckResult]]:
    async def check() -> CheckResult:
        return expect_equal("task status", "done", found)

    return check


async def show_verification() -> None:
    section("6. VERIFICATION - a run may not claim what it cannot prove")
    cases = [
        ("the task really closed", "done"),
        ("it silently did not", "in_progress"),
        ("could not read it back", None),
    ]
    for label, found in cases:
        result = await verify([Goal("task closed", _check_returning(found))])
        ending = ending_for(result, wrote_anything=True).upper()
        print(f"  {label:<26} -> {ending:<13} {result.results[0][1].detail}")
    read_only = await verify([Goal("nothing written", _check_returning(None))])
    print(f"  {'a read-only run':<26} -> {ending_for(read_only, wrote_anything=False).upper()}")


def main() -> None:
    show_policy()
    show_approval_binding()
    show_context()
    show_results()
    show_budget()
    asyncio.run(show_verification())
    print()


if __name__ == "__main__":
    main()
