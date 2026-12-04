"""Payroll — the salary calculator, the org estimate, and HR/Admin-only authz.

The calculator is tested as a pure function (it must reproduce the reference
₹50,000 slip exactly). The API tests prove the wiring and, per CLAUDE §9, that
no one outside HR/Admin can reach org-wide payroll.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, timedelta
from io import BytesIO

import pytest
from httpx import AsyncClient
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.payroll import (
    CalcConfig,
    compute_breakdown,
    days_in_month,
    employer_contributions,
    payable_base_days,
    professional_tax_for,
    prorate_breakdown,
    weekdays_in_month,
    working_days_between,
)
from app.core.payroll_export import _COLUMNS, PayrollExportRow, build_payroll_xlsx
from app.models.employee import Employee, EmployeeStatus, Gender, Role
from app.services.payroll_service import PayrollService
from tests.conftest import _Seed, auth_headers

# ---- pure calculator (the reference ₹50,000 structure, in paise) ----------- #


def test_working_days_per_week_counts_from_monday() -> None:
    # Any 7 consecutive days contain each weekday exactly once, so the count in a
    # full week equals the configured working-days-per-week (weekday-agnostic).
    start = date(2026, 6, 1)
    week = (start, start + timedelta(days=6))
    assert working_days_between(*week, set()) == 5  # default (Mon-Fri)
    assert working_days_between(*week, set(), 6) == 6  # Mon-Sat
    assert working_days_between(*week, set(), 7) == 7  # every day
    # June 2026 has 30 days; wdpw=7 counts them all, and Mon-Sat ≥ Mon-Fri.
    assert len(weekdays_in_month(2026, 6, 7)) == 30
    assert len(weekdays_in_month(2026, 6, 6)) >= len(weekdays_in_month(2026, 6, 5))


def test_breakdown_matches_reference_slip() -> None:
    b = compute_breakdown(50_000_00)  # ₹50,000/mo CTC
    assert b.basic_minor == 15_000_00
    assert b.hra_minor == 7_500_00
    assert b.special_allowance_minor == 25_700_00
    assert b.gross_minor == 48_200_00
    assert b.employer_pf_minor == 1_800_00
    assert b.employee_pf_minor == 1_800_00
    assert b.professional_tax_minor == 200_00
    assert b.total_deduction_minor == 2_000_00
    assert b.net_minor == 46_200_00


def test_breakdown_zero_ctc_is_all_zero() -> None:
    b = compute_breakdown(0)
    assert b.net_minor == 0 and b.gross_minor == 0 and b.basic_minor == 0


def test_breakdown_honours_config_knobs() -> None:
    b = compute_breakdown(50_000_00, CalcConfig(basic_pct=40, professional_tax_minor=0))
    assert b.basic_minor == 20_000_00
    assert b.professional_tax_minor == 0


def test_pf_counts_basic_up_to_25k_and_caps_at_3000() -> None:
    """PF is 12% of Basic, with Basic counted only up to ₹25,000 a month.

    The old ceiling was a ₹15,000 Basic (₹1,800), so anyone above it deducts more
    now: a ₹70,000 CTC pays 12% of its ₹21,000 Basic in full, where it used to
    stop at ₹1,800.
    """
    mid = compute_breakdown(70_000_00)  # Basic ₹21,000 — over the OLD ceiling
    assert mid.basic_minor == 21_000_00
    assert mid.employee_pf_minor == 2_520_00  # 12% in full, not the old ₹1,800

    high = compute_breakdown(1_00_000_00)  # Basic ₹30,000 — over the NEW ceiling
    assert high.basic_minor == 30_000_00
    assert high.employee_pf_minor == 3_000_00  # capped: 12% of ₹25,000
    assert high.employer_pf_minor == 3_000_00  # the employer half matches it
    assert high.gross_minor == 97_000_00  # CTC less the employer half
    assert high.net_minor == 93_800_00  # gross - PF 3,000 - PT 200 (no TDS)

    # The boundary itself, read on Basic rather than on CTC.
    only_basic = CalcConfig(basic_pct=100)
    assert compute_breakdown(24_900_00, only_basic).employee_pf_minor == 2_988_00
    assert compute_breakdown(25_000_00, only_basic).employee_pf_minor == 3_000_00
    assert compute_breakdown(25_100_00, only_basic).employee_pf_minor == 3_000_00

    # The ₹50,000 reference slip sits under the cap, so it is untouched.
    assert compute_breakdown(50_000_00).employee_pf_minor == 1_800_00


def test_professional_tax_exempts_a_woman_earning_25k_or_less() -> None:
    """₹200 a month (₹300 in February), except for a woman on ₹25,000 or less."""
    # Exempt: at the threshold and below it, February included.
    assert professional_tax_for(25_000_00, gender=Gender.FEMALE) == 0
    assert professional_tax_for(10_000_00, gender=Gender.FEMALE) == 0
    assert professional_tax_for(25_000_00, gender=Gender.FEMALE, month=2) == 0

    # One paisa over the threshold is not exempt, and February is still ₹300.
    assert professional_tax_for(25_000_01, gender=Gender.FEMALE) == 200_00
    assert professional_tax_for(30_000_00, gender=Gender.FEMALE, month=2) == 300_00

    # The exemption is hers alone: nobody else gets it at any income.
    for other in (Gender.MALE, Gender.OTHER, None, ""):
        assert professional_tax_for(10_000_00, gender=other) == 200_00
        assert professional_tax_for(10_000_00, gender=other, month=2) == 300_00

    # Gender arrives as free-ish text from the employee row; casing must not
    # decide whether someone is charged ₹200.
    assert professional_tax_for(10_000_00, gender="Female") == 0

    # And it rides the org's configured amounts, not hard-coded ones.
    doubled = CalcConfig(professional_tax_minor=400_00)
    assert professional_tax_for(30_000_00, doubled, gender=Gender.FEMALE) == 400_00


def test_breakdown_applies_the_professional_tax_exemption_on_gross() -> None:
    """The threshold is read on monthly GROSS (CTC less the employer PF half)."""
    # ₹25,000 CTC → gross ₹24,100, under the line.
    exempt = compute_breakdown(25_000_00, gender=Gender.FEMALE)
    assert exempt.gross_minor == 24_100_00
    assert exempt.professional_tax_minor == 0
    assert exempt.net_minor == 23_200_00  # ₹200 more than before

    charged = compute_breakdown(25_000_00, gender=Gender.MALE)
    assert charged.professional_tax_minor == 200_00
    assert charged.net_minor == 23_000_00

    # ₹27,000 CTC → gross ₹26,028, over the line even for her.
    above = compute_breakdown(27_000_00, gender=Gender.FEMALE)
    assert above.gross_minor == 26_028_00
    assert above.professional_tax_minor == 200_00


def test_professional_tax_threshold_ignores_proration() -> None:
    """Unpaid leave must not duck someone under the exemption line.

    Professional tax is a charge on the salary the contract pays, so the band is
    decided on the full month and the amount then stays flat however few days
    were payable - otherwise a woman on ₹30,000 would be refunded her ₹200 in
    any month she worked less than most of it.
    """
    b = compute_breakdown(30_000_00, gender=Gender.FEMALE)
    assert b.gross_minor == 28_920_00  # over ₹25,000 → charged
    assert b.professional_tax_minor == 200_00

    p = prorate_breakdown(b, payable_days=13, total_days=30)
    assert p.gross_minor == 12_532_00  # the MONTH's pay is now under ₹25,000 …
    assert p.professional_tax_minor == 200_00  # … and the charge does not move


def test_prorate_breakdown_matches_reference_sheet() -> None:
    # The reference "Salary Breakdown" sheet: ₹40,000/mo CTC, 26 of 30 days paid.
    b = compute_breakdown(40_000_00)
    assert b.gross_minor == 38_560_00  # full-month gross
    assert b.net_minor == 36_920_00  # full-month net (no TDS at this income)

    p = prorate_breakdown(b, payable_days=26, total_days=30)
    # Earnings + both PF figures scale by 26/30.
    assert p.basic_minor == 10_400_00
    assert p.hra_minor == 5_200_00
    assert p.special_allowance_minor == 17_818_67  # 20,560 * 26/30, to the paise
    assert p.gross_minor == 33_418_67  # displays as ₹33,419 (rounded)
    assert p.employee_pf_minor == 1_248_00
    # Professional tax stays FLAT — it is not attendance-linked.
    assert p.professional_tax_minor == 200_00
    assert p.income_tax_minor == 0
    assert p.total_deduction_minor == 1_448_00
    assert p.net_minor == 31_970_67  # displays as ₹31,971 (rounded)


def test_prorate_breakdown_edges() -> None:
    b = compute_breakdown(40_000_00)
    assert prorate_breakdown(b, 30, 30).net_minor == b.net_minor  # full month
    assert prorate_breakdown(b, 0, 30).gross_minor == 0  # nothing payable
    assert prorate_breakdown(b, 40, 30).net_minor == b.net_minor  # capped at full
    assert prorate_breakdown(b, 10, 0).net_minor == b.net_minor  # no days -> full
    assert days_in_month(2026, 2) == 28 and days_in_month(2026, 6) == 30


# ---- estimate over the org ------------------------------------------------- #

_COMP = {"amount_minor": 50_000_00, "currency": "inr", "period": "monthly"}
_SETTINGS = {
    "pay_day_of_month": 1,
    "currency": "INR",
    "pay_cycle": "monthly",
    "auto_send_enabled": False,
    "recipients": [],
    "basic_pct": 30,
    "hra_pct": 50,
    "pf_pct": 12,
    "pf_cap_minor": 1_800_00,
    "professional_tax_minor": 200_00,
    "professional_tax_feb_minor": 300_00,
    "deduct_income_tax": True,
}


async def test_estimate_computes_slip_and_total(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    await client.put(
        "/api/v1/payroll/settings", json=_SETTINGS, headers=auth_headers(settings, seed.admin)
    )

    resp = await client.get(
        "/api/v1/payroll/estimate?month=2026-06", headers=auth_headers(settings, seed.admin)
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["currency"] == "INR"
    assert body["total_days"] == 30  # June 2026 is a 30-day month
    assert body["working_days"] > 0
    assert body["employee_count"] == len(body["lines"])
    assert body["total_net_minor"] == sum(line["net_minor"] for line in body["lines"])

    report_line = next(line for line in body["lines"] if line["employee_id"] == str(seed.report.id))
    # The full-month slip is independent of attendance and must match the image.
    assert report_line["monthly_ctc_minor"] == 50_000_00
    assert report_line["breakdown"]["net_minor"] == 46_200_00
    assert report_line["missing_compensation"] is False
    # No work sessions seeded -> every working day is loss-of-pay, but weekends and
    # holidays are still paid, so the prorated take-home is a fraction, not zero.
    assert report_line["net_minor"] == report_line["prorated"]["net_minor"]
    assert 0 < report_line["net_minor"] < 46_200_00
    assert report_line["payable_days"] == 30 - report_line["working_days"]

    outsider_line = next(
        line for line in body["lines"] if line["employee_id"] == str(seed.outsider.id)
    )
    assert outsider_line["missing_compensation"] is True
    assert outsider_line["monthly_ctc_minor"] == 0
    assert outsider_line["breakdown"]["net_minor"] == 0


async def test_future_working_days_are_not_charged_as_lop(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """A working day that has not happened yet is never loss-of-pay. For a month
    entirely in the future, an employee with zero attendance incurs zero LOP and is
    paid the full month — no more counting the calendar ahead as 'absent'."""
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    await client.put(
        "/api/v1/payroll/settings", json=_SETTINGS, headers=auth_headers(settings, seed.admin)
    )

    resp = await client.get(
        "/api/v1/payroll/estimate?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    assert resp.status_code == 200
    line = next(line for line in resp.json()["lines"] if line["employee_id"] == str(seed.report.id))
    # The month has working days, but none have elapsed, so none are loss-of-pay.
    assert line["working_days"] > 0
    assert line["elapsed_working_days"] == 0
    assert line["lop_days"] == 0
    assert line["payable_days"] == line["total_days"]
    assert line["net_minor"] == line["breakdown"]["net_minor"]  # full month pay


async def test_estimate_honours_the_professional_tax_exemption(
    client: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    """Gender reaches the calculator from the employee row, not from the request.

    The exemption is worth ₹200 a month to a real person, so the wiring matters as
    much as the arithmetic: the estimate must read `employees.gender` itself. A
    future month keeps attendance out of it (no elapsed working days, so no LOP).
    """
    seed.report.gender = Gender.FEMALE
    await db.commit()
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json={**_COMP, "amount_minor": 25_000_00},  # gross ₹24,100, under the line
        headers=auth_headers(settings, seed.admin),
    )
    await client.put(
        "/api/v1/payroll/settings", json=_SETTINGS, headers=auth_headers(settings, seed.admin)
    )

    resp = await client.get(
        "/api/v1/payroll/estimate?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    assert resp.status_code == 200
    line = next(line for line in resp.json()["lines"] if line["employee_id"] == str(seed.report.id))
    assert line["breakdown"]["gross_minor"] == 24_100_00
    assert line["breakdown"]["professional_tax_minor"] == 0
    assert line["prorated"]["professional_tax_minor"] == 0
    assert line["net_minor"] == 23_200_00

    # The same CTC for a man is charged, which is what proves the gender was read.
    seed.report.gender = Gender.MALE
    await db.commit()
    resp = await client.get(
        "/api/v1/payroll/estimate?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    line = next(line for line in resp.json()["lines"] if line["employee_id"] == str(seed.report.id))
    assert line["breakdown"]["professional_tax_minor"] == 200_00
    assert line["net_minor"] == 23_000_00


async def test_payroll_scheduler_build_service_matches_constructor(db: AsyncSession) -> None:
    """The payroll worker wires PayrollService by hand (not FastAPI DI) and is not
    covered by `mypy app`, so a constructor change can silently break the running
    scheduler (it did: a missing `settings` arg took the worker down). Building the
    service here fails loudly if the wiring and the constructor drift apart."""
    from worker.payroll_scheduler import _build_service

    service = _build_service(db)
    assert isinstance(service, PayrollService)


async def test_hr_can_read_estimate(
    client: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    hr = Employee(
        hr_external_id="hr-person",
        work_email="hr@corp.test",
        full_name="Hank HR",
        role=Role.HR,
        status=EmployeeStatus.ACTIVE,
        is_active=True,
    )
    db.add(hr)
    await db.commit()

    resp = await client.get(
        "/api/v1/payroll/estimate?month=2026-06", headers=auth_headers(settings, hr)
    )
    assert resp.status_code == 200


# ---- excel export ---------------------------------------------------------- #

_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


async def test_export_xlsx_hr_admin_only(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    ok = await client.get(
        "/api/v1/payroll/export?month=2026-06", headers=auth_headers(settings, seed.admin)
    )
    assert ok.status_code == 200
    assert ok.headers["content-type"] == _XLSX_MEDIA_TYPE
    assert ok.content[:2] == b"PK"  # xlsx is a zip archive
    assert "payroll-2026-06.xlsx" in ok.headers["content-disposition"]

    for actor in (seed.report, seed.manager, seed.outsider):
        forbidden = await client.get(
            "/api/v1/payroll/export?month=2026-06", headers=auth_headers(settings, actor)
        )
        assert forbidden.status_code == 403, f"{actor.work_email} must not export payroll"


async def test_export_xlsx_selected_employees_only(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """`employee_ids` narrows the register to a chosen few, and the filename says so."""
    for emp in (seed.report, seed.manager):
        await client.put(
            f"/api/v1/employees/{emp.id}/compensation",
            json=_COMP,
            headers=auth_headers(settings, seed.admin),
        )

    everyone = await client.get(
        "/api/v1/payroll/export?month=2026-06", headers=auth_headers(settings, seed.admin)
    )
    assert everyone.status_code == 200
    assert "payroll-2026-06.xlsx" in everyone.headers["content-disposition"]

    one = await client.get(
        f"/api/v1/payroll/export?month=2026-06&employee_ids={seed.report.id}",
        headers=auth_headers(settings, seed.admin),
    )
    assert one.status_code == 200
    assert one.content[:2] == b"PK"
    # Named after the person, so a one-row register can't be mistaken for the org's.
    slug = re.sub(r"[^a-z0-9]+", "-", seed.report.full_name.lower()).strip("-")
    assert f"payroll-2026-06-{slug}.xlsx" in one.headers["content-disposition"]
    assert _sheet_row_by_name(one.content, seed.report.full_name)
    with pytest.raises(AssertionError):
        _sheet_row_by_name(one.content, seed.manager.full_name)

    two = await client.get(
        f"/api/v1/payroll/export?month=2026-06"
        f"&employee_ids={seed.report.id}&employee_ids={seed.manager.id}",
        headers=auth_headers(settings, seed.admin),
    )
    assert two.status_code == 200
    assert "payroll-2026-06-2-employees.xlsx" in two.headers["content-disposition"]


async def test_export_xlsx_selection_cannot_widen_scope(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """Selecting someone is a filter, not a grant: a non-HR caller is still 403, and
    an id outside the month's lines yields nothing rather than leaking a row."""
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    forbidden = await client.get(
        f"/api/v1/payroll/export?month=2026-06&employee_ids={seed.report.id}",
        headers=auth_headers(settings, seed.manager),
    )
    assert forbidden.status_code == 403

    unknown = await client.get(
        f"/api/v1/payroll/export?month=2026-06&employee_ids={uuid.uuid4()}",
        headers=auth_headers(settings, seed.admin),
    )
    assert unknown.status_code == 404


