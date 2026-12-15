"""Payroll business rules — org-wide salary computation + the HR digest.

Payroll is an HR/Admin concern across the whole org (CLAUDE §5.3). Every public
method authorizes HR/Admin and the heavy reads are scoped through the caller
(`all_in_scope`), which for HR/Admin is the entire active org. Each employee's
month is: derive the salary slip from their CTC (`app.core.payroll`), then
prorate it to the days actually paid. Proration is on **calendar days**: weekends
and holidays are auto-paid, so only working days (weekdays minus holidays) that
were neither present nor paid leave are loss-of-pay. `payable_days = total_days -
lop_days`. Sends are audited (rule 5.7).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from hashlib import sha256
from zoneinfo import ZoneInfo

from app.core.config import Settings
from app.core.exceptions import AuthorizationError, NotFoundError, ValidationError
from app.core.payout_account import PayoutAccount, payout_account
from app.core.payroll import (
    CalcConfig,
    EmployerContributions,
    SalaryBreakdown,
    compute_breakdown,
    days_in_month,
    employer_contributions,
    monthly_ctc_minor,
    payable_base_days,
    payroll_window,
    prorate_breakdown,
    weekdays_in_month,
)
from app.core.payroll_export import PayrollExportRow, build_payroll_xlsx, fmt_register_date
from app.core.payslip_pdf import PayslipLineItem, PayslipPdfData, render_payslip_pdf
from app.core.pii_crypto import decrypt_pii
from app.models.compensation import Compensation, PayPeriod, PayrollAccount
from app.models.employee import Employee, Role
from app.models.leave import LeaveType
from app.models.payroll_adjustment import (
    PayrollAdjustment,
    PayrollAdjustmentKind,
    PayrollAdjustmentTarget,
)
from app.models.payroll_run import PayrollRun, PayrollRunSource
from app.models.payroll_settings import PayrollSettings
from app.models.payslip import Payslip
from app.repositories.audit import AuditRepository
from app.repositories.compensation import CompensationRepository
from app.repositories.employee import EmployeeRepository
from app.repositories.holiday import HolidayRepository
from app.repositories.leave import LeaveRepository
from app.repositories.org_settings import OrgSettingsRepository
from app.repositories.payroll_adjustment import PayrollAdjustmentRepository
from app.repositories.payroll_run import PayrollRunRepository
from app.repositories.payroll_settings import PayrollSettingsRepository
from app.repositories.payslip import PayslipRepository, PayslipSnapshot
from app.repositories.reimbursement import ReimbursementRepository
from app.schemas.attendance_report import AttendanceMonthSummary
from app.schemas.auth import CurrentUser
from app.schemas.payroll import (
    PayrollEstimateRead,
    PayrollFinalizeResult,
    PayrollLineRead,
    PayrollRunRead,
    PayrollSettingsRead,
    PayrollSettingsUpdate,
    PayslipAdjustmentRead,
    PayslipRead,
    PayslipSummaryRead,
    ReleasedPayslipRead,
    SalaryBreakdownRead,
    parse_recipients,
    payslip_adjustment_lines,
)
from app.services.attendance_policy_service import AttendancePolicyService
from app.services.attendance_service import AttendanceService
from app.services.email_service import EmailError, EmailService
from app.services.email_templates import payroll_digest_email

# A non-human caller for the scheduler. Admin scope = whole active org; the
# sentinel id is never matched on (admin's scope clause ignores employee_id).
SYSTEM_CALLER = CurrentUser(employee_id=uuid.UUID(int=0), role=Role.ADMIN, manager_id=None)
_MONTH_NAMES = (
    "January February March April May June July August September October November December".split()
)


@dataclass(frozen=True)
class _MonthCalendar:
    year: int
    month: int
    working_dates: frozenset[date]
    # Working dates that have already elapsed (on or before "today" in `timezone`).
    # For a finished/past month this equals `working_dates`; for the in-progress
    # month it excludes days that have not happened yet, so loss-of-pay is never
    # charged for a working day the employee has not reached.
    elapsed_working_dates: frozenset[date]
    total_days: int  # calendar days in the month (the proration denominator)
    timezone: str

    @property
    def working_days(self) -> int:
        return len(self.working_dates)

    @property
    def elapsed_working_days(self) -> int:
        return len(self.elapsed_working_dates)


def _can_manage(caller: CurrentUser) -> bool:
    return caller.can_manage_payroll


def _parse_month(month: str) -> tuple[int, int]:
    try:
        year_s, month_s = month.split("-")
        year, m = int(year_s), int(month_s)
        if not (1 <= m <= 12) or year < 1970:
            raise ValueError
    except ValueError as exc:
        raise ValidationError("Month must be in YYYY-MM format.") from exc
    return year, m


# Beyond this many people, the audit row names the count and a digest of the
# selection instead of every id — enough to tell two different exports apart
# without writing kilobytes for a routine whole-org run.
_AUDIT_ID_LIMIT = 8


def _export_audit_scope(
    employee_ids: Sequence[uuid.UUID] | None, exported: Sequence[uuid.UUID]
) -> str:
    """Who this export covered, for the audit log (§5.7).

    Bank details leave the system here, so a whole-org export and a one-person
    export must never look alike in the log.
    """
    if employee_ids is None:
        return f"all:{len(exported)}"
    ids = sorted(str(i) for i in exported)
    if len(ids) <= _AUDIT_ID_LIMIT:
        return ",".join(ids)
    digest = sha256(",".join(ids).encode()).hexdigest()[:16]
    return f"selected:{len(ids)}:{digest}"


def _month_label(year: int, month: int) -> str:
    return f"{_MONTH_NAMES[month - 1]} {year}"


# Salary components carried into the payslip's year-to-date column.
_YTD_KEYS = (
    "basic_minor",
    "hra_minor",
    "special_allowance_minor",
    "employee_pf_minor",
    "professional_tax_minor",
    "income_tax_minor",
)


def _fiscal_year_start(period: str) -> str:
    """The Indian financial year (Apr-Mar) start month for a YYYY-MM period."""
    year, month = _parse_month(period)
    fy = year if month >= 4 else year - 1
    return f"{fy:04d}-04"


def _day_override(
    adjustments: Sequence[PayrollAdjustment],
    target: PayrollAdjustmentTarget,
    computed: float,
) -> float:
    """A day-count OVERRIDE (stored days x 100) replaces the attendance-derived
    value for `target` (present / paid-leave days); else the computed value stands."""
    for a in adjustments:
        if a.kind is PayrollAdjustmentKind.OVERRIDE and a.target is target:
            return max(0.0, a.amount_minor / 100)
    return computed


def _lop_override(
    adjustments: Sequence[PayrollAdjustment], computed_lop: float, base_days: int
) -> float:
    """Resolve the effective loss-of-pay days from any OVERRIDE. Both LOP_DAYS and
    PAYABLE_DAYS overrides (stored as days x 100) are complementary — payable +
    lop = base_days — so a paid-days override is turned into the matching LOP.
    LOP_DAYS wins if both are present; otherwise the computed value stands.

    `base_days` is the employee's own payroll window, not the month length: for
    someone who joined mid-month, "paid 10 days" means 10 of their 17, so the
    complementary LOP is 7 — not 21.
    """

    def _days(a: PayrollAdjustment) -> float:
        return min(float(base_days), max(0.0, a.amount_minor / 100))

    for a in adjustments:
        if (
            a.kind is PayrollAdjustmentKind.OVERRIDE
            and a.target is PayrollAdjustmentTarget.LOP_DAYS
        ):
            return _days(a)
    for a in adjustments:
        if (
            a.kind is PayrollAdjustmentKind.OVERRIDE
            and a.target is PayrollAdjustmentTarget.PAYABLE_DAYS
        ):
            return float(base_days) - _days(a)  # lop = base - payable
    return computed_lop


def _export_filename(month: str, lines: Sequence[PayrollLineRead], *, selected: bool) -> str:
    """`payroll-2026-07.xlsx` for the whole org, `payroll-2026-07-sakshi-jain.xlsx`
    for one person, `payroll-2026-07-3-employees.xlsx` for a chosen few — so a
    partial register is never mistaken for the full one once it is on disk."""
    if not selected:
        return f"payroll-{month}.xlsx"
    if len(lines) == 1:
        slug = re.sub(r"[^a-z0-9]+", "-", lines[0].name.lower()).strip("-")
        return f"payroll-{month}-{slug or 'employee'}.xlsx"
    return f"payroll-{month}-{len(lines)}-employees.xlsx"


# Nobody's employer owes EPS, EDLI or admin charges on a contract with no PF.
_NO_EMPLOYER_PF = EmployerContributions(
    epf_employer_minor=0, eps_minor=0, edli_minor=0, admin_minor=0, total_minor=0
)


def _apply_adjustments(
    prorated: SalaryBreakdown, adjustments: Sequence[PayrollAdjustment]
) -> tuple[SalaryBreakdown, int, int]:
    """Apply field overrides + manual earnings/deductions to a prorated slip (LOP
    overrides are handled before proration). Returns (adjusted_breakdown,
    earnings_total, deductions_total); the breakdown's net already folds in the
    earnings/deductions and any NET_PAY override."""
    basic = prorated.basic_minor
    hra = prorated.hra_minor
    special = prorated.special_allowance_minor
    employee_pf = prorated.employee_pf_minor
    professional_tax = prorated.professional_tax_minor
    income_tax = prorated.income_tax_minor
    net_override: int | None = None
    for a in adjustments:
        if a.kind is not PayrollAdjustmentKind.OVERRIDE:
            continue
        if a.target is PayrollAdjustmentTarget.BASIC:
            basic = a.amount_minor
        elif a.target is PayrollAdjustmentTarget.HRA:
            hra = a.amount_minor
        elif a.target is PayrollAdjustmentTarget.SPECIAL_ALLOWANCE:
            special = a.amount_minor
        elif a.target is PayrollAdjustmentTarget.EMPLOYEE_PF:
            employee_pf = a.amount_minor
        elif a.target is PayrollAdjustmentTarget.PROFESSIONAL_TAX:
            professional_tax = a.amount_minor
        elif a.target is PayrollAdjustmentTarget.INCOME_TAX:
            income_tax = a.amount_minor
        elif a.target is PayrollAdjustmentTarget.NET_PAY:
            net_override = a.amount_minor
    gross = basic + hra + special
    total_deduction = employee_pf + professional_tax + income_tax
    earnings = sum(a.amount_minor for a in adjustments if a.kind is PayrollAdjustmentKind.EARNING)
    deductions = sum(
        a.amount_minor for a in adjustments if a.kind is PayrollAdjustmentKind.DEDUCTION
    )
    base_net = net_override if net_override is not None else gross - total_deduction
    adjusted = replace(
        prorated,
        basic_minor=basic,
        hra_minor=hra,
        special_allowance_minor=special,
        employee_pf_minor=employee_pf,
        professional_tax_minor=professional_tax,
        income_tax_minor=income_tax,
        gross_minor=gross,
        total_deduction_minor=total_deduction,
        net_minor=base_net + earnings - deductions,
    )
    return adjusted, earnings, deductions


def _slip_lines(adjustments: Sequence[PayrollAdjustment]) -> list[PayslipAdjustmentRead]:
    """The manual earnings and deductions to name on the slip: earnings first,
    each kind in the order HR added them. Overrides stay off the list, because
    an override changes a figure the slip already shows."""
    named = [a for a in adjustments if a.kind is not PayrollAdjustmentKind.OVERRIDE]
    named.sort(key=lambda a: (a.kind is PayrollAdjustmentKind.DEDUCTION, a.created_at))
    return [
        PayslipAdjustmentRead(kind=a.kind, label=a.label, amount_minor=a.amount_minor)
        for a in named
    ]


def _pdf_line_items(lines: Sequence[PayslipAdjustmentRead]) -> tuple[PayslipLineItem, ...]:
    return tuple(
        PayslipLineItem(
            label=line.label,
            amount_minor=line.amount_minor,
            deduction=line.kind is PayrollAdjustmentKind.DEDUCTION,
        )
        for line in lines
    )


class PayrollService:
    def __init__(
        self,
        settings_repo: PayrollSettingsRepository,
        runs: PayrollRunRepository,
        payslips: PayslipRepository,
        compensation: CompensationRepository,
        employees: EmployeeRepository,
        attendance: AttendanceService,
        policy: AttendancePolicyService,
        leaves: LeaveRepository,
        holidays: HolidayRepository,
        orgs: OrgSettingsRepository,
        reimbursements: ReimbursementRepository,
        adjustments: PayrollAdjustmentRepository,
        email: EmailService,
        audit: AuditRepository,
        settings: Settings,
    ) -> None:
        self._settings_repo = settings_repo
        self._runs = runs
        self._payslips = payslips
        self._compensation = compensation
        self._employees = employees
        self._attendance = attendance
        self._policy = policy
        self._leaves = leaves
        self._holidays = holidays
        self._orgs = orgs
        self._reimbursements = reimbursements
        self._adjustments = adjustments
        self._email = email
        self._audit = audit
        self._settings = settings

    # ---- settings ---------------------------------------------------------- #
    async def get_settings_model(self) -> PayrollSettings:
        return await self._settings_repo.get() or await self._settings_repo.create_default()

    async def get_settings(self, caller: CurrentUser) -> PayrollSettingsRead:
        if not _can_manage(caller):
            raise AuthorizationError()
        return PayrollSettingsRead.from_model(await self.get_settings_model())

    async def update_settings(
        self, caller: CurrentUser, payload: PayrollSettingsUpdate
    ) -> PayrollSettingsRead:
        if not _can_manage(caller):
            raise AuthorizationError()
        s = await self.get_settings_model()
        s.pay_day_of_month = payload.pay_day_of_month
        s.currency = payload.currency.upper()
        s.pay_cycle = payload.pay_cycle
        s.auto_send_enabled = payload.auto_send_enabled
        s.auto_release_enabled = payload.auto_release_enabled
        s.auto_release_day = payload.auto_release_day
        s.recipients = ",".join(payload.recipients)
        s.basic_pct = payload.basic_pct
        s.hra_pct = payload.hra_pct
        s.pf_pct = payload.pf_pct
        s.pf_cap_minor = payload.pf_cap_minor
        s.professional_tax_minor = payload.professional_tax_minor
        s.professional_tax_feb_minor = payload.professional_tax_feb_minor
        s.deduct_income_tax = payload.deduct_income_tax
        s.updated_by = caller.employee_id
        await self._settings_repo.flush()
        await self._audit.append(
            actor=str(caller.employee_id), action="payroll.settings.update", target="payroll"
        )
        return PayrollSettingsRead.from_model(s)

    # ---- estimate ---------------------------------------------------------- #
    def current_month(self, tz: str) -> str:
        now = datetime.now(UTC).astimezone(ZoneInfo(tz))
        return f"{now.year:04d}-{now.month:02d}"

    def previous_month(self, tz: str) -> str:
        now = datetime.now(UTC).astimezone(ZoneInfo(tz))
        year, month = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
        return f"{year:04d}-{month:02d}"

    async def estimate(self, caller: CurrentUser, month: str | None) -> PayrollEstimateRead:
        if not _can_manage(caller):
            raise AuthorizationError()
        s = await self.get_settings_model()
        spec = await self._policy.spec()
        period = month or self.current_month(spec.timezone)
        cal = await self._month_calendar(period, spec.timezone, spec.working_days_per_week)
        cfg = self._calc_config(s)

        # Org-wide on purpose: `_can_manage` above is the gate. The caller's
        # own viewing scope is the wrong limit here - a finance person holding
        # the payroll grant has the EMPLOYEE role, whose scope is just themselves.
        employees = await self._employees.list_all_active()
        ids = [e.id for e in employees]
        summaries = {
            r.employee_id: r
            for r in await self._attendance.monthly_report(caller, period, org_wide=True)
        }
        paid_leaves = await self._leave_days_by_employee(ids, cal)
        comps = await self._compensation.get_for_employees(ids)  # one query, not N
        adjustments = await self._adjustments.for_month(ids, period)
        reimbursed = await self._reimbursements.approved_for_month(ids, period)

        lines: list[PayrollLineRead] = []
        total_net = 0
        total_ctc = 0
        for e in employees:
            line = await self._line_for(
                e,
                comp=comps.get(e.id),
                cfg=cfg,
                currency=s.currency,
                cal=cal,
                present=_present_days(summaries.get(e.id)),
                paid=paid_leaves.get(e.id, 0.0),
                adjustments=adjustments.get(e.id, []),
                reimbursement_minor=reimbursed.get(e.id, 0),
            )
            total_net += line.net_minor
            total_ctc += line.monthly_ctc_minor
            lines.append(line)

        return PayrollEstimateRead(
            month=period,
            currency=s.currency,
            total_days=cal.total_days,
            working_days=cal.working_days,
            employee_count=len(lines),
            total_ctc_minor=total_ctc,
            total_net_minor=total_net,
            lines=lines,
        )

    @staticmethod
    def _calc_config(s: PayrollSettings) -> CalcConfig:
        return CalcConfig(
            basic_pct=s.basic_pct,
            hra_pct=s.hra_pct,
            pf_pct=s.pf_pct,
            pf_cap_minor=s.pf_cap_minor,
            professional_tax_minor=s.professional_tax_minor,
            professional_tax_feb_minor=s.professional_tax_feb_minor,
            deduct_income_tax=s.deduct_income_tax,
        )

    @staticmethod
    def _config_for(cfg: CalcConfig, comp: Compensation | None, employee: Employee) -> CalcConfig:
        """The org's calculation config, narrowed to one person.

        Provident Fund is per-contract, not org-wide, and comes off for two
        reasons. A consultant or someone who opted out above the wage ceiling has
        it switched off on their compensation record. INTERNS have no PF at all,
        by role: a rule rather than a flag somebody has to remember to tick on
        every new joiner, and it switches itself back on the day they convert.
        Professional tax is untouched either way - an intern still pays it.

        Everyone else, and anyone with no record at all, keeps the org default,
        so this can only ever remove PF, never silently add it.
        """
        if employee.role is Role.INTERN or (comp is not None and not comp.pf_enabled):
            return replace(cfg, deduct_pf=False)
        return cfg

    def _export_row(
        self,
        *,
        line: PayrollLineRead,
        emp: Employee | None,
        comp: Compensation | None,
        cfg: CalcConfig,
        month: int,
        period_label: str,
        reimbursement_minor: int,
        adjustments: Sequence[PayrollAdjustment] = (),
    ) -> PayrollExportRow:
        """Build one 41-column register row from the line the screen already shows.

        This deliberately does NOT recompute the salary. It used to: the register
        re-derived every figure on a fixed 30-day base while the estimate prorated
        on calendar days, so the file HR pays from disagreed with the screen HR
        approved (a 31-day month moved everyone by a few hundred rupees, and the
        approved reimbursement was reported in its own column but left out of Net
        Pay entirely). Two implementations of one calculation can only drift, so
        there is now one: `_line_for`. This function formats it.
        """
        # `cfg` arrives as the org default, but PF is per-person: narrow it before
        # reading `deduct_pf`. With PF off - an intern, or switched off on the
        # contract - there is no employer side either, so EPS, EDLI and the admin
        # charge all fall away. Reporting them anyway overstated what those
        # contracts cost (on a ₹1,50,000 Basic, by ₹2,075 a month).
        person_cfg = self._config_for(cfg, comp, emp) if emp is not None else cfg
        emp_pf = line.prorated.employee_pf_minor
        er = (
            employer_contributions(line.prorated.basic_minor, emp_pf)
            if person_cfg.deduct_pf
            else _NO_EMPLOYER_PF
        )

        def rupees(minor: int) -> int:
            return round(minor / 100)

        fixed_earnings = rupees(line.prorated.gross_minor)  # Basic + HRA + allowance
        total_earnings = fixed_earnings + rupees(line.adjustment_earnings_minor)
        total_deductions = rupees(line.prorated.total_deduction_minor) + rupees(
            line.adjustment_deductions_minor
        )
        net_salary = rupees(line.net_minor - line.reimbursement_minor)
        reimbursement = rupees(reimbursement_minor)
        bank = payout_account(comp) if comp is not None else None
        account_number = (
            decrypt_pii(self._settings, bank.number_encrypted)
            if bank is not None and bank.number_encrypted
            else ""
        )
        return PayrollExportRow(
            period=period_label,
            payroll_type="Regular Payroll",
            employee_no=(emp.employee_number or "") if emp is not None else "",
            employee_name=line.name,
            department=line.department or "",
            designation=(emp.job_title or "") if emp is not None else "",
            work_location=(emp.location or "") if emp is not None else "",
            date_of_joining=fmt_register_date(emp.hire_date if emp is not None else None),
            date_of_birth=fmt_register_date(emp.date_of_birth if emp is not None else None),
            last_working_day="",
            payment_mode=(comp.payment_mode if comp is not None else "Bank Transfer"),
            account_holder=_holder(bank, line.name),
            bank_name=(bank.bank_name or "") if bank is not None else "",
            account_number=account_number,
            ifsc=(bank.ifsc_code or "") if bank is not None else "",
            ctc_annual=rupees(line.monthly_ctc_minor * 12),
            gross_annual=rupees(line.breakdown.gross_minor * 12),
            # The same day counts the estimate shows, on the same calendar basis.
            base_days=float(line.payable_base_days),
            loss_of_pay=line.lop_days,
            effective_paid_days=line.payable_days,
            basic=rupees(line.prorated.basic_minor),
            hra=rupees(line.prorated.hra_minor),
            fixed_allowance=rupees(line.prorated.special_allowance_minor),
            reimbursement=0,
            total_reimbursements=0,
            fixed_monthly_earnings=fixed_earnings,
            fixed_monthly_costs=rupees(line.prorated.ctc_minor),
            total_earnings=total_earnings,
            epf_employee=rupees(emp_pf),
            epf_employer=rupees(er.epf_employer_minor),
            eps_employer=rupees(er.eps_minor),
            edli_employer=rupees(er.edli_minor),
            epf_admin_employer=rupees(er.admin_minor),
            total_employer_contributions=rupees(er.total_minor),
            income_tax=rupees(line.prorated.income_tax_minor),
            professional_tax=rupees(line.prorated.professional_tax_minor),
            total_deductions=total_deductions,
            gross_pay=total_earnings,
            # The three pay columns, split so each answers one question.
            #
            # `line.net_minor` is the screen's net, which already folds in
            # adjustments, any NET_PAY override, AND the approved reimbursement.
            # Taking `line.reimbursement_minor` back out leaves salary alone -
            # the figure that reconciles against the salary ledger.
            #
            # `reimbursement_minor` is the line's own figure normally, and 0 when
            # expenses are being paid from their own run, so the money is never
            # counted in two files.
            #
            # Total is the SUM OF THE TWO ROUNDED COLUMNS, not a third rounding
            # of the underlying minors: HR adds the columns up by eye, and a
            # half-rupee that rounded differently would read as a broken sheet.
            net_monthly_total_pay=net_salary,
            reimbursement_pay=reimbursement,
            total_pay=net_salary + reimbursement,
        )

    def _reimbursement_row(
        self,
        line: PayrollLineRead,
        *,
        emp: Employee | None,
        comp: Compensation | None,
        period_label: str,
        reimbursement_minor: int,
    ) -> PayrollExportRow:
        """One row of the reimbursement-only register: the same 41 columns, with
        every salary figure zero.

        Expense repayment is not earnings, so nothing here is prorated, taxed or
        PF'd, and the day counts are zero — this run pays back money already spent
        and nothing else. Keeping the layout identical means it drops into the
        same CMS import as the salary register.
        """
        amount = round(reimbursement_minor / 100)
        bank = payout_account(comp) if comp is not None else None
        account_number = (
            decrypt_pii(self._settings, bank.number_encrypted)
            if bank is not None and bank.number_encrypted
            else ""
        )
        return PayrollExportRow(
            period=period_label,
            payroll_type="Reimbursement",
            employee_no=(emp.employee_number or "") if emp is not None else "",
            employee_name=line.name,
            department=line.department or "",
            designation=(emp.job_title or "") if emp is not None else "",
            work_location=(emp.location or "") if emp is not None else "",
            date_of_joining=fmt_register_date(emp.hire_date if emp is not None else None),
            date_of_birth=fmt_register_date(emp.date_of_birth if emp is not None else None),
            last_working_day="",
            payment_mode=(comp.payment_mode if comp is not None else "Bank Transfer"),
            account_holder=_holder(bank, line.name),
            bank_name=(bank.bank_name or "") if bank is not None else "",
            account_number=account_number,
            ifsc=(bank.ifsc_code or "") if bank is not None else "",
            ctc_annual=0,
            gross_annual=0,
            base_days=0.0,
            loss_of_pay=0.0,
            effective_paid_days=0.0,
            basic=0,
            hra=0,
            fixed_allowance=0,
            reimbursement=0,
            total_reimbursements=amount,
            fixed_monthly_earnings=0,
            fixed_monthly_costs=0,
            total_earnings=amount,
            epf_employee=0,
            epf_employer=0,
            eps_employer=0,
            edli_employer=0,
            epf_admin_employer=0,
            total_employer_contributions=0,
            income_tax=0,
            professional_tax=0,
            total_deductions=0,
            gross_pay=amount,
            # No salary in this run, so net salary is zero and the whole of the
            # total is the expense repayment.
            net_monthly_total_pay=0,
            reimbursement_pay=amount,
            total_pay=amount,
        )

    async def export_reimbursements_xlsx(
        self, caller: CurrentUser, month: str | None
    ) -> tuple[bytes, str]:
        """HR/Admin: the month's approved reimbursements as their own register.

        Same 40-column layout as the salary export so it imports the same way, but
        salary-free: only people with an approved claim appear, and the only money
        on the row is what they are owed back.

        Pair this with `include_reimbursements=False` on the salary export, or the
        same rupees go out in both files.
        """
        est = await self.estimate(caller, month)  # authorizes HR/Admin
        lines = list(est.lines)
        ids = [line.employee_id for line in lines]
        reimbursed = await self._reimbursements.approved_for_month(ids, est.month)
        payable = [line for line in lines if reimbursed.get(line.employee_id, 0) > 0]
        if not payable:
            raise NotFoundError()

        year, m = _parse_month(est.month)
        cfg = self._calc_config(await self.get_settings_model())
        comps = await self._compensation.get_for_employees([r.employee_id for r in payable])
        employees = {e.id: e for e in await self._employees.list_all_active()}
        rows = [
            self._reimbursement_row(
                line,
                emp=employees.get(line.employee_id),
                comp=comps.get(line.employee_id),
                period_label=_month_label(year, m),
                reimbursement_minor=reimbursed[line.employee_id],
            )
            for line in payable
        ]
        xlsx = build_payroll_xlsx(
            rows,
            month_label=_month_label(year, m),
            currency=est.currency,
            config=cfg,
            total_days=est.total_days,
            reimbursement_only=True,
        )
        await self._audit.append(
            actor=str(caller.employee_id),
            action="payroll.export_reimbursements",
            target=f"month:{est.month}:{len(rows)}",
        )
        return xlsx, f"reimbursements-{est.month}.xlsx"

    async def export_xlsx(
        self,
        caller: CurrentUser,
        month: str | None,
        employee_ids: Sequence[uuid.UUID] | None = None,
        *,
        include_reimbursements: bool = True,
    ) -> tuple[bytes, str]:
        """HR/Admin: the month's payroll as an .xlsx in the 40-column "Payrun
        Employee Salary statement" register — identity + bank + per-annum CTC/Gross,
        the 30-day-base earnings/PF split, statutory employer contributions, and
        approved business-expense reimbursements, one row per employee. The account
        number is decrypted only here, for the authorized export. Audited (5.7).

        `employee_ids` narrows the register to a chosen few. It filters the lines
        the caller can ALREADY see (estimate() scopes them first), so it can only
        ever shrink the export — never widen it past the caller's scope.

        Set `include_reimbursements=False` when expenses are being paid from their
        own run (`export_reimbursements_xlsx`); leaving both on pays the same
        rupees twice.
        """
        est = await self.estimate(caller, month)  # authorizes HR/Admin
        lines = list(est.lines)
        if employee_ids is not None:
            wanted = set(employee_ids)
            lines = [line for line in lines if line.employee_id in wanted]
            if not lines:
                raise NotFoundError()
        year, m = _parse_month(est.month)
        s = await self.get_settings_model()
        cfg = self._calc_config(s)
        ids = [line.employee_id for line in lines]
        comps = await self._compensation.get_for_employees(ids)
        employees = {e.id: e for e in await self._employees.list_all_active()}
        reimbursed = (
            await self._reimbursements.approved_for_month(ids, est.month)
            if include_reimbursements
            else {}
        )
        adjustments = await self._adjustments.for_month(ids, est.month)
        period_label = _month_label(year, m)

        rows = [
            self._export_row(
                line=line,
                emp=employees.get(line.employee_id),
                comp=comps.get(line.employee_id),
                cfg=cfg,
                month=m,
                period_label=period_label,
                reimbursement_minor=reimbursed.get(line.employee_id, 0),
                adjustments=adjustments.get(line.employee_id, []),
            )
            for line in lines
        ]

        xlsx = build_payroll_xlsx(
            rows,
            month_label=_month_label(year, m),
            currency=est.currency,
            config=cfg,
            total_days=est.total_days,
        )
        # Bank details leave the system here, so record exactly whose (§5.7) — a
        # whole-org export and a one-person export must not look alike in the log.
        scope = _export_audit_scope(employee_ids, [line.employee_id for line in lines])
        await self._audit.append(
            actor=str(caller.employee_id),
            action="payroll.export",
            target=f"month:{est.month}:{scope}",
        )
        return xlsx, _export_filename(est.month, lines, selected=employee_ids is not None)

    async def _line_for(
        self,
        employee: Employee,
        *,
        comp: Compensation | None,
        cfg: CalcConfig,
        currency: str,
        cal: _MonthCalendar,
        present: float,
        paid: float,
        adjustments: Sequence[PayrollAdjustment] = (),
        reimbursement_minor: int = 0,
    ) -> PayrollLineRead:
        """One employee's slip for the month: CTC → breakdown → attendance proration.

        The single source of truth for a payroll line, shared by the org-wide
        `estimate()` and the self-service `my_slip()` so the two never drift. The
        caller passes the (pre-fetched) compensation so `estimate()` can batch it.
        """
        mctc = (
            monthly_ctc_minor(comp.amount_minor, is_annual=comp.period is PayPeriod.ANNUAL)
            if comp is not None
            else 0
        )
        breakdown = compute_breakdown(
            mctc,
            self._config_for(cfg, comp, employee),
            month=cal.month,
            # Professional tax exempts a female employee under ₹25,000/month.
            gender=employee.gender,
        )
        # Weekends and holidays are auto-paid: only working days that were neither
        # present nor paid leave are loss-of-pay, so payable = payroll days - LOP.
        # LOP is charged only over ELAPSED working days — a working day that has not
        # happened yet (later this in-progress month) is never counted as absent, so
        # a mid-month estimate reflects days actually missed, not the calendar ahead.
        # In the month someone JOINS, the whole window starts at their hire date:
        # both the payable base and the working days they can be judged on. Before
        # this, a mid-month joiner was paid for the weekends preceding their start
        # (LOP only lands on working days, so those Saturdays and Sundays slipped
        # through), while the working days before it were charged as absence.
        # HR/finance may override the attendance-derived day counts directly.
        window_start, window_end = payroll_window(cal.year, cal.month, employee.hire_date)
        base_days = payable_base_days(cal.year, cal.month, employee.hire_date)
        span = (window_start, window_end)
        in_window = [d for d in cal.working_dates if span[0] <= d <= span[1]]
        elapsed_in_window = [d for d in cal.elapsed_working_dates if span[0] <= d <= span[1]]
        present = _day_override(adjustments, PayrollAdjustmentTarget.PRESENT_DAYS, present)
        paid = _day_override(adjustments, PayrollAdjustmentTarget.PAID_LEAVE_DAYS, paid)
        elapsed_working = float(len(elapsed_in_window))
        worked = min(elapsed_working, present + paid)
        lop = _lop_override(adjustments, max(0.0, elapsed_working - worked), base_days)
        payable = max(0.0, float(base_days) - lop)
        # The denominator stays the FULL month: a monthly salary buys a whole
        # month, so 17 of August's 31 days is 17/31 of it — not a full month.
        prorated = prorate_breakdown(breakdown, payable, cal.total_days)
        prorated, adj_earnings, adj_deductions = _apply_adjustments(prorated, adjustments)
        return PayrollLineRead(
            employee_id=employee.id,
            name=employee.full_name,
            department=employee.department,
            job_title=employee.job_title,
            location=employee.location,
            hire_date=employee.hire_date,
            currency=currency,
            monthly_ctc_minor=mctc,
            breakdown=SalaryBreakdownRead(**breakdown.__dict__),
            prorated=SalaryBreakdownRead(**prorated.__dict__),
            total_days=cal.total_days,
            # Scoped to this employee's own payroll window, so the slip's
            # "of N working days" reads truthfully for a mid-month joiner.
            working_days=len(in_window),
            elapsed_working_days=int(elapsed_working),
            present_days=present,
            paid_leave_days=paid,
            lop_days=lop,
            payable_days=payable,
            payable_base_days=base_days,
            adjustment_earnings_minor=adj_earnings,
            adjustment_deductions_minor=adj_deductions,
            adjustments=_slip_lines(adjustments),
            reimbursement_minor=reimbursement_minor,
            # Added after PF and tax: an expense repayment is not earnings, so it
            # must not be taxed. `prorated.net_minor` stays the salary-only figure
            # the register's own net column is built from — no double count.
            net_minor=prorated.net_minor + reimbursement_minor,
            # A record with no pay is as missing as no record: one is created
            # by saving bank details alone, or by the Circle sync filling the
            # personal account, and neither says what the person earns.
            missing_compensation=comp is None or comp.amount_minor <= 0,
        )

    async def my_slip(
        self, caller: CurrentUser, employee_id: uuid.UUID | None, month: str | None
    ) -> PayslipRead:
        """One person's own slip. Self-or-HR scoped (mirrors compensation): an
        employee may read their own; HR/Admin may read anyone's. A manager
        reading a report's slip is NOT permitted here (pay is need-to-know)."""
        target_id = employee_id or caller.employee_id
        if not _can_manage(caller) and caller.employee_id != target_id:
            raise AuthorizationError()
        employee = await self._employees.get(target_id)
        if employee is None or not employee.is_active:
            raise NotFoundError()

        s = await self.get_settings_model()
        spec = await self._policy.spec()
        period = month or self.current_month(spec.timezone)
        # Release gate: a non-manager may see their OWN slip only once the month is
        # released (a frozen snapshot exists). HR/finance keep the live preview so
        # they can check numbers before releasing. This also gates the live PDF,
        # which is generated through this method.
        if not _can_manage(caller) and await self._payslips.get(target_id, period) is None:
            raise NotFoundError()
        cal = await self._month_calendar(period, spec.timezone, spec.working_days_per_week)
        cfg = self._calc_config(s)
        # Attendance for the slip. Access to `target_id` was settled above, so a
        # payroll manager reads org-wide here: their own viewing scope (a finance
        # person with the EMPLOYEE role sees only themselves) would leave the
        # target out and price the whole month as loss of pay. Everyone else's
        # scope already contains the person they are allowed to see.
        summaries = {
            r.employee_id: r
            for r in await self._attendance.monthly_report(
                caller, period, org_wide=_can_manage(caller)
            )
        }
        paid_leaves = await self._leave_days_by_employee([target_id], cal)
        adjustments = await self._adjustments.for_month([target_id], period)
        reimbursed = await self._reimbursements.approved_for_month([target_id], period)
        line = await self._line_for(
            employee,
            comp=await self._compensation.get_for_employee(target_id),
            cfg=cfg,
            currency=s.currency,
            cal=cal,
            present=_present_days(summaries.get(target_id)),
            paid=paid_leaves.get(target_id, 0.0),
            adjustments=adjustments.get(target_id, []),
            reimbursement_minor=reimbursed.get(target_id, 0),
        )
        await self._audit.append(
            actor=str(caller.employee_id),
            action="payroll.slip.read",
            target=f"employee:{target_id}:{period}",
        )
        return PayslipRead(
            month=period,
            currency=line.currency,
            monthly_ctc_minor=line.monthly_ctc_minor,
            breakdown=line.breakdown,
            prorated=line.prorated,
            total_days=line.total_days,
            working_days=line.working_days,
            elapsed_working_days=line.elapsed_working_days,
            present_days=line.present_days,
            paid_leave_days=line.paid_leave_days,
            lop_days=line.lop_days,
            payable_days=line.payable_days,
            payable_base_days=line.payable_base_days,
            adjustment_earnings_minor=line.adjustment_earnings_minor,
            adjustment_deductions_minor=line.adjustment_deductions_minor,
            adjustments=line.adjustments,
            reimbursement_minor=line.reimbursement_minor,
            net_minor=line.net_minor,
            missing_compensation=line.missing_compensation,
        )

    # ---- finalize + released payslips (self-service) ----------------------- #
    def _authorize_self_or_manage(
        self, caller: CurrentUser, employee_id: uuid.UUID | None
    ) -> uuid.UUID:
        """Resolve the target employee and enforce self-or-HR access (mirrors
        compensation): an employee may read their own payslips; HR/Admin may read
        anyone's. Anything else is a 403 — pay is need-to-know, no manager carve-out."""
        target = employee_id or caller.employee_id
        if not _can_manage(caller) and caller.employee_id != target:
            raise AuthorizationError()
        return target

    async def finalize(self, caller: CurrentUser, month: str | None) -> PayrollFinalizeResult:
        """HR/Admin releases a month: freeze each employee's slip into a `Payslip`
        snapshot and email everyone their PDF. Once released, employees can see and
        re-download that month. Re-running refreshes the snapshots (e.g. after an
        attendance fix) but emails only the slips whose figures changed, so a month
        released again to pick up someone who was skipped the first time does not
        send everyone else their identical slip twice. Employees with no
        compensation on file, or with nothing to pay this month (a joiner whose
        first day is next month, someone on unpaid leave all month), are
        skipped: a slip for zero rupees is not a payslip, it is a worry."""
        if not _can_manage(caller):
            raise AuthorizationError()
        est = await self.estimate(caller, month)
        released, emailed, skipped = await self._release_from_estimate(est, actor=caller)
        total_net = sum(line.net_minor for line in est.lines if not line.missing_compensation)
        await self._runs.upsert(
            period_month=est.month,
            currency=est.currency,
            total_net_minor=total_net,
            employee_count=released,
            recipients="",
            source=PayrollRunSource.MANUAL,
            triggered_by=caller.employee_id,
        )
        await self._audit.append(
            actor=str(caller.employee_id), action="payroll.finalize", target=f"month:{est.month}"
        )
        return PayrollFinalizeResult(
            month=est.month,
            currency=est.currency,
            released_count=released,
            emailed_count=emailed,
            skipped_count=skipped,
            total_net_minor=total_net,
        )

    async def list_payslips(
        self, caller: CurrentUser, employee_id: uuid.UUID | None
    ) -> list[PayslipSummaryRead]:
        """An employee's released-payslip history (self-or-HR). Default = self."""
        target = self._authorize_self_or_manage(caller, employee_id)
        records = await self._payslips.list_for_employee(target)
        return [PayslipSummaryRead.from_model(r) for r in records]

    async def get_released_payslip(
        self, caller: CurrentUser, employee_id: uuid.UUID | None, month: str | None
    ) -> ReleasedPayslipRead:
        """One released payslip from its frozen snapshot (self-or-HR). 404 until HR
        has finalized that month."""
        target = self._authorize_self_or_manage(caller, employee_id)
        spec = await self._policy.spec()
        period = month or self.current_month(spec.timezone)
        record = await self._payslips.get(target, period)
        if record is None:
            raise NotFoundError()
        return ReleasedPayslipRead.from_model(record)

    async def payslip_pdf(
        self, caller: CurrentUser, employee_id: uuid.UUID | None, month: str | None
    ) -> tuple[bytes, str]:
        """Render a released payslip to PDF bytes (self-or-HR). The download is
        audited (rule 5.7). 404 until HR has finalized that month."""
        target = self._authorize_self_or_manage(caller, employee_id)
        spec = await self._policy.spec()
        period = month or self.current_month(spec.timezone)
        record = await self._payslips.get(target, period)
        if record is None:
            raise NotFoundError()
        pdf = render_payslip_pdf(await self._pdf_data_from_snapshot(record))
        await self._audit.append(
            actor=str(caller.employee_id),
            action="payroll.payslip.download",
            target=f"employee:{target}:{period}",
        )
        return pdf, f"payslip-{period}.pdf"

    async def live_payslip_pdf(
        self, caller: CurrentUser, employee_id: uuid.UUID | None, month: str | None
    ) -> tuple[bytes, str]:
        """Generate a payslip PDF from the LIVE computed slip — no finalize needed.
        Self-or-HR/Admin (my_slip enforces it): an employee generates their own; HR/
        Admin generate anyone's. Audited (rule 5.7)."""
        slip = await self.my_slip(caller, employee_id, month)  # authorizes + computes
        if slip.missing_compensation:
            raise ValidationError("No compensation on record for this employee.")
        target = employee_id or caller.employee_id
        employee = await self._employees.get(target)
        if employee is None:
            raise NotFoundError()
        year, m = _parse_month(slip.month)
        org_name, logo = await self._org_masthead()
        prorated = slip.prorated.model_dump()
        ytd = await self._ytd_totals(target, slip.month, prorated)
        data = PayslipPdfData(
            org_name=org_name,
            employee_name=employee.full_name,
            employee_number=employee.employee_number,
            job_title=employee.job_title,
            department=employee.department,
            location=employee.location,
            doj_label=employee.hire_date.strftime("%d %b %Y") if employee.hire_date else None,
            month_label=_month_label(year, m),
            currency=slip.currency,
            monthly_ctc_minor=slip.monthly_ctc_minor,
            monthly=slip.breakdown.model_dump(),
            prorated=prorated,
            net_payable_minor=slip.net_minor,
            reimbursement_minor=slip.reimbursement_minor,
            adjustments=_pdf_line_items(slip.adjustments),
            payable_base_days=payable_base_days(year, m, employee.hire_date),
            total_days=slip.total_days,
            working_days=slip.working_days,
            present_days=slip.present_days,
            paid_leave_days=slip.paid_leave_days,
            payable_days=slip.payable_days,
            generated_label=datetime.now(UTC).strftime("%d %b %Y"),
            pay_date_label=datetime.now(UTC).strftime("%d/%m/%Y"),
            logo_png=logo,
            ytd=ytd,
        )
        await self._audit.append(
            actor=str(caller.employee_id),
            action="payroll.payslip.generate",
            target=f"employee:{target}:{slip.month}",
        )
        return render_payslip_pdf(data), f"payslip-{slip.month}.pdf"

    async def _release_from_estimate(
        self, est: PayrollEstimateRead, *, actor: CurrentUser | None
    ) -> tuple[int, int, int]:
        """Snapshot + email each employee who is owed something this month.
        Returns (released, emailed, skipped). Email failures don't block
        release — the employee can still download from My Pay."""
        year, m = _parse_month(est.month)
        label = _month_label(year, m)
        finalized_by = actor.employee_id if actor is not None else None
        released = emailed = skipped = 0
        for line in est.lines:
            if line.missing_compensation or line.net_minor <= 0:
                skipped += 1
                continue
            fresh = PayslipSnapshot(
                employee_id=line.employee_id,
                period_month=est.month,
                employee_name=line.name,
                department=line.department,
                job_title=line.job_title,
                location=line.location,
                hire_date=line.hire_date,
                currency=line.currency,
                monthly_ctc_minor=line.monthly_ctc_minor,
                gross_minor=line.breakdown.gross_minor,
                net_minor=line.net_minor,
                reimbursement_minor=line.reimbursement_minor,
                breakdown=line.breakdown.model_dump(),
                prorated_breakdown=line.prorated.model_dump(),
                total_days=line.total_days,
                working_days=line.working_days,
                present_days=line.present_days,
                paid_leave_days=line.paid_leave_days,
                payable_days=line.payable_days,
                finalized_by=finalized_by,
                adjustments=[a.model_dump(mode="json") for a in line.adjustments],
            )
            # Decided BEFORE the upsert: it rewrites this same row in place.
            already_held = _already_holds(
                await self._payslips.get(line.employee_id, est.month), fresh
            )
            snapshot = await self._payslips.upsert(snapshot=fresh)
            released += 1
            if already_held:
                continue  # the person has this exact slip in their inbox already
            employee = await self._employees.get(line.employee_id)
            if employee is None or not employee.work_email:
                continue
            pdf = render_payslip_pdf(await self._pdf_data_from_snapshot(snapshot))
            try:
                await self._email.send_payslip(
                    to=employee.work_email,
                    employee_name=line.name,
                    month_label=label,
                    currency=line.currency,
                    net_payable_minor=line.net_minor,
                    pdf=pdf,
                    pdf_filename=f"payslip-{est.month}.pdf",
                )
            except EmailError:
                continue
            await self._payslips.mark_emailed(snapshot)
            emailed += 1
        return released, emailed, skipped

    async def _org_masthead(self) -> tuple[str, bytes | None]:
        """Org name + logo for the payslip header (logo shown top-right)."""
        org = await self._orgs.get()
        if org is None:
            return "Avora", None
        return org.name, org.logo_content

    async def _ytd_totals(
        self, employee_id: uuid.UUID, period: str, current: dict[str, int] | None
    ) -> dict[str, int]:
        """Year-to-date total per salary component, summed over the employee's
        released payslips this financial year (Apr-Mar) up to `period`. `current`
        (the live prorated slip) is folded in when this month isn't released yet."""
        start = _fiscal_year_start(period)
        released = await self._payslips.released_in_range(employee_id, start, period)
        totals = dict.fromkeys(_YTD_KEYS, 0)
        seen = False
        for p in released:
            if p.period_month == period:
                seen = True
            prorated = p.prorated_breakdown or p.breakdown or {}
            for k in _YTD_KEYS:
                totals[k] += int(prorated.get(k, 0))
        if current is not None and not seen:
            for k in _YTD_KEYS:
                totals[k] += int(current.get(k, 0))
        return totals

    async def _pdf_data_from_snapshot(self, m: Payslip) -> PayslipPdfData:
        year, month = _parse_month(m.period_month)
        org_name, logo = await self._org_masthead()
        ytd = await self._ytd_totals(m.employee_id, m.period_month, None)
        emp = await self._employees.get(m.employee_id)
        return PayslipPdfData(
            org_name=org_name,
            employee_name=m.employee_name,
            employee_number=emp.employee_number if emp is not None else None,
            job_title=m.job_title,
            department=m.department,
            location=m.location,
            doj_label=m.hire_date.strftime("%d %b %Y") if m.hire_date else None,
            month_label=_month_label(year, month),
            currency=m.currency,
            monthly_ctc_minor=m.monthly_ctc_minor,
            monthly=m.breakdown,
            prorated=m.prorated_breakdown or m.breakdown,
            net_payable_minor=m.net_minor,
            reimbursement_minor=m.reimbursement_minor,
            adjustments=_pdf_line_items(payslip_adjustment_lines(m)),
            payable_base_days=payable_base_days(year, month, m.hire_date),
            total_days=m.total_days,
            working_days=m.working_days,
            present_days=m.present_days,
            paid_leave_days=m.paid_leave_days,
            payable_days=m.payable_days,
            generated_label=datetime.now(UTC).strftime("%d %b %Y"),
            pay_date_label=m.released_at.strftime("%d/%m/%Y") if m.released_at else None,
            logo_png=logo,
            ytd=ytd,
        )

    # ---- send -------------------------------------------------------------- #
    async def send_digest(self, caller: CurrentUser, month: str | None) -> PayrollRunRead:
        if not _can_manage(caller):
            raise AuthorizationError()
        run = await self._send(caller, month, source=PayrollRunSource.MANUAL, actor=caller)
        if run is None:
            raise ValidationError("Add at least one payroll recipient in settings first.")
        return PayrollRunRead.from_model(run)

    async def is_auto_send_due(self) -> bool:
        """True when auto-send is on and today (org tz) is the configured pay day."""
        s = await self.get_settings_model()
        if not s.auto_send_enabled:
            return False
        spec = await self._policy.spec()
        now_local = datetime.now(UTC).astimezone(ZoneInfo(spec.timezone))
        return now_local.day == s.pay_day_of_month

    async def run_for_system(self, month: str | None = None) -> PayrollRun | None:
        """Scheduler entry point, once per month on pay day (idempotent): release
        every employee's payslip (snapshot + PDF email) AND send the HR digest."""
        spec = await self._policy.spec()
        period = month or self.current_month(spec.timezone)
        if await self._runs.get_for_month(period) is not None:
            return None  # already run this month
        est = await self.estimate(SYSTEM_CALLER, period)
        await self._release_from_estimate(est, actor=None)  # release + email employees
        return await self._send(SYSTEM_CALLER, period, source=PayrollRunSource.AUTO, actor=None)

    async def is_auto_release_due(self) -> bool:
        """True when auto-release is on and today (org tz) is the configured day."""
        s = await self.get_settings_model()
        if not s.auto_release_enabled:
            return False
        spec = await self._policy.spec()
        now_local = datetime.now(UTC).astimezone(ZoneInfo(spec.timezone))
        return now_local.day == s.auto_release_day

    async def release_for_system(self) -> PayrollRun | None:
        """Auto-release the PREVIOUS month's payslips on the configured day
        (idempotent): freeze + email everyone with compensation their slip. Skips a
        month that was already released — manually or on an earlier tick — so it
        never re-emails. The hands-off fallback to the manual "Release" click."""
        spec = await self._policy.spec()
        period = self.previous_month(spec.timezone)
        if await self._runs.get_for_month(period) is not None:
            return None  # already released
        est = await self.estimate(SYSTEM_CALLER, period)
        released, _emailed, _skipped = await self._release_from_estimate(est, actor=None)
        total_net = sum(line.net_minor for line in est.lines if not line.missing_compensation)
        return await self._runs.upsert(
            period_month=est.month,
            currency=est.currency,
            total_net_minor=total_net,
            employee_count=released,
            recipients="",
            source=PayrollRunSource.AUTO,
            triggered_by=None,
        )

    async def list_runs(self, caller: CurrentUser) -> list[PayrollRunRead]:
        if not _can_manage(caller):
            raise AuthorizationError()
        return [PayrollRunRead.from_model(r) for r in await self._runs.list_recent()]

    async def _send(
        self,
        caller: CurrentUser,
        month: str | None,
        *,
        source: PayrollRunSource,
        actor: CurrentUser | None,
    ) -> PayrollRun | None:
        est = await self.estimate(caller, month)
        s = await self.get_settings_model()
        recipients = parse_recipients(s.recipients)
        if not recipients:
            return None
        year, m = _parse_month(est.month)
        subject, html = payroll_digest_email(
            month_label=_month_label(year, m),
            currency=est.currency,
            lines=[
                (line.name, line.net_minor, line.payable_days, line.total_days)
                for line in est.lines
            ],
            total_net_minor=est.total_net_minor,
        )
        for recipient in recipients:
            await self._email.send(to=recipient, subject=subject, html=html)
        run = await self._runs.upsert(
            period_month=est.month,
            currency=est.currency,
            total_net_minor=est.total_net_minor,
            employee_count=est.employee_count,
            recipients=",".join(recipients),
            source=source,
            triggered_by=actor.employee_id if actor is not None else None,
        )
        await self._audit.append(
            actor=str(actor.employee_id) if actor is not None else "system:payroll-scheduler",
            action="payroll.send",
            target=f"month:{est.month}",
        )
        return run

    # ---- calendar + leave helpers ----------------------------------------- #
    async def _month_calendar(
        self, month: str, tz: str, working_days_per_week: int = 5
    ) -> _MonthCalendar:
        year, m = _parse_month(month)
        weekdays = weekdays_in_month(year, m, working_days_per_week)
        last_day = days_in_month(year, m)
        holidays = await self._holidays.dates_in_range(date(year, m, 1), date(year, m, last_day))
        working = frozenset(d for d in weekdays if d not in holidays)
        today = datetime.now(UTC).astimezone(ZoneInfo(tz)).date()
        elapsed = frozenset(d for d in working if d <= today)
        return _MonthCalendar(
            year=year,
            month=m,
            working_dates=working,
            elapsed_working_dates=elapsed,
            total_days=last_day,
            timezone=tz,
        )

    async def _leave_days_by_employee(
        self, employee_ids: list[uuid.UUID], cal: _MonthCalendar
    ) -> dict[uuid.UUID, float]:
        tz = ZoneInfo(cal.timezone)
        start_utc = datetime(cal.year, cal.month, 1, tzinfo=tz).astimezone(UTC)
        ny, nm = (cal.year + 1, 1) if cal.month == 12 else (cal.year, cal.month + 1)
        end_utc = datetime(ny, nm, 1, tzinfo=tz).astimezone(UTC)
        raw = await self._leaves.approved_paid_in_range(employee_ids, start_utc, end_utc)
        out: dict[uuid.UUID, float] = {}
        for emp_id, leaves in raw.items():
            total = 0.0
            for d in cal.working_dates:
                weight = 0.0
                for s, e, kind in leaves:
                    if s.astimezone(tz).date() <= d <= e.astimezone(tz).date():
                        weight = max(weight, 0.5 if kind is LeaveType.HALF_DAY else 1.0)
                total += weight
            out[emp_id] = total
        return out


