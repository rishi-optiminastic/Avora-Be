"""Keep Avora's copy of pay in step with Circle.

Circle wins for pay: HR edits it only in Circle, and payroll runs off the copy
kept here. Only the fields Circle owns are written (CTC, currency, period,
PF); the target bonus and note stay Avora's.

Bank: Circle holds the person's PERSONAL account, Avora the company salary
account. The personal one is copied into its own `personal_*` columns, with
Circle's "salary account created" flag; the salary account is never written
here (`CIRCLE_BANK_FIELDS` enforces it). Payroll picks between the two - see
`app/core/payout_account.py`. Rules:

- A value Circle has replaces Avora's.
- A value Circle lacks (or sends in a form Avora would reject) never wipes
  Avora's: the existing value stays and the field NAME is logged.
- The effective date is filled from Circle's joining date only when empty and
  Circle's CTC is being applied.

Every applied change is audited as `circle-sync`, naming the fields, never
the values. Run per employee by `worker/circle_documents_scheduler.py`; the
caller commits.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from cryptography.fernet import InvalidToken

from app.core.config import Settings
from app.core.exceptions import NotFoundError
from app.core.logging import get_logger
from app.core.pii_crypto import decrypt_pii, encrypt_pii
from app.models.compensation import Compensation, PayPeriod
from app.models.employee import Employee
from app.repositories.audit import AuditRepository
from app.repositories.compensation import (
    CIRCLE_BANK_FIELDS,
    CircleValue,
    CompensationRepository,
)
from app.services.circle_client import CircleClient
from app.services.circle_document_sync import SYNC_ACTOR
from app.services.circle_values import amount_minor, parse_date

logger = get_logger("app.circle_compensation")

CIRCLE_CURRENCY = "INR"
_IFSC = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")


def circle_values(data: dict[str, Any]) -> dict[str, CircleValue]:
    """What Circle's reply says, as Avora columns; None = Circle has nothing
    usable for that field. The bank block is handled by `personal_bank_values`."""
    amount = amount_minor(data.get("annual_ctc_inr"))
    pf = data.get("pf_enabled")
    return {
        "amount_minor": amount,
        "currency": CIRCLE_CURRENCY if amount is not None else None,
        "period": PayPeriod.ANNUAL if amount is not None else None,
        "pf_enabled": pf if isinstance(pf, bool) else None,
    }


def personal_bank_values(data: dict[str, Any]) -> dict[str, CircleValue]:
    """Circle's personal account and salary-account flag, cleaned; None where
    Circle has nothing usable. An account number that is not 6-20 digits, or
    an IFSC that is not one, is dropped rather than stored."""
    raw = data.get("bank")
    bank: dict[str, Any] = raw if isinstance(raw, dict) else {}
    number = "".join(str(bank.get("account_number") or "").split())
    ifsc = str(bank.get("ifsc_code") or "").strip().upper()
    name = str(bank.get("bank_name") or "").strip()
    created = data.get("salary_account_created")
    return {
        "personal_bank_name": name[:128] or None,
        "personal_account_number": number if number.isdigit() and 6 <= len(number) <= 20 else None,
        "personal_ifsc_code": ifsc if _IFSC.match(ifsc) else None,
        "salary_account_created": created if isinstance(created, bool) else None,
    }


class CircleCompensationSync:
    def __init__(
        self,
        compensation: CompensationRepository,
        audit: AuditRepository,
        settings: Settings,
        client: CircleClient,
    ) -> None:
        self._compensation = compensation
        self._audit = audit
        self._settings = settings
        self._client = client

    async def sync(self, employee: Employee) -> list[str]:
        """Apply Circle's pay; returns the names of the fields changed."""
        try:
            data = await self._client.compensation(employee.work_email)
        except NotFoundError:
            return []
        record = await self._compensation.get_for_employee(employee.id)
        changes, kept = self._diff(record, circle_values(data))
        joining = parse_date(data.get("joining_date"))
        if joining is not None and _lacks_effective_date(record, changes):
            changes["effective_date"] = joining
        if kept:
            logger.info(
                "circle_compensation_kept",
                extra={"employee": str(employee.id), "fields": sorted(kept)},
            )
        changes.update(await self._personal_bank_changes(record, data))
        if not changes:
            return []
        pay = {k: v for k, v in changes.items() if k not in CIRCLE_BANK_FIELDS}
        bank = {k: v for k, v in changes.items() if k in CIRCLE_BANK_FIELDS}
        if pay:
            await self._compensation.apply_circle(employee.id, pay)
        if bank:
            bank["personal_synced_at"] = datetime.now(UTC)
            await self._compensation.apply_circle_bank(employee.id, bank)
        # Field NAMES only in the audit trail, never an account number.
        changed = sorted(changes)
        await self._audit.append(
            actor=SYNC_ACTOR,
            action="compensation.circle_sync",
            target=f"employee:{employee.id}:{','.join(changed)}",
        )
        return changed

    async def _personal_bank_changes(
        self, record: Compensation | None, data: dict[str, Any]
    ) -> dict[str, CircleValue]:
        """The personal-account columns that differ from what Avora holds.

        Like pay, a value Circle lacks never wipes Avora's. The account number
        is compared in the clear (Fernet ciphertext differs on every encrypt)
        and stored encrypted.
        """
        incoming = personal_bank_values(data)
        changes: dict[str, CircleValue] = {}
        for field in ("personal_bank_name", "personal_ifsc_code", "salary_account_created"):
            value = incoming[field]
            if value is not None and value != self._current(record, field):
                changes[field] = value
        number = incoming["personal_account_number"]
        if isinstance(number, str) and number != self._current_personal_number(record):
            changes["personal_account_number_encrypted"] = encrypt_pii(self._settings, number)
        return changes

    def _current_personal_number(self, record: Compensation | None) -> str | None:
        if record is None or not record.personal_account_number_encrypted:
            return None
        try:
            return decrypt_pii(self._settings, record.personal_account_number_encrypted)
        except InvalidToken:
            # Unreadable (a rotated key): treat as unknown so Circle's copy wins.
            return None

    def _diff(
        self, record: Compensation | None, incoming: dict[str, CircleValue]
    ) -> tuple[dict[str, CircleValue], list[str]]:
        """The columns to write, and the fields Avora keeps because Circle had
        nothing for them."""
        changes: dict[str, CircleValue] = {}
        kept: list[str] = []
        for field, value in incoming.items():
            current = self._current(record, field)
            if value is None:
                if current is not None:
                    kept.append(field)
                continue
            if value != current:
                changes[field] = value
        return changes, kept

    def _current(self, record: Compensation | None, field: str) -> CircleValue:
        if record is None:
            return None
        value: CircleValue = getattr(record, field)
        return value


def _lacks_effective_date(record: Compensation | None, changes: dict[str, CircleValue]) -> bool:
    """Fill-only, and only alongside Circle's CTC: the joining date says when
    Circle's pay began, not when a figure HR entered in Avora did."""
    if "amount_minor" not in changes:
        return False
    return record is None or record.effective_date is None
