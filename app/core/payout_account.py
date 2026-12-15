"""Which bank account a person's salary is paid into.

A person can have two: the company salary account HR sets up in Avora, and
the personal account they gave Circle. HR picks one per person; until they
do, the salary account is used once it has a number, the personal one until
then - so a joiner whose salary account is not open yet still gets paid.

One rule, read by every payout path (the payroll registers, payout
verification), so the account the bank file names and the one a payout is
checked against can never disagree.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.models.compensation import Compensation, PayrollAccount


@dataclass(frozen=True)
class PayoutAccount:
    source: PayrollAccount
    holder_name: str | None
    bank_name: str | None
    #: Fernet ciphertext, decrypted only by the caller that needs the digits.
    number_encrypted: str | None
    ifsc_code: str | None


def effective_choice(comp: Compensation) -> PayrollAccount:
    if comp.payroll_account is not None:
        return comp.payroll_account
    if comp.account_number_encrypted:
        return PayrollAccount.SALARY
    if comp.personal_account_number_encrypted:
        return PayrollAccount.PERSONAL
    return PayrollAccount.SALARY


def payout_account(comp: Compensation) -> PayoutAccount:
    """The account payroll should pay into. A choice HR made is obeyed even if
    that account is empty: the register then shows a blank account, which is a
    visible problem, rather than silently paying somewhere HR did not pick."""
    if effective_choice(comp) is PayrollAccount.PERSONAL:
        return PayoutAccount(
            source=PayrollAccount.PERSONAL,
            # Circle does not send a holder name; the register falls back to
            # the employee's own name, which is whose personal account it is.
            holder_name=None,
            bank_name=comp.personal_bank_name,
            number_encrypted=comp.personal_account_number_encrypted,
            ifsc_code=comp.personal_ifsc_code,
        )
    return PayoutAccount(
        source=PayrollAccount.SALARY,
        holder_name=comp.account_holder_name,
        bank_name=comp.bank_name,
        number_encrypted=comp.account_number_encrypted,
        ifsc_code=comp.ifsc_code,
    )