def _already_holds(existing: Payslip | None, fresh: PayslipSnapshot) -> bool:
    """True when the person was already emailed a slip with exactly these figures.

    A month is released again to pick up someone skipped the first time (no
    compensation on file yet) or after one person's attendance was corrected.
    Everyone whose slip did not move already has it in their inbox; sending it
    twice reads as a correction that is not there. Only the money and the days
    are compared: a retitled department or a new finalizer is not a new slip.
    """
    if existing is None or existing.emailed_at is None:
        return False
    return (
        existing.monthly_ctc_minor,
        existing.gross_minor,
        existing.net_minor,
        existing.reimbursement_minor,
        existing.adjustments,
        existing.breakdown,
        existing.prorated_breakdown,
        existing.total_days,
        existing.working_days,
        existing.present_days,
        existing.paid_leave_days,
        existing.payable_days,
    ) == (
        fresh.monthly_ctc_minor,
        fresh.gross_minor,
        fresh.net_minor,
        fresh.reimbursement_minor,
        fresh.adjustments,
        fresh.breakdown,
        fresh.prorated_breakdown,
        fresh.total_days,
        fresh.working_days,
        fresh.present_days,
        fresh.paid_leave_days,
        fresh.payable_days,
    )


def _present_days(summary: AttendanceMonthSummary | None) -> float:
    """Days worked this month. Regularized days are already FULL_DAY, so they are
    not added again; half days count as 0.5.

    Out-of-office days are added too. They are worked days that leave no session
    behind - nobody punches at the warehouse - so without this they would be paid
    as absence, which is the whole reason the feature exists. The value is already
    fractional (a half day away is 0.5) and each such day is counted once, since
    attendance gives it its own status rather than also calling it full or half.
    """
    if summary is None:
        return 0.0
    return (
        summary.full_days
        + summary.late_days
        + 0.5 * summary.half_days
        + summary.out_of_office_days
        # The worked half of a half-day-leave day. Before this status existed
        # the day counted here as a plain half day, so leaving it out would
        # silently dock half a day's pay for every approved half-day leave.
        # The other half arrives as paid leave via `_leave_days_by_employee`,
        # which already weights HALF_DAY at 0.5.
        + 0.5 * summary.half_day_leave_days
    )


def _holder(bank: PayoutAccount | None, employee_name: str) -> str:
    """The register's account-holder column. A personal account is the
    employee's own, and Circle sends no holder name, so it carries their name;
    a salary account shows exactly what HR entered, blank included."""
    if bank is None:
        return ""
    if bank.source is PayrollAccount.PERSONAL:
        return bank.holder_name or employee_name
    return bank.holder_name or ""
