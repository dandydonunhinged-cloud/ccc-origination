"""Free analysis tools for agents and investors. Pure arithmetic on what the user types; nothing is stored and no
figure here is an offer, a rate quote or an approval. Each result carries that statement."""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

NOTICE = ("An estimate from the figures entered, for discussion only. It is not a loan offer, a rate quote or an "
          "approval; actual terms depend on the full application, the property and the lender.")


def _d(value, what: str, *, low: Decimal = Decimal(0), high: Decimal | None = None) -> Decimal:
    try:
        d = Decimal(str(value).replace(",", "").replace("$", "").replace("%", "").strip())
    except (InvalidOperation, ValueError):
        raise ValueError(f"{what} is not a number") from None
    if not d.is_finite() or d < low or (high is not None and d > high):
        raise ValueError(f"{what} is out of range")
    return d


def _money(d: Decimal) -> str:
    return str(d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def payment(amount, rate_pct, term_months, interest_only: bool = False) -> Decimal:
    a = _d(amount, "the loan amount", high=Decimal(100_000_000))
    r = _d(rate_pct, "the rate", high=Decimal(30)) / 100 / 12
    n = int(_d(term_months, "the term", low=Decimal(1), high=Decimal(480)))
    if interest_only:
        return (a * r).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if r == 0:
        return (a / n).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    p = a * r / (1 - (1 + r) ** -n)
    return p.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def dscr(*, rent, taxes_yearly, insurance_yearly, hoa_monthly=0, amount, rate_pct, term_months=360,
         interest_only: bool = False) -> dict:
    """Debt service coverage: monthly rent over principal, interest, taxes, insurance and dues."""
    rent_m = _d(rent, "the monthly rent", high=Decimal(10_000_000))
    pi = payment(amount, rate_pct, term_months, interest_only)
    piti = (pi + _d(taxes_yearly, "the yearly taxes") / 12 + _d(insurance_yearly, "the yearly insurance") / 12
            + _d(hoa_monthly, "the monthly dues")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    ratio = (rent_m / piti).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if piti else None
    return {"principal_and_interest": _money(pi), "monthly_housing_cost": _money(piti),
            "dscr": str(ratio) if ratio is not None else None,
            "reading": None if ratio is None else ("covers the payment" if ratio >= 1 else "does not cover the payment"),
            "notice": NOTICE}


def max_purchase(*, monthly_income, monthly_debts, rate_pct, down_payment_pct, taxes_insurance_pct_yearly="2.5",
                 dti_pct="43", term_months=360) -> dict:
    """The price whose payment keeps total debt to income at the limit entered."""
    income = _d(monthly_income, "the monthly income", high=Decimal(10_000_000))
    debts = _d(monthly_debts, "the monthly debts")
    dti = _d(dti_pct, "the debt-to-income limit", low=Decimal(1), high=Decimal(65)) / 100
    down = _d(down_payment_pct, "the down payment", high=Decimal(99)) / 100
    ti = _d(taxes_insurance_pct_yearly, "taxes and insurance", high=Decimal(10)) / 100 / 12
    room = income * dti - debts
    if room <= 0:
        return {"max_price": "0.00", "max_payment": "0.00", "notice": NOTICE}
    per_dollar_loan = payment(1_000_000, rate_pct, term_months) / 1_000_000
    # payment(price) = price*(1-down)*per_dollar_loan + price*ti
    price = room / ((1 - down) * per_dollar_loan + ti)
    return {"max_price": _money(price), "max_payment": _money(room), "loan_amount": _money(price * (1 - down)),
            "notice": NOTICE}


def flip(*, purchase, rehab, after_repair_value, months, rate_pct, points_pct="2", closing_costs_pct="3",
         selling_costs_pct="8", ltc_pct="90") -> dict:
    """A fix-and-flip at a glance: cash needed, carrying cost and profit."""
    p = _d(purchase, "the purchase price", high=Decimal(100_000_000))
    r = _d(rehab, "the rehab budget", high=Decimal(100_000_000))
    arv = _d(after_repair_value, "the after-repair value", high=Decimal(200_000_000))
    m = _d(months, "the months held", low=Decimal(1), high=Decimal(36))
    loan = ((p + r) * _d(ltc_pct, "loan to cost", high=Decimal(100)) / 100)
    interest = loan * _d(rate_pct, "the rate", high=Decimal(30)) / 100 / 12 * m
    points = loan * _d(points_pct, "the points", high=Decimal(10)) / 100
    closing = p * _d(closing_costs_pct, "closing costs", high=Decimal(10)) / 100
    selling = arv * _d(selling_costs_pct, "selling costs", high=Decimal(15)) / 100
    cash = p + r + closing + points - loan
    profit = arv - p - r - interest - points - closing - selling
    return {"loan_amount": _money(loan), "cash_needed": _money(cash), "interest_carry": _money(interest),
            "profit": _money(profit), "return_on_cash_pct": str((profit / cash * 100).quantize(Decimal("0.1")))
            if cash > 0 else None, "arv_ltv_pct": str((loan / arv * 100).quantize(Decimal("0.1"))) if arv else None,
            "notice": NOTICE}
