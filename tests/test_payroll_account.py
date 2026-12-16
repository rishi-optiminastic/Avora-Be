"""Two bank accounts per person, and which one payroll pays into.

The company salary account lives in Avora; the personal account comes from
Circle. The sync fills only the personal columns - writing into the salary
columns is the bug that once overwrote corporate accounts - and HR picks
which account payroll uses, automatic until they do.
"""

# ruff: noqa: F811

from __future__ import annotations

from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.payout_account import effective_choice, payout_account
from app.core.pii_crypto import decrypt_pii, encrypt_pii
from app.models.compensation import Compensation, PayrollAccount
from tests.conftest import _Seed, auth_headers
from tests.test_circle_import import FakeCircle, scheduler  # noqa: F401 (a fixture)
from tests.test_circle_sync import _ACCOUNT, _circle_pay, _comp, _seed_pay

Scheduler = tuple[Any, FakeCircle]


# --- the rule ----------------------------------------------------------------------------------


def test_automatic_uses_the_salary_account_once_it_exists(settings: Settings) -> None:
    both = Compensation(
        account_number_encrypted=encrypt_pii(settings, "111111111"),
        personal_account_number_encrypted=encrypt_pii(settings, "222222222"),
    )
    assert effective_choice(both) is PayrollAccount.SALARY


def test_automatic_falls_back_to_personal_while_no_salary_account(settings: Settings) -> None:
    joiner = Compensation(
        personal_bank_name="HDFC",
        personal_account_number_encrypted=encrypt_pii(settings, "222222222"),
        personal_ifsc_code="HDFC0001234",
    )
    account = payout_account(joiner)
    assert account.source is PayrollAccount.PERSONAL
    assert account.bank_name == "HDFC"
    assert decrypt_pii(settings, account.number_encrypted or "") == "222222222"


def test_an_explicit_choice_is_obeyed(settings: Settings) -> None:
    chose_personal = Compensation(
        payroll_account=PayrollAccount.PERSONAL,
        account_number_encrypted=encrypt_pii(settings, "111111111"),
        personal_account_number_encrypted=encrypt_pii(settings, "222222222"),
    )
    assert payout_account(chose_personal).source is PayrollAccount.PERSONAL


# --- the sync ----------------------------------------------------------------------------------


async def test_sync_fills_the_personal_account_and_never_the_salary_one(
    scheduler: Scheduler, seed: _Seed, db: AsyncSession, settings: Settings
) -> None:
    module, fake = scheduler
    await _seed_pay(db, settings, seed.report.id)
    fake.compensation = _circle_pay(salary_account_created=True)

    changed = await module.sync_records_for(seed.report.id)

    assert {"personal_account_number_encrypted", "salary_account_created"} <= set(changed)
    comp = await _comp(db, seed.report.id)
    assert comp is not None
    assert (comp.personal_bank_name, comp.personal_ifsc_code) == ("HDFC", "HDFC0001234")
    assert decrypt_pii(settings, comp.personal_account_number_encrypted or "") == _ACCOUNT
    assert comp.salary_account_created is True
    assert comp.personal_synced_at is not None
    # The company salary account is exactly as it was.
    assert (comp.bank_name, comp.ifsc_code) == ("Old Bank", "SBIN0000001")
    assert decrypt_pii(settings, comp.account_number_encrypted or "") == "999999999"
    # Same data again: nothing to do (the number is compared in the clear).
    assert await module.sync_records_for(seed.report.id) == []


async def test_sync_never_wipes_a_personal_account_circle_lost(
    scheduler: Scheduler, seed: _Seed, db: AsyncSession, settings: Settings
) -> None:
    module, fake = scheduler
    fake.compensation = _circle_pay()
    await module.sync_records_for(seed.report.id)
    fake.compensation = _circle_pay(bank={"bank_name": "", "account_number": "x", "ifsc_code": ""})

    await module.sync_records_for(seed.report.id)

    comp = await _comp(db, seed.report.id)
    assert comp is not None and comp.personal_bank_name == "HDFC"
    assert decrypt_pii(settings, comp.personal_account_number_encrypted or "") == _ACCOUNT