def _formula_rows(content: bytes) -> dict[str, str]:
    """The Formulas sheet's column table as {heading: formula}."""
    ws = load_workbook(BytesIO(content))["Formulas"]
    rows = [[c.value for c in row] for row in ws.iter_rows(max_col=3)]
    start = next(i for i, r in enumerate(rows) if r[0] == "Column") + 1
    return {str(r[1]): str(r[2]) for r in rows[start:] if r[1]}


def test_register_prints_its_formulas_above_the_headings() -> None:
    """Row 1 is the derivation, row 2 the heading, row 3 the first employee.

    The cross-references are written as the letters of the columns they name, so
    a reader can check `Net Monthly Total Pay` against the two cells it came from
    without leaving the row, and reordering a column cannot leave a caption
    pointing at the wrong one.
    """
    blank: dict[str, object] = {
        name: ("" if kind == "text" else 0) for _h, name, kind, _f in _COLUMNS
    }
    row = PayrollExportRow(**{**blank, "employee_name": "Asha", "basic": 15_000})  # type: ignore[arg-type]
    content = build_payroll_xlsx(
        [row], month_label="December 2026", currency="INR", config=CalcConfig(), total_days=31
    )
    ws = load_workbook(BytesIO(content))["Payrun Employee Salary statemen"]
    captions = {
        str(ws.cell(row=2, column=i).value): ws.cell(row=1, column=i).value
        for i in range(1, len(_COLUMNS) + 1)
    }
    letter = {name: get_column_letter(i) for i, (_h, name, _k, _f) in enumerate(_COLUMNS, start=1)}

    assert ws.cell(row=3, column=4).value == "Asha"  # employees start below both bands
    assert ws.freeze_panes == "A3"
    assert captions["Basic"] == "30% of CTC, x paid / 31"
    assert captions["EPF Contribution"] == "12% of Basic, max 3,000 a month"
    assert captions["Maharashtra Professional Tax"] == (
        "200 a month, 300 in Feb; nil for women on 25,000 or less"
    )
    assert captions["Net Monthly Total Pay"] == (
        f"= {letter['total_earnings']} - {letter['total_deductions']}"
    )
    assert captions["Employee Name"] is None  # nothing to derive, nothing printed


