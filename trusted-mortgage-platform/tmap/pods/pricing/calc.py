"""The one calculation library for loan figures.

Money is whole cents (int). Rates and ratios are Decimal percents (7.25 means 7.25%).
Every ratio is rounded half-up to two places; payments are rounded half-up to the cent.
A figure that cannot be computed (a zero or missing denominator) is None, never zero:
"unknown" must never read as "passes".
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Iterable

D = Decimal
TWO = D("0.01")


def _cents(x: Decimal) -> int:
    return int(x.quantize(D(1), rounding=ROUND_HALF_UP))


def pct(numer: int | None, denom: int | None) -> Decimal | None:
    """numer / denom as a percent, two places. None when either is missing or denom is not positive."""
    if numer is None or not denom or denom <= 0:
        return None
    return (D(numer) * 100 / D(denom)).quantize(TWO, rounding=ROUND_HALF_UP)


def monthly_payment(principal: int, annual_rate_pct: Decimal, term_months: int, interest_only: bool = False) -> int:
    """Principal and interest per month, in cents."""
    if principal < 0 or term_months <= 0 or annual_rate_pct < 0:
        raise ValueError("principal, rate and term must not be negative, and term must be positive")
    r = D(annual_rate_pct) / 100 / 12
    if interest_only:
        return _cents(D(principal) * r)
    if r == 0:
        return _cents(D(principal) / term_months)
    factor = (1 + r) ** term_months
    return _cents(D(principal) * r * factor / (factor - 1))


def pitia(pi: int, annual_taxes: int | None, annual_insurance: int | None, monthly_hoa: int | None) -> int:
    """Principal, interest, taxes, insurance and association dues per month, in cents."""
    return pi + _cents(D(annual_taxes or 0) / 12) + _cents(D(annual_insurance or 0) / 12) + (monthly_hoa or 0)


def dscr(monthly_rent: int | None, monthly_pitia: int | None) -> Decimal | None:
    if monthly_rent is None or not monthly_pitia or monthly_pitia <= 0:
        return None
    return (D(monthly_rent) / D(monthly_pitia)).quantize(TWO, rounding=ROUND_HALF_UP)


def dti(monthly_debts: int | None, monthly_income: int | None) -> Decimal | None:
    return pct(monthly_debts, monthly_income)


def reserves_months(liquid: int | None, monthly_pitia: int | None) -> Decimal | None:
    if liquid is None or not monthly_pitia or monthly_pitia <= 0:
        return None
    return (D(liquid) / D(monthly_pitia)).quantize(TWO, rounding=ROUND_FLOOR)


def max_loan(base: int | None, max_pct: Decimal | None) -> int | None:
    """The largest loan a percent limit allows on a base, rounded down to the cent."""
    if base is None or max_pct is None:
        return None
    return int((D(base) * D(max_pct) / 100).quantize(D(1), rounding=ROUND_FLOOR))


@dataclass(frozen=True)
class Collateral:
    owned: bool
    purchase_price: int | None = None
    as_is_value: int | None = None
    rehab_budget: int | None = None
    after_repair_value: int | None = None
    existing_liens: int | None = None
    monthly_rent: int | None = None
    annual_taxes: int | None = None
    annual_insurance: int | None = None
    monthly_hoa: int | None = None

    @property
    def value(self) -> int | None:
        """Value used for LTV: for a purchase the lower of price and value; for owned property its value."""
        if self.owned:
            return self.as_is_value
        known = [v for v in (self.purchase_price, self.as_is_value) if v is not None]
        return min(known) if known else None

    @property
    def cost_basis(self) -> int | None:
        """What the project costs: price (or as-is value when already owned) plus rehab."""
        base = self.as_is_value if self.owned else self.purchase_price
        return None if base is None else base + (self.rehab_budget or 0)


@dataclass
class DealMetrics:
    loan: int
    value: int | None
    cost: int | None
    arv: int | None
    ltv: Decimal | None
    ltc: Decimal | None
    arv_ltv: Decimal | None
    monthly_pi: int | None = None
    monthly_pitia: int | None = None
    dscr: Decimal | None = None
    unknown: list[str] = field(default_factory=list)


def _sum(values: Iterable[int | None]) -> int | None:
    values = list(values)
    return None if any(v is None for v in values) or not values else sum(values)


def deal_metrics(loan: int, props: list[Collateral], *, rate_pct: Decimal | None = None,
                 term_months: int | None = None, interest_only: bool = False) -> DealMetrics:
    """Ratios across every property securing one loan. A total with any missing part is unknown."""
    value = _sum(p.value for p in props)
    cost = _sum(p.cost_basis for p in props)
    arv = _sum((p.after_repair_value if p.after_repair_value is not None else
                (p.as_is_value if not p.rehab_budget else None)) for p in props)
    m = DealMetrics(loan=loan, value=value, cost=cost, arv=arv,
                    ltv=pct(loan, value), ltc=pct(loan, cost), arv_ltv=pct(loan, arv))
    for name in ("value", "cost", "arv"):
        if getattr(m, name) is None:
            m.unknown.append(name)
    if rate_pct is not None and term_months:
        m.monthly_pi = monthly_payment(loan, D(rate_pct), term_months, interest_only)
        m.monthly_pitia = (m.monthly_pi + sum(pitia(0, p.annual_taxes, p.annual_insurance, p.monthly_hoa)
                                              for p in props))
        rent = _sum(p.monthly_rent for p in props)
        m.dscr = dscr(rent, m.monthly_pitia)
        if rent is None:
            m.unknown.append("rent")
    else:
        m.unknown.append("rate")
    return m