# --- choosing, over the API --------------------------------------------------------------------


def _url(seed: _Seed) -> str:
    return f"/api/v1/employees/{seed.report.id}/compensation/payroll-account"


async def test_hr_chooses_the_account_and_sees_what_payroll_uses(
    client: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    await _seed_pay(db, settings, seed.report.id)

    res = await client.put(
        _url(seed), json={"payroll_account": "personal"}, headers=auth_headers(settings, seed.admin)
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["payroll_account"] == "personal"
    assert body["payroll_account_effective"] == "personal"

    back = await client.put(
        _url(seed), json={"payroll_account": None}, headers=auth_headers(settings, seed.admin)
    )
    assert back.json()["payroll_account"] is None
    assert back.json()["payroll_account_effective"] == "salary"


async def test_the_person_cannot_redirect_their_own_salary(
    client: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    await _seed_pay(db, settings, seed.report.id)
    for who in (seed.report, seed.manager, seed.outsider):
        res = await client.put(
            _url(seed), json={"payroll_account": "personal"}, headers=auth_headers(settings, who)
        )
        assert res.status_code in (403, 404), f"{who.full_name}: {res.status_code}"


async def test_choosing_needs_a_signed_in_caller(client: AsyncClient, seed: _Seed) -> None:
    res = await client.put(_url(seed), json={"payroll_account": "personal"})
    assert res.status_code == 401


# --- the salary account HR enters in Circle ---------------------------------------------------

_KOTAK = {
    "holder_name": "Asha Rao",
    "bank_name": "Kotak Mahindra Bank",
    "account_number": "5512345678",
    "ifsc_code": "KKBK0000958",
}


async def test_salary_account_from_circle_becomes_the_salary_account(
    scheduler: Scheduler, seed: _Seed, db: AsyncSession, settings: Settings
) -> None:
    module, fake = scheduler
    await _seed_pay(db, settings, seed.report.id)
    fake.compensation = _circle_pay(salary_account=_KOTAK, salary_account_created=True)

    changed = await module.sync_records_for(seed.report.id)

    assert "account_number_encrypted" in changed
    comp = await _comp(db, seed.report.id)
    assert comp is not None
    assert (comp.account_holder_name, comp.bank_name, comp.ifsc_code) == (
        "Asha Rao",
        "Kotak Mahindra Bank",
        "KKBK0000958",
    )
    assert decrypt_pii(settings, comp.account_number_encrypted or "") == "5512345678"
    # The personal account is still the personal one, not mixed in.
    assert decrypt_pii(settings, comp.personal_account_number_encrypted or "") == _ACCOUNT
    # Automatic now pays into the new salary account.
    assert payout_account(comp).source is PayrollAccount.SALARY
    assert await module.sync_records_for(seed.report.id) == []


async def test_no_salary_account_in_circle_leaves_avoras_alone(
    scheduler: Scheduler, seed: _Seed, db: AsyncSession, settings: Settings
) -> None:
    """The accounts HR loaded in Avora stay for everyone Circle has none for."""
    module, fake = scheduler
    await _seed_pay(db, settings, seed.report.id)
    fake.compensation = _circle_pay(salary_account=None)

    await module.sync_records_for(seed.report.id)

    comp = await _comp(db, seed.report.id)
    assert comp is not None and comp.bank_name == "Old Bank"
    assert decrypt_pii(settings, comp.account_number_encrypted or "") == "999999999"


async def test_half_a_salary_account_is_never_mixed_in(
    scheduler: Scheduler, seed: _Seed, db: AsyncSession, settings: Settings
) -> None:
    module, fake = scheduler
    await _seed_pay(db, settings, seed.report.id)
    fake.compensation = _circle_pay(salary_account={**_KOTAK, "ifsc_code": "BAD"})

    await module.sync_records_for(seed.report.id)

    comp = await _comp(db, seed.report.id)
    assert comp is not None and comp.ifsc_code == "SBIN0000001"
    assert decrypt_pii(settings, comp.account_number_encrypted or "") == "999999999"
