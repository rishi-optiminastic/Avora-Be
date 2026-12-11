"""Notice period for a resignation.

The last working day is not the employee's choice: it is the date they resign
plus their notice period, which depends on whether they are still on probation.
"""

from __future__ import annotations

from datetime import date, timedelta

PROBATION_NOTICE_DAYS = 15
CONFIRMED_NOTICE_DAYS = 30


def notice_days(*, on_probation: bool) -> int:
    return PROBATION_NOTICE_DAYS if on_probation else CONFIRMED_NOTICE_DAYS


def last_working_day(resigned_on: date, *, on_probation: bool) -> date:
    return resigned_on + timedelta(days=notice_days(on_probation=on_probation))
