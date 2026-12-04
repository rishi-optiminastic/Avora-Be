# Attendance rules

What decides a day's status, in the order the classifier applies it.
Source of truth: `app/core/attendance.py` (`classify_day`). Every threshold here
is a column on `attendance_policy`, editable in **Admin → Office Hours** - the
numbers in brackets are what the live policy is set to today.

## The policy, today

| Setting                | Column                                  | Live value                                  |
| ---------------------- | --------------------------------------- | ------------------------------------------- |
| Work day               | `work_start_minute` / `work_end_minute` | 09:00 - 17:00                               |
| Working days           | `working_days_per_week`                 | 6 (Mon-Sat, 2nd and 4th Saturday off)       |
| Late after             | `work_start_minute + buffer_minutes`    | **09:30**                                   |
| Full day needs         | `full_day_min_minutes`                  | **480 min (8h)**                            |
| Grace on that          | `full_day_grace_minutes`                | 30 min, **only before `strict_hours_from`** |
| Strict from            | `strict_hours_from`                     | 2026-12-04                                  |
| Half day under         | `half_day_min_minutes`                  | 240 min (4h)                                |
| Late arrivals allowed  | `monthly_late_allowance`                | 3 per month                                 |
| Regularization credits | `monthly_regularizations`               | 3 per month                                 |

## The statuses

**LATE IN** - clocked in after `work_start + buffer`, so after **09:30**. Being
late is a fact recorded on the day, not a status by itself: a late day that
still makes its hours is a FULL_DAY, flagged late.

**FULL DAY** - the hours owed were worked:

- arrived on time (≤ 09:30) → owes **480 min**
- arrived late → owes **480 min from the actual arrival**, not from 09:00

Arriving late does not shorten the day owed. It is deliberately not capped at a
half day either: an 11:00 start followed by nine hours of work is a full day,
because the policy penalises lateness by owing _more_, not by making the day
unsalvageable.

**HALF DAY** - any of:

- worked under **240 min**, or
- arrived on time but did not reach the hours owed (e.g. 7h55 from 2026-12-04), or
- the **4th or later** late arrival in the same calendar month, however many
  hours were worked

**ABSENT** - no punch at all. Regularizable: a missed biometric scan looks
identical to not turning up, so it is never a dead end.

**PRESENT** - the day is still running and the hours are not final. An on-time
person mid-afternoon is PRESENT, never a premature HALF_DAY.

**ON LEAVE / HALF_DAY_LEAVE** - an approved paid leave covers the day.

## Hours are counted clock-in to clock-out

No break deduction. The configured day (09:00-17:00) is exactly 480 minutes,
so from `strict_hours_from` an on-time arrival has **no slack**: clocking in at
09:10 means clocking out at 17:10 or later.

## Regularization - the two kinds

Both go to the direct manager or HR (never self-approved).

**Credit** - no times given. "Count this day as full anyway." Spends one of the
3 monthly credits and forces FULL_DAY whatever the hours say.

**Time correction** - times given. "I was here until 19:00, I forgot to punch
out." Approval writes the stated times onto that day's work session and spends
**no credit**. The day is then judged on those corrected hours like any other,
so a correction states a fact rather than granting an outcome - six real hours
is still a half day. Also fixes a forgotten clock-_in_, and a day with no
session at all.

The server checks the stated times fall on the day being corrected, in the
office timezone, and are not in the future.

## Why a day is never reclassified by a policy change

`strict_hours_from` is the date the grace stops applying. Days before it keep
the grace they were worked under. This is not a nicety: a half day is worth
**0.5 of a present day** in payroll (`attendance_service.py`), and dropping the
grace retroactively moved **178 of November's 582 days** from full to half in
one stroke. Payroll's `POLICY_EFFECTIVE_DATE` guards the alternate-Saturday
rule the same way, for the same reason.

When tightening a rule, set the effective date to today or later. Never to a
past date.
