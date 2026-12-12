"""Business days for consumer disclosure timing (12 CFR 1026.2(a)(6)).

Two definitions apply:
- general: a day the company's offices are open for business. Used for the Loan Estimate delivery deadline
  and for re-disclosing after a changed circumstance.
- specific: every calendar day except Sundays and the legal public holidays of 5 U.S.C. 6103(a). Used for
  the waiting periods (seven days after the Loan Estimate, three days after the Closing Disclosure, four
  days for a revised Loan Estimate) and for the mailbox rule.

Where the rule is unclear the safer reading is used. A holiday falling on a weekend is treated as a holiday
on both its actual date and its observed date when counting waiting periods (the wait can only get longer),
and as closed on the observed date only when counting the company's own deadlines (the deadline can only
get earlier).
"""
from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache

SUNDAY = 6
DEFAULT_OPEN_DAYS = frozenset({0, 1, 2, 3, 4})  # Monday to Friday


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


@lru_cache(maxsize=64)
def legal_holidays(year: int) -> dict[date, str]:
    """The legal public holidays of 5 U.S.C. 6103(a) on their actual dates."""
    h = {
        date(year, 1, 1): "New Year's Day",
        _nth_weekday(year, 1, 0, 3): "Birthday of Martin Luther King, Jr.",
        _nth_weekday(year, 2, 0, 3): "Washington's Birthday",
        _last_weekday(year, 5, 0): "Memorial Day",
        date(year, 7, 4): "Independence Day",
        _nth_weekday(year, 9, 0, 1): "Labor Day",
        _nth_weekday(year, 10, 0, 2): "Columbus Day",
        date(year, 11, 11): "Veterans Day",
        _nth_weekday(year, 11, 3, 4): "Thanksgiving Day",
        date(year, 12, 25): "Christmas Day",
    }
    if year >= 2021:
        h[date(year, 6, 19)] = "Juneteenth National Independence Day"
    return h


def observed(d: date) -> date:
    """Saturday holidays are observed the Friday before, Sunday holidays the Monday after."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


@lru_cache(maxsize=64)
def _strict(year: int) -> frozenset[date]:
    days = set()
    for y in (year - 1, year, year + 1):  # an observed date can fall in the neighbouring year
        for d in legal_holidays(y):
            days.add(d)
            days.add(observed(d))
    return frozenset(x for x in days if x.year == year)


@lru_cache(maxsize=64)
def _observed(year: int) -> frozenset[date]:
    days = set()
    for y in (year - 1, year, year + 1):
        for d in legal_holidays(y):
            days.add(observed(d))
    return frozenset(x for x in days if x.year == year)


def is_specific_business_day(d: date) -> bool:
    return d.weekday() != SUNDAY and d not in _strict(d.year)


def is_general_business_day(d: date, open_days=DEFAULT_OPEN_DAYS) -> bool:
    return d.weekday() in open_days and d not in _observed(d.year)


def add_specific(d: date, n: int) -> date:
    """The nth specific business day after d (d itself is not counted)."""
    while n > 0:
        d += timedelta(days=1)
        if is_specific_business_day(d):
            n -= 1
    return d


def add_general(d: date, n: int, open_days=DEFAULT_OPEN_DAYS) -> date:
    while n > 0:
        d += timedelta(days=1)
        if is_general_business_day(d, open_days):
            n -= 1
    return d


def previous_general(d: date, open_days=DEFAULT_OPEN_DAYS) -> date:
    """The last general business day before d."""
    d -= timedelta(days=1)
    while not is_general_business_day(d, open_days):
        d -= timedelta(days=1)
    return d