def _formula_sheet_text(content: bytes) -> str:
    ws = load_workbook(BytesIO(content))["Formulas"]
    return "\n".join(
        " | ".join("" if c.value is None else str(c.value) for c in row)
        for row in ws.iter_rows(max_col=3)
    )


async def test_export_carries_a_formula_for_every_column(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """The register ships with its own derivation, column by column.

    HR signs off a number they can re-derive and an auditor asks the same
    question a year later; both used to need an engineer to read the calculator.
    """
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    await client.put(
        "/api/v1/payroll/settings", json=_SETTINGS, headers=auth_headers(settings, seed.admin)
    )
    res = await client.get(
        "/api/v1/payroll/export?month=2026-06", headers=auth_headers(settings, seed.admin)
    )
    wb = load_workbook(BytesIO(res.content))
    assert wb.sheetnames == ["Payrun Employee Salary statemen", "Formulas"]

    register_headers = [c.value for c in wb["Payrun Employee Salary statemen"][2]]
    formulas = _formula_rows(res.content)
    # Every column is explained, and nothing is explained that is not a column.
    assert list(formulas) == register_headers
    assert all(text.strip() for text in formulas.values())

    # The derivations name the real rule, not a restatement of the heading.
    assert "30% of monthly CTC" in formulas["Basic"]
    assert "50% of Basic" in formulas["House Rent Allowance"]
    assert "Base Days less Loss Of Pay" in formulas["Effective Paid Days"]
    assert "less EPS" in formulas["EPF Contribution Employer"]

    body = _formula_sheet_text(res.content)
    assert "June 2026" in body
    # The two rules a reader most often gets wrong, stated outright.
    assert "Professional Tax and Income Tax do NOT scale" in body
    assert "ELAPSED" in body


async def test_formula_sheet_quotes_the_settings_actually_used(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """The sheet is generated from the month's config, so it cannot go stale.

    A derivation written once into a document is wrong the first time somebody
    edits a knob in Settings; this one is re-read from the same object the
    calculator used.
    """
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    tweaked = {**_SETTINGS, "basic_pct": 45, "pf_cap_minor": 3_000_00}
    await client.put(
        "/api/v1/payroll/settings", json=tweaked, headers=auth_headers(settings, seed.admin)
    )
    res = await client.get(
        "/api/v1/payroll/export?month=2026-06", headers=auth_headers(settings, seed.admin)
    )
    formulas = _formula_rows(res.content)
    assert "45% of monthly CTC" in formulas["Basic"]
    assert "3,000" in formulas["EPF Contribution"]

    body = _formula_sheet_text(res.content)
    # The cap is also shown as the Basic it stops at, the way the policy words it.
    assert "25,000 Basic" in body
    # And the professional-tax exemption is spelled out where HR will look for it.
    assert "NIL for a female employee" in body


async def test_interns_pay_no_provident_fund_but_still_pay_professional_tax(
    client: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    """PF comes off interns by ROLE, not by a flag somebody has to remember.

    Switching PF off lifts take-home by roughly twice the PF figure: the employer
    half is no longer carved out of CTC (so gross rises to CTC) and the employee
    half is no longer deducted. Professional tax is untouched.
    """
    seed.report.role = Role.INTERN
    await db.commit()
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    await client.put(
        "/api/v1/payroll/settings", json=_SETTINGS, headers=auth_headers(settings, seed.admin)
    )
    resp = await client.get(
        "/api/v1/payroll/estimate?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    line = next(line for line in resp.json()["lines"] if line["employee_id"] == str(seed.report.id))
    b = line["breakdown"]
    assert b["employee_pf_minor"] == 0
    assert b["employer_pf_minor"] == 0
    assert b["gross_minor"] == 50_000_00  # nothing carved out of CTC
    assert b["professional_tax_minor"] == 200_00  # still charged
    assert b["net_minor"] == 49_800_00  # vs 46,200 with PF on


def _sheet_row_by_name(content: bytes, name: str) -> dict[str, object]:
    """Load the register and return the {header: value} row for one employee."""
    ws = load_workbook(BytesIO(content)).active
    assert ws is not None
    headers = [c.value for c in ws[2]]
    for row in ws.iter_rows(min_row=3, values_only=True):
        cells = dict(zip(headers, row, strict=False))
        if cells.get("Employee Name") == name:
            return cells
    raise AssertionError(f"{name} not in export")


def test_employer_contributions_reference_split() -> None:
    # Basic ₹15,000 (the ₹50k structure): the employer 12% splits per the register.
    er = employer_contributions(15_000_00, 1_800_00)
    assert er.eps_minor == 1_250_00  # 8.33% of ₹15k ceiling, capped at ₹1,250
    assert er.epf_employer_minor == 550_00  # employee PF (1800) minus EPS (1250)
    assert er.edli_minor == 75_00  # 0.5% of ₹15k
    assert er.admin_minor == 75_00  # 0.5% of Basic
    assert er.total_minor == 1_950_00
    # A ₹9,870 basic (below the ceiling): everything scales off actual basic.
    low = employer_contributions(9_870_00, 1_184_00)
    assert low.eps_minor == round(9_870_00 * 8.33 / 100)
    assert low.epf_employer_minor == 1_184_00 - low.eps_minor
    # A ₹30,000 basic, where the ₹3,000 PF cap bites. Raising the PF ceiling to a
    # ₹25,000 Basic moves ONLY the EPF remainder: pension (EPS) and insurance
    # (EDLI) are still legislated against ₹15,000, so they do not budge, and the
    # extra ₹1,200 of employer PF lands entirely in EPF.
    high = employer_contributions(30_000_00, 3_000_00)
    assert high.eps_minor == 1_250_00  # unchanged by the higher ceiling
    assert high.edli_minor == 75_00  # likewise 0.5% of ₹15,000, not of ₹30,000
    assert high.epf_employer_minor == 1_750_00  # 3,000 - 1,250
    assert high.admin_minor == 150_00  # 0.5% of Basic, which is uncapped
    assert high.total_minor == 3_225_00


async def test_export_register_columns_and_consistency(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    res = await client.get(
        "/api/v1/payroll/export?month=2026-06", headers=auth_headers(settings, seed.admin)
    )
    ws = load_workbook(BytesIO(res.content)).active
    assert ws is not None
    headers = [c.value for c in ws[2]]
    assert len(headers) == 41
    assert headers[0] == "Period"
    # The three pay columns close the sheet, in the order finance reads them.
    assert headers[-3:] == ["Net Monthly Total Pay", "Reimbursement Pay", "Total Pay"]

    row = _sheet_row_by_name(res.content, "Remy Report")
    assert row["Period"] == "June 2026"
    assert row["Payroll Type"] == "Regular Payroll"
    assert row["CTC Amount(Per Annum)"] == 600000  # 50,000 x 12
    assert row["Base Days"] == 30
    # The register is internally consistent regardless of how much LOP applies.
    assert row["Effective Paid Days"] == 30 - row["Loss Of Pay"]
    assert (
        row["EPF Contribution Employer"]
        == row["EPF Contribution"] - row["EPS Contribution Employer"]
    )
    assert row["Total Employer Contributions"] == (
        row["EPF Contribution Employer"]
        + row["EPS Contribution Employer"]
        + row["Employer EDLI Contribution Employer"]
        + row["Employer EPF Admin Charges Employer"]
    )
    assert row["Total Deductions"] == (
        row["EPF Contribution"] + row["Income Tax"] + row["Maharashtra Professional Tax"]
    )
    assert row["Net Monthly Total Pay"] == row["Gross Pay"] - row["Total Deductions"]
    assert row["Reimbursement Pay"] == 0  # none approved yet
    # Nothing to repay, so the total is the salary and the columns still add up.
    assert row["Total Pay"] == row["Net Monthly Total Pay"]


async def test_live_payslip_pdf_self_or_hr_admin(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    url = "/api/v1/payroll/me/pdf?month=2026-06"

    # HR/Admin generate anyone's live PDF before release (a preview).
    theirs = await client.get(
        f"{url}&employee_id={seed.report.id}", headers=auth_headers(settings, seed.admin)
    )
    assert theirs.status_code == 200
    assert theirs.content[:4] == b"%PDF"

    # The individual can't generate their own until the month is released.
    early = await client.get(url, headers=auth_headers(settings, seed.report))
    assert early.status_code == 404
    await client.post(
        "/api/v1/payroll/finalize?month=2026-06", headers=auth_headers(settings, seed.admin)
    )
    mine = await client.get(url, headers=auth_headers(settings, seed.report))
    assert mine.status_code == 200, mine.text
    assert mine.content[:4] == b"%PDF"
    assert "payslip-2026-06.pdf" in mine.headers["content-disposition"]

    # A manager or unrelated employee cannot generate someone else's (need-to-know).
    for actor in (seed.manager, seed.outsider):
        denied = await client.get(
            f"{url}&employee_id={seed.report.id}", headers=auth_headers(settings, actor)
        )
        assert denied.status_code == 403, f"{actor.work_email} must not generate another's payslip"


async def test_export_includes_approved_reimbursement(
    client: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    # Report submits a ₹500 claim for June; manager then HR approve it.
    claim = await client.post(
        "/api/v1/reimbursements",
        json={
            "amount_minor": 500_00,
            "category": "travel",
            "description": "June cab",
            "expense_date": "2026-06-10",
        },
        headers=auth_headers(settings, seed.report),
    )
    assert claim.status_code == 201, claim.text
    rid = claim.json()["id"]
    await client.post(
        f"/api/v1/reimbursements/{rid}/manager-decision",
        json={"approve": True},
        headers=auth_headers(settings, seed.manager),
    )
    # HR, not Admin: reimbursement approval is HR's (and payroll-grant holders'),
    # since a claim is personal spending data.
    reviewer = Employee(
        hr_external_id="hr-export-reviewer",
        work_email="export-reviewer@corp.test",
        full_name="Hana HR",
        role=Role.HR,
        status=EmployeeStatus.ACTIVE,
        is_active=True,
    )
    db.add(reviewer)
    await db.commit()
    approved = await client.post(
        f"/api/v1/reimbursements/{rid}/hr-decision",
        json={"approve": True},
        headers=auth_headers(settings, reviewer),
    )
    assert approved.status_code == 200, approved.text

    res = await client.get(
        "/api/v1/payroll/export?month=2026-06", headers=auth_headers(settings, seed.admin)
    )
    row = _sheet_row_by_name(res.content, "Remy Report")
    assert row["Reimbursement Pay"] == 500
    # Reported in its own column AND added into what gets paid, without being
    # mistaken for salary.
    assert row["Total Pay"] == row["Net Monthly Total Pay"] + 500


# ---- authorization: payroll is HR/Admin only (CLAUDE §9) ------------------- #


async def test_estimate_forbidden_for_non_hr_admin(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    for actor in (seed.report, seed.manager, seed.outsider):
        resp = await client.get(
            "/api/v1/payroll/estimate?month=2026-06", headers=auth_headers(settings, actor)
        )
        assert resp.status_code == 403, f"{actor.work_email} should not read payroll"


async def test_settings_and_send_forbidden_for_non_hr_admin(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    get_settings = await client.get(
        "/api/v1/payroll/settings", headers=auth_headers(settings, seed.manager)
    )
    assert get_settings.status_code == 403

    put_settings = await client.put(
        "/api/v1/payroll/settings", json=_SETTINGS, headers=auth_headers(settings, seed.manager)
    )
    assert put_settings.status_code == 403

    send = await client.post(
        "/api/v1/payroll/send?month=2026-06", headers=auth_headers(settings, seed.report)
    )
    assert send.status_code == 403

    runs = await client.get("/api/v1/payroll/runs", headers=auth_headers(settings, seed.outsider))
    assert runs.status_code == 403


# ---- send digest ----------------------------------------------------------- #


async def test_send_requires_recipients_then_records_run(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    # No recipients configured yet -> a helpful 422, not a silent no-op.
    empty = await client.post(
        "/api/v1/payroll/send?month=2026-06", headers=auth_headers(settings, seed.admin)
    )
    assert empty.status_code == 422

    await client.put(
        "/api/v1/payroll/settings",
        json={**_SETTINGS, "recipients": ["finance@corp.test", "hr@corp.test"]},
        headers=auth_headers(settings, seed.admin),
    )
    sent = await client.post(
        "/api/v1/payroll/send?month=2026-06", headers=auth_headers(settings, seed.admin)
    )
    assert sent.status_code == 200
    run = sent.json()
    assert run["period_month"] == "2026-06"
    assert run["source"] == "manual"
    assert run["recipients"] == ["finance@corp.test", "hr@corp.test"]

    runs = await client.get("/api/v1/payroll/runs", headers=auth_headers(settings, seed.admin))
    assert runs.status_code == 200
    assert any(r["period_month"] == "2026-06" for r in runs.json())


async def test_approved_reimbursement_lands_in_the_payroll_breakdown(
    client: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    """An approved claim is paid with that month's salary, so it must be visible
    on the line — not only in the register export.

    It is added AFTER PF and tax and stays out of `prorated`: repaying an expense
    is not earnings and must never inflate gross or be taxed.
    """
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    month = date.today().strftime("%Y-%m")

    before = await client.get(
        f"/api/v1/payroll/estimate?month={month}", headers=auth_headers(settings, seed.admin)
    )
    assert before.status_code == 200, before.text
    base = next(r for r in before.json()["lines"] if r["employee_id"] == str(seed.report.id))
    assert base["reimbursement_minor"] == 0

    claim = await client.post(
        "/api/v1/reimbursements",
        json={
            "amount_minor": 500_00,
            "category": "travel",
            "description": "Client cab",
            "expense_date": date.today().isoformat(),
        },
        headers=auth_headers(settings, seed.report),
    )
    assert claim.status_code == 201, claim.text
    rid = claim.json()["id"]
    await client.post(
        f"/api/v1/reimbursements/{rid}/manager-decision",
        json={"approve": True},
        headers=auth_headers(settings, seed.manager),
    )
    reviewer = Employee(
        hr_external_id="hr-breakdown-reviewer",
        work_email="breakdown-reviewer@corp.test",
        full_name="Hana HR",
        role=Role.HR,
        status=EmployeeStatus.ACTIVE,
        is_active=True,
    )
    db.add(reviewer)
    await db.commit()
    approved = await client.post(
        f"/api/v1/reimbursements/{rid}/hr-decision",
        json={"approve": True},
        headers=auth_headers(settings, reviewer),
    )
    assert approved.status_code == 200, approved.text

    after = await client.get(
        f"/api/v1/payroll/estimate?month={month}", headers=auth_headers(settings, seed.admin)
    )
    line = next(r for r in after.json()["lines"] if r["employee_id"] == str(seed.report.id))
    assert line["reimbursement_minor"] == 500_00
    assert line["net_minor"] == base["net_minor"] + 500_00
    # Untouched: taxes and PF are computed on salary alone.
    assert line["prorated"]["gross_minor"] == base["prorated"]["gross_minor"]
    assert line["prorated"]["employee_pf_minor"] == base["prorated"]["employee_pf_minor"]


# --- month of joining -------------------------------------------------------- #
def test_payroll_window_starts_at_the_hire_date_only_in_the_joining_month() -> None:
    from app.core.payroll import payroll_window

    # Joined mid-August: on the payroll for 15-31 Aug = 17 of 31 days.
    assert payroll_window(2026, 8, date(2026, 8, 15)) == (date(2026, 8, 15), date(2026, 8, 31))
    assert payable_base_days(2026, 8, date(2026, 8, 15)) == 17

    # Every later month is whole, and so is a month before nothing changed.
    assert payable_base_days(2026, 9, date(2026, 8, 15)) == 30
    assert payable_base_days(2026, 8, None) == 31
    assert payable_base_days(2026, 8, date(2020, 1, 1)) == 31


def test_payable_base_days_handles_every_month_length() -> None:
    """30/31, and February in both a leap and a common year."""
    assert payable_base_days(2026, 2, None) == 28  # common year
    assert payable_base_days(2028, 2, None) == 29  # leap year
    assert payable_base_days(2026, 4, None) == 30
    assert payable_base_days(2026, 1, None) == 31
    # Joining on the last day earns exactly one day, in any month length.
    assert payable_base_days(2026, 2, date(2026, 2, 28)) == 1
    assert payable_base_days(2026, 4, date(2026, 4, 30)) == 1
    # Joining on the 1st is a whole month, not a day short.
    assert payable_base_days(2026, 6, date(2026, 6, 1)) == 30
    # Not joined yet this month → nothing is payable.
    assert payable_base_days(2026, 5, date(2026, 7, 1)) == 0


async def test_a_mid_month_joiner_is_not_paid_for_the_days_before_they_joined(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The bug: LOP only ever lands on WORKING days, so the weekends sitting before
    a mid-month start date were silently paid — a 15 Aug joiner collected the 1st,
    2nd, 8th and 9th. The payable base now starts at the hire date."""
    # A future month, so nothing has elapsed and no real absence can muddy the
    # arithmetic — this isolates the joining window itself.
    person = await db.get(Employee, seed.report.id)
    assert person is not None
    person.hire_date = date(2099, 6, 15)
    await db.commit()

    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    await client.put(
        "/api/v1/payroll/settings", json=_SETTINGS, headers=auth_headers(settings, seed.admin)
    )

    resp = await client.get(
        "/api/v1/payroll/estimate?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    assert resp.status_code == 200, resp.text
    line = next(line for line in resp.json()["lines"] if line["employee_id"] == str(seed.report.id))

    assert line["total_days"] == 30  # June is still a 30-day month...
    assert line["payable_days"] == 16  # ...but only 15-30 June is theirs
    assert line["lop_days"] == 0  # and nothing before the 15th is absence

    # Paid 16/30 of the month, not the whole thing — the old behaviour paid all 30,
    # because the weekends before the 15th were never eligible for loss-of-pay.
    full = line["breakdown"]["gross_minor"]
    assert line["prorated"]["gross_minor"] == round(full * 16 / 30)
    assert line["prorated"]["gross_minor"] < full

    # Working days are scoped to their window too, so the slip reads truthfully.
    assert line["working_days"] == working_days_between(
        date(2099, 6, 15), date(2099, 6, 30), set(), 5
    )


async def test_someone_already_on_the_roster_is_unaffected(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The joining-month rule must not touch anyone else's slip."""
    person = await db.get(Employee, seed.report.id)
    assert person is not None
    person.hire_date = date(2020, 1, 6)
    await db.commit()

    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    await client.put(
        "/api/v1/payroll/settings", json=_SETTINGS, headers=auth_headers(settings, seed.admin)
    )

    resp = await client.get(
        "/api/v1/payroll/estimate?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    line = next(line for line in resp.json()["lines"] if line["employee_id"] == str(seed.report.id))
    assert line["payable_days"] == line["total_days"] == 30
    assert line["net_minor"] == line["breakdown"]["net_minor"]


async def test_the_register_pays_a_joiner_a_part_month_too(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The Excel register is the file that actually gets paid, and it prorates on a
    fixed 30-day base of its own. That base has to shrink to the joining window too,
    or the screen shows a part month while the payrun hands over a full one."""
    person = await db.get(Employee, seed.report.id)
    assert person is not None
    person.hire_date = date(2099, 6, 15)  # 16 of June's 30 days
    await db.commit()

    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    await client.put(
        "/api/v1/payroll/settings", json=_SETTINGS, headers=auth_headers(settings, seed.admin)
    )

    resp = await client.get(
        "/api/v1/payroll/export?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    assert resp.status_code == 200, resp.text
    sheet = load_workbook(BytesIO(resp.content)).active
    assert sheet is not None
    header = [c.value for c in sheet[2]]
    rows = {
        r[header.index("Employee Name")]: r for r in sheet.iter_rows(min_row=3, values_only=True)
    }
    row = rows[seed.report.full_name]

    base = row[header.index("Base Days")]
    paid = row[header.index("Effective Paid Days")]
    # 30 x 16/30 = 16 base days, none lost — a part month, not 30.
    assert base == pytest.approx(16.0)
    assert paid == pytest.approx(16.0)
    assert row[header.index("Loss Of Pay")] == pytest.approx(0.0)

    # The day columns being right is not the point — the MONEY has to be right.
    # (A denominator slip here once produced a ratio above 1, which clamped back
    # to a full month while these day columns still read 16.)
    full_month_gross = row[header.index("Gross Amount(Per Annum)")] / 12
    assert row[header.index("Gross Pay")] == pytest.approx(full_month_gross * 16 / 30, rel=0.01)
    assert row[header.index("Gross Pay")] < full_month_gross


async def test_the_register_still_gives_everyone_else_a_full_30_day_base(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The joining-month rule must not disturb the register's own convention."""
    person = await db.get(Employee, seed.report.id)
    assert person is not None
    person.hire_date = date(2020, 1, 6)
    await db.commit()

    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    await client.put(
        "/api/v1/payroll/settings", json=_SETTINGS, headers=auth_headers(settings, seed.admin)
    )

    resp = await client.get(
        "/api/v1/payroll/export?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    sheet = load_workbook(BytesIO(resp.content)).active
    assert sheet is not None
    header = [c.value for c in sheet[2]]
    rows = {
        r[header.index("Employee Name")]: r for r in sheet.iter_rows(min_row=3, values_only=True)
    }
    row = rows[seed.report.full_name]
    assert row[header.index("Base Days")] == pytest.approx(30.0)
    # And a whole month's money, not a fraction of one.
    assert row[header.index("Gross Pay")] == pytest.approx(
        row[header.index("Gross Amount(Per Annum)")] / 12, rel=0.01
    )


async def test_someone_who_has_not_joined_yet_is_paid_nothing_anywhere(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """A hire date after the month means a zero-day window. `attendance_ratio`
    reads a zero denominator as "no information — pay the full month", which is
    the exact opposite of what it means here, so both the estimate and the
    register must be checked, not just one."""
    person = await db.get(Employee, seed.report.id)
    assert person is not None
    person.hire_date = date(2099, 9, 1)  # joins in September
    await db.commit()

    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    await client.put(
        "/api/v1/payroll/settings", json=_SETTINGS, headers=auth_headers(settings, seed.admin)
    )

    est = await client.get(
        "/api/v1/payroll/estimate?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    line = next(r for r in est.json()["lines"] if r["employee_id"] == str(seed.report.id))
    assert line["payable_base_days"] == 0
    assert line["payable_days"] == 0
    assert line["prorated"]["gross_minor"] == 0

    export = await client.get(
        "/api/v1/payroll/export?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    sheet = load_workbook(BytesIO(export.content)).active
    assert sheet is not None
    header = [c.value for c in sheet[2]]
    rows = {
        r[header.index("Employee Name")]: r for r in sheet.iter_rows(min_row=3, values_only=True)
    }
    row = rows[seed.report.full_name]
    assert row[header.index("Base Days")] == pytest.approx(0.0)
    assert row[header.index("Gross Pay")] == pytest.approx(0.0)


async def _override_payable_days(
    client: AsyncClient, settings: Settings, seed: _Seed, *, month: str, days: float
) -> None:
    resp = await client.post(
        "/api/v1/payroll/adjustments",
        json={
            "employee_id": str(seed.report.id),
            "period_month": month,
            "kind": "override",
            "target": "payable_days",
            "label": "Agreed paid days",
            "amount_minor": int(days * 100),
        },
        headers=auth_headers(settings, seed.admin),
    )
    assert resp.status_code in (200, 201), resp.text


async def test_editing_payable_days_moves_the_money_on_screen_and_in_the_register(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """Changing payable days must restate the pay everywhere it is shown, not just
    the day counter — the estimate, the prorated breakdown, the net, and the Excel
    register that is actually paid from."""
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    await client.put(
        "/api/v1/payroll/settings", json=_SETTINGS, headers=auth_headers(settings, seed.admin)
    )
    await _override_payable_days(client, settings, seed, month="2099-06", days=15.0)

    est = await client.get(
        "/api/v1/payroll/estimate?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    line = next(r for r in est.json()["lines"] if r["employee_id"] == str(seed.report.id))
    assert line["payable_days"] == 15.0
    assert line["lop_days"] == 15.0  # base 30 - 15 paid
    # Half a month of days must be half a month of money.
    full = line["breakdown"]["gross_minor"]
    assert line["prorated"]["gross_minor"] == round(full * 15 / 30)
    assert line["net_minor"] < line["breakdown"]["net_minor"]

    export = await client.get(
        "/api/v1/payroll/export?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    sheet = load_workbook(BytesIO(export.content)).active
    assert sheet is not None
    header = [c.value for c in sheet[2]]
    rows = {
        r[header.index("Employee Name")]: r for r in sheet.iter_rows(min_row=3, values_only=True)
    }
    row = rows[seed.report.full_name]
    assert row[header.index("Effective Paid Days")] == pytest.approx(15.0)
    assert row[header.index("Gross Pay")] == pytest.approx(
        row[header.index("Gross Amount(Per Annum)")] / 12 * 15 / 30, rel=0.01
    )


async def test_editing_payable_days_for_a_joiner_stays_inside_their_window(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """For a mid-month joiner the override is read against THEIR window, not the
    month: 10 paid days out of 16 is 6 unpaid, not 20."""
    person = await db.get(Employee, seed.report.id)
    assert person is not None
    person.hire_date = date(2099, 6, 15)  # 16 of June's 30 days
    await db.commit()

    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    await client.put(
        "/api/v1/payroll/settings", json=_SETTINGS, headers=auth_headers(settings, seed.admin)
    )
    await _override_payable_days(client, settings, seed, month="2099-06", days=10.0)

    est = await client.get(
        "/api/v1/payroll/estimate?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    line = next(r for r in est.json()["lines"] if r["employee_id"] == str(seed.report.id))
    assert line["payable_base_days"] == 16
    assert line["payable_days"] == 10.0
    assert line["lop_days"] == 6.0  # 16 - 10, NOT 30 - 10
    full = line["breakdown"]["gross_minor"]
    assert line["prorated"]["gross_minor"] == round(full * 10 / 30)


async def test_a_payable_days_override_above_the_window_is_capped_not_negative(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """Asking for more paid days than exist can only ever mean "all of them" —
    never negative loss-of-pay, which would quietly pay more than a full month."""
    person = await db.get(Employee, seed.report.id)
    assert person is not None
    person.hire_date = date(2099, 6, 15)
    await db.commit()

    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,
        headers=auth_headers(settings, seed.admin),
    )
    await _override_payable_days(client, settings, seed, month="2099-06", days=99.0)

    est = await client.get(
        "/api/v1/payroll/estimate?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    line = next(r for r in est.json()["lines"] if r["employee_id"] == str(seed.report.id))
    assert line["lop_days"] == 0.0
    assert line["payable_days"] == 16.0  # capped at their window
    full = line["breakdown"]["gross_minor"]
    assert line["prorated"]["gross_minor"] == round(full * 16 / 30)


# --- per-employee Provident Fund -------------------------------------------- #
def test_switching_pf_off_removes_it_from_both_sides_of_the_slip() -> None:
    """PF sits on BOTH sides: the employer share is carved out of CTC to reach
    gross, and the employee share is deducted from it. Switching it off must undo
    both, so take-home rises by about twice the PF figure, not once."""
    on = compute_breakdown(50_000_00, CalcConfig(), month=6)
    off = compute_breakdown(50_000_00, CalcConfig(deduct_pf=False), month=6)

    assert on.employee_pf_minor == 1_800_00
    assert on.employer_pf_minor == 1_800_00
    assert on.gross_minor == 48_200_00  # CTC less employer PF
    assert on.net_minor == 46_200_00

    assert off.employee_pf_minor == 0
    assert off.employer_pf_minor == 0
    assert off.gross_minor == 50_000_00  # the whole CTC is now gross
    assert off.net_minor == 49_800_00
    assert off.net_minor - on.net_minor == 2 * on.employee_pf_minor

    # Basic and HRA are shares of CTC, so they must not move.
    assert off.basic_minor == on.basic_minor
    assert off.hra_minor == on.hra_minor
    # Professional tax is statutory and unaffected either way.
    assert off.professional_tax_minor == on.professional_tax_minor


async def test_pf_can_be_turned_off_for_one_employee_without_touching_anyone_else(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """The switch lives on the person's compensation record, so it must change
    only their line — and it must reach the register, not just the screen."""
    for who in (seed.report, seed.manager):
        await client.put(
            f"/api/v1/employees/{who.id}/compensation",
            json=_COMP,
            headers=auth_headers(settings, seed.admin),
        )
    await client.put(
        "/api/v1/payroll/settings", json=_SETTINGS, headers=auth_headers(settings, seed.admin)
    )

    # Same payload, PF switched off — for the report only.
    off = await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json={**_COMP, "pf_enabled": False},
        headers=auth_headers(settings, seed.admin),
    )
    assert off.status_code in (200, 201), off.text
    assert off.json()["pf_enabled"] is False

    est = await client.get(
        "/api/v1/payroll/estimate?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    lines = {r["employee_id"]: r for r in est.json()["lines"]}
    exempt = lines[str(seed.report.id)]
    normal = lines[str(seed.manager.id)]

    assert exempt["breakdown"]["employee_pf_minor"] == 0
    assert exempt["breakdown"]["employer_pf_minor"] == 0
    assert normal["breakdown"]["employee_pf_minor"] > 0  # unchanged for everyone else
    assert exempt["breakdown"]["gross_minor"] > normal["breakdown"]["gross_minor"]
    assert exempt["net_minor"] > normal["net_minor"]

    # The register is what actually gets paid, so it has to agree.
    export = await client.get(
        "/api/v1/payroll/export?month=2099-06", headers=auth_headers(settings, seed.admin)
    )
    sheet = load_workbook(BytesIO(export.content)).active
    assert sheet is not None
    header = [c.value for c in sheet[2]]
    rows = {
        r[header.index("Employee Name")]: r for r in sheet.iter_rows(min_row=3, values_only=True)
    }
    epf = header.index("EPF Contribution")
    assert rows[seed.report.full_name][epf] == pytest.approx(0.0)
    assert rows[seed.manager.full_name][epf] > 0

    # And no employer side either. EPS, EDLI and the admin charge are all shares
    # of Basic, so they do not fall out of a zero employee PF on their own: the
    # register read `deduct_pf` off the ORG config, which is always on, and
    # billed all three against every no-PF contract (₹2,075 a month on a
    # ₹1,50,000 Basic). Employer EPF alone was already zero, which hid it.
    employer_columns = (
        "EPF Contribution Employer",
        "EPS Contribution Employer",
        "Employer EDLI Contribution Employer",
        "Employer EPF Admin Charges Employer",
        "Total Employer Contributions",
    )
    for column in employer_columns:
        assert rows[seed.report.full_name][header.index(column)] == pytest.approx(0.0), column
    # Everyone else still carries the full employer side.
    assert rows[seed.manager.full_name][header.index("Total Employer Contributions")] > 0


async def test_pf_defaults_to_on_when_the_field_is_omitted(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """An older client that doesn't send the field must never switch PF off."""
    resp = await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation",
        json=_COMP,  # no pf_enabled key at all
        headers=auth_headers(settings, seed.admin),
    )
    assert resp.status_code in (200, 201), resp.text
    assert resp.json()["pf_enabled"] is True


async def test_exporting_the_whole_org_does_not_overflow_the_audit_log(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The export records exactly whose bank details left the system, and that
    audit write happens inside the request — so an oversized target killed the
    export itself. Seventeen employees' ids are ~630 characters; the column used
    to hold 256, and HR just saw "export failed"."""
    people = [
        Employee(
            hr_external_id=f"bulk-{i}",
            work_email=f"bulk{i}@acme.com",
            full_name=f"Bulk Person {i}",
            role=Role.EXECUTIVE,
            status=EmployeeStatus.ACTIVE,
            is_active=True,
        )
        for i in range(20)
    ]
    db.add_all(people)
    await db.commit()

    headers = auth_headers(settings, seed.admin)
    for person in people:
        await client.put(f"/api/v1/employees/{person.id}/compensation", json=_COMP, headers=headers)
    await client.put("/api/v1/payroll/settings", json=_SETTINGS, headers=headers)

    # Whole-org export.
    everyone = await client.get("/api/v1/payroll/export?month=2099-06", headers=headers)
    assert everyone.status_code == 200, everyone.text
    assert everyone.content.startswith(b"PK")  # a real xlsx

    # And an explicit selection of all of them, which is what actually broke:
    # 20 ids concatenated is far past the old 256-character ceiling.
    query = "&".join(f"employee_id={p.id}" for p in people)
    selected = await client.get(f"/api/v1/payroll/export?month=2099-06&{query}", headers=headers)
    assert selected.status_code == 200, selected.text
    assert selected.content.startswith(b"PK")


def test_the_export_audit_scope_names_who_without_growing_unbounded() -> None:
    """Small selections are enumerated so the log is readable; large ones collapse
    to a count plus a digest, which still tells two different selections apart."""
    from app.services.payroll_service import _export_audit_scope

    ids = [uuid.uuid4() for _ in range(20)]

    # A whole-org export and a one-person export must never look alike.
    assert _export_audit_scope(None, ids).startswith("all:")
    assert _export_audit_scope(ids[:1], ids[:1]) == str(ids[0])

    small = _export_audit_scope(ids[:5], ids[:5])
    assert small.count(",") == 4  # every id named

    big = _export_audit_scope(ids, ids)
    assert big.startswith("selected:20:")
    assert len(big) < 256  # the ceiling that used to break the export
    # A different selection of the same size is still distinguishable.
    other = [uuid.uuid4() for _ in range(20)]
    assert _export_audit_scope(other, other) != big


async def test_the_register_reports_exactly_what_the_screen_shows(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The screen is what HR approves; the Excel is what finance pays from. They
    used to be computed twice, on different bases, and disagreed in production:
    an approved reimbursement sat in its own column but was left out of Net Pay,
    and a 31-day month prorated on 30 days moved everyone by a few hundred rupees.

    One calculation now, formatted twice. This asserts that per employee AND in
    total, so a future refactor cannot quietly reintroduce a second one.
    """
    headers = auth_headers(settings, seed.admin)
    for who in (seed.report, seed.manager):
        await client.put(f"/api/v1/employees/{who.id}/compensation", json=_COMP, headers=headers)
    await client.put("/api/v1/payroll/settings", json=_SETTINGS, headers=headers)

    # A reimbursement on one person: the exact shape that broke the register.
    claim = await client.post(
        "/api/v1/reimbursements",
        json={
            "amount_minor": 7_193_00,
            "category": "travel",
            "description": "Bhiwandi warehouse visit",
            "expense_date": date.today().isoformat(),
        },
        headers=auth_headers(settings, seed.report),
    )
    assert claim.status_code == 201, claim.text
    rid = claim.json()["id"]
    await client.post(
        f"/api/v1/reimbursements/{rid}/manager-decision",
        json={"approve": True},
        headers=auth_headers(settings, seed.manager),
    )
    hr = Employee(
        hr_external_id="hr-parity",
        work_email="parity-hr@corp.test",
        full_name="Hazel HR",
        role=Role.HR,
        status=EmployeeStatus.ACTIVE,
        is_active=True,
    )
    db.add(hr)
    await db.commit()
    month = date.today().strftime("%Y-%m")
    approved = await client.post(
        f"/api/v1/reimbursements/{rid}/hr-decision",
        json={"approve": True, "settlement_month": month},
        headers=auth_headers(settings, hr),
    )
    assert approved.status_code == 200, approved.text

    est = await client.get(f"/api/v1/payroll/estimate?month={month}", headers=headers)
    assert est.status_code == 200, est.text
    on_screen = {line["name"]: line["net_minor"] for line in est.json()["lines"]}

    export = await client.get(f"/api/v1/payroll/export?month={month}", headers=headers)
    assert export.status_code == 200, export.text
    sheet = load_workbook(BytesIO(export.content)).active
    assert sheet is not None
    header = [c.value for c in sheet[2]]
    name_i = header.index("Employee Name")
    # `net_minor` on screen already includes the approved reimbursement, so the
    # column that has to match it is the total, not salary alone.
    net_i = header.index("Total Pay")
    reimb_i = header.index("Reimbursement Pay")
    salary_i = header.index("Net Monthly Total Pay")

    rows = {r[name_i]: r for r in sheet.iter_rows(min_row=3, values_only=True) if r[name_i]}
    for name, net_minor in on_screen.items():
        assert name in rows, f"{name} missing from the register"
        assert rows[name][net_i] == pytest.approx(round(net_minor / 100), abs=1), (
            f"{name}: screen shows {round(net_minor / 100)}, register says {rows[name][net_i]}"
        )

    # And the reimbursement is both reported AND inside the net that gets paid.
    claimant = rows[seed.report.full_name]
    assert claimant[reimb_i] == pytest.approx(7193)
    assert claimant[net_i] > rows[seed.manager.full_name][net_i]
    # The split is honest in both directions: the expense is NOT in salary, and
    # the two columns reconstruct the total exactly.
    assert claimant[salary_i] == claimant[net_i] - 7193
    assert claimant[salary_i] + claimant[reimb_i] == claimant[net_i]


async def test_nobody_is_paid_a_negative_amount(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """An employee whose hire date is after the month has no payable days, so no
    salary — and therefore no professional tax to take from it. Leaving that flat
    statutory charge standing against a zero gross billed them 200 rupees on the
    register."""
    person = await db.get(Employee, seed.report.id)
    assert person is not None
    person.hire_date = date(2099, 9, 1)  # joins later
    await db.commit()

    headers = auth_headers(settings, seed.admin)
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation", json=_COMP, headers=headers
    )
    await client.put("/api/v1/payroll/settings", json=_SETTINGS, headers=headers)

    est = await client.get("/api/v1/payroll/estimate?month=2099-06", headers=headers)
    line = next(r for r in est.json()["lines"] if r["employee_id"] == str(seed.report.id))
    assert line["net_minor"] == 0
    assert line["prorated"]["professional_tax_minor"] == 0
    assert line["prorated"]["total_deduction_minor"] == 0

    export = await client.get("/api/v1/payroll/export?month=2099-06", headers=headers)
    sheet = load_workbook(BytesIO(export.content)).active
    assert sheet is not None
    header = [c.value for c in sheet[2]]
    rows = {
        r[header.index("Employee Name")]: r
        for r in sheet.iter_rows(min_row=3, values_only=True)
        if r[header.index("Employee Name")]
    }
    assert rows[seed.report.full_name][header.index("Total Pay")] == 0
    for row in rows.values():
        assert (row[header.index("Total Pay")] or 0) >= 0, "a register row pays a negative amount"


async def _approved_claim_for(
    client: AsyncClient,
    db: AsyncSession,
    settings: Settings,
    seed: _Seed,
    *,
    amount_minor: int,
) -> str:
    """Submit -> manager -> HR, so the claim is genuinely payable this month."""
    month = date.today().strftime("%Y-%m")
    claim = await client.post(
        "/api/v1/reimbursements",
        json={
            "amount_minor": amount_minor,
            "category": "travel",
            "description": "Client site visit",
            "expense_date": date.today().isoformat(),
        },
        headers=auth_headers(settings, seed.report),
    )
    assert claim.status_code == 201, claim.text
    rid = claim.json()["id"]
    await client.post(
        f"/api/v1/reimbursements/{rid}/manager-decision",
        json={"approve": True},
        headers=auth_headers(settings, seed.manager),
    )
    hr = Employee(
        hr_external_id="hr-reimb-export",
        work_email="reimb-export-hr@corp.test",
        full_name="Hollis HR",
        role=Role.HR,
        status=EmployeeStatus.ACTIVE,
        is_active=True,
    )
    db.add(hr)
    await db.commit()
    done = await client.post(
        f"/api/v1/reimbursements/{rid}/hr-decision",
        json={"approve": True, "settlement_month": month},
        headers=auth_headers(settings, hr),
    )
    assert done.status_code == 200, done.text
    return month


def _rows(content: bytes) -> tuple[list[str | None], dict[str, tuple[object, ...]]]:
    sheet = load_workbook(BytesIO(content)).active
    assert sheet is not None
    header = [c.value for c in sheet[2]]
    name_i = header.index("Employee Name")
    return header, {r[name_i]: r for r in sheet.iter_rows(min_row=3, values_only=True) if r[name_i]}


async def test_reimbursements_can_ride_with_payroll_or_be_paid_separately(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """Two ways to pay an expense claim, and picking one must exclude the other.

    Zeroing the reimbursement COLUMN while leaving the rupees inside Net Pay would
    look correct and still pay twice, so the net is asserted, not just the column.
    """
    headers = auth_headers(settings, seed.admin)
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation", json=_COMP, headers=headers
    )
    await client.put("/api/v1/payroll/settings", json=_SETTINGS, headers=headers)
    month = await _approved_claim_for(client, db, settings, seed, amount_minor=7_193_00)

    # 1. Folded into payroll (the default).
    with_reimb = await client.get(f"/api/v1/payroll/export?month={month}", headers=headers)
    assert with_reimb.status_code == 200, with_reimb.text
    header, rows = _rows(with_reimb.content)
    net_i = header.index("Total Pay")
    reimb_i = header.index("Reimbursement Pay")
    salary_i = header.index("Net Monthly Total Pay")
    included_net = rows[seed.report.full_name][net_i]
    assert rows[seed.report.full_name][reimb_i] == pytest.approx(7193)

    # 2. Salary run with expenses held back for their own payment.
    without = await client.get(
        f"/api/v1/payroll/export?month={month}&include_reimbursements=false", headers=headers
    )
    assert without.status_code == 200, without.text
    _, rows_without = _rows(without.content)
    excluded_net = rows_without[seed.report.full_name][net_i]
    assert rows_without[seed.report.full_name][reimb_i] == 0
    # The money actually left the total, not just the column.
    assert included_net - excluded_net == pytest.approx(7193)
    # Salary is the one figure that must NOT move between the two runs - it is
    # the same month's work either way.
    assert rows_without[seed.report.full_name][salary_i] == rows[seed.report.full_name][salary_i]

    # 3. The reimbursement-only register carries exactly that difference.
    only = await client.get(f"/api/v1/payroll/export/reimbursements?month={month}", headers=headers)
    assert only.status_code == 200, only.text
    header2, rows_only = _rows(only.content)
    row = rows_only[seed.report.full_name]
    assert list(header2) == list(header), "the layout must match the salary register"
    assert row[header2.index("Total Pay")] == pytest.approx(7193)
    # No salary in an expenses-only run, so the whole total is the repayment.
    assert row[header2.index("Net Monthly Total Pay")] == 0
    assert row[header2.index("Reimbursement Pay")] == pytest.approx(7193)
    assert row[header2.index("Payroll Type")] == "Reimbursement"
    # Salary-free: nothing earned, nothing deducted, no days.
    for column in (
        "Basic",
        "House Rent Allowance",
        "Fixed Allowance",
        "Total Deductions",
        "EPF Contribution",
    ):
        assert row[header2.index(column)] == 0, f"{column} should be empty on an expense run"
    assert row[header2.index("Effective Paid Days")] == 0
    # Only the claimant appears.
    assert set(rows_only) == {seed.report.full_name}


async def test_the_reimbursement_register_404s_when_there_is_nothing_to_pay(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """An empty spreadsheet reads as "everyone was paid nothing", which is worse
    than being told there is nothing to export."""
    headers = auth_headers(settings, seed.admin)
    await client.put(
        f"/api/v1/employees/{seed.report.id}/compensation", json=_COMP, headers=headers
    )
    resp = await client.get("/api/v1/payroll/export/reimbursements?month=2099-06", headers=headers)
    assert resp.status_code == 404


async def test_the_reimbursement_register_is_hr_admin_only(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    for actor in (seed.report, seed.manager, seed.outsider):
        resp = await client.get(
            "/api/v1/payroll/export/reimbursements", headers=auth_headers(settings, actor)
        )
        assert resp.status_code == 403, f"{actor.role} exported a reimbursement register"
