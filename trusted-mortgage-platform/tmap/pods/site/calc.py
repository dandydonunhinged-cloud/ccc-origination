"""Calculator math for the public site, in one place.

Every function is pure, works in Decimal and rounds money to cents with ROUND_HALF_UP
only on the value it returns. Inputs outside a sensible range raise ValueError with a
message that is safe to show to a visitor. Results are estimates for illustration only.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any, Callable, Mapping

CENT = Decimal("0.01")
ZERO = Decimal(0)
MAX_MONEY = Decimal("1000000000")  # one billion: far above any loan we would see, below overflow trouble


def money(value: Decimal) -> Decimal:
    """Round to cents, half up. The only place money is rounded."""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def to_decimal(value: Any, label: str = "value") -> Decimal:
    """Decimal from a number or text such as '$1,250.50'. Booleans, NaN and infinity are refused."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{label} must be a number")
    if isinstance(value, Decimal):
        out = value
    else:
        text = str(value).strip().replace(",", "").replace("$", "").replace("%", "").strip()
        if not text:
            raise ValueError(f"{label} is required")
        try:
            out = Decimal(text)
        except InvalidOperation:
            raise ValueError(f"{label} must be a number") from None
    if not out.is_finite():
        raise ValueError(f"{label} must be a number")
    return out


def _bounded(value: Any, label: str, low: Decimal | int, high: Decimal | int, *, low_open: bool = False) -> Decimal:
    d = to_decimal(value, label)
    if d < low or (low_open and d == low) or d > high:
        left = "more than" if low_open else "at least"
        raise ValueError(f"{label} must be {left} {low:,} and at most {high:,}")
    return d


def _amount(value: Any, label: str, *, allow_zero: bool = False) -> Decimal:
    return _bounded(value, label, 0, MAX_MONEY, low_open=not allow_zero)


def _rate(value: Any, label: str = "Interest rate") -> Decimal:
    return _bounded(value, label, 0, 30)


def _payment_raw(principal: Decimal, rate_pct: Decimal, years: Decimal, interest_only: bool) -> Decimal:
    months = years * 12
    if months != months.to_integral_value():
        raise ValueError("Term must be a whole number of months")
    n = int(months)
    with localcontext() as ctx:
        ctx.prec = 50
        r = rate_pct / 1200
        if interest_only:
            return principal * r
        if r == 0:
            return principal / n
        return principal * r / (1 - (1 + r) ** -n)


def monthly_payment(principal, annual_rate_pct, years, interest_only: bool = False) -> Decimal:
    """Monthly principal-and-interest payment.

    With r = annual_rate_pct / 100 / 12 and n = years * 12:
      amortizing:     P * r / (1 - (1 + r) ** -n)
      0% rate:        P / n
      interest only:  P * r
    Principal must be above 0 and at most one billion, the rate 0 to 30 percent, and the
    term 1 to 50 years in whole months.
    """
    p = _amount(principal, "Loan amount")
    rate = _rate(annual_rate_pct)
    t = _bounded(years, "Term in years", 1, 50)
    return money(_payment_raw(p, rate, t, bool(interest_only)))


def pitia(principal, annual_rate_pct, years, annual_taxes=0, annual_insurance=0, monthly_hoa=0,
          interest_only: bool = False) -> Decimal:
    """Monthly PITIA: principal and interest + taxes / 12 + insurance / 12 + HOA dues.

    Taxes and insurance are yearly amounts, HOA is monthly. Each may be 0.
    """
    p = _amount(principal, "Loan amount")
    rate = _rate(annual_rate_pct)
    t = _bounded(years, "Term in years", 1, 50)
    taxes = _amount(annual_taxes, "Yearly property taxes", allow_zero=True)
    insurance = _amount(annual_insurance, "Yearly insurance", allow_zero=True)
    hoa = _amount(monthly_hoa, "Monthly HOA dues", allow_zero=True)
    return money(_payment_raw(p, rate, t, bool(interest_only)) + taxes / 12 + insurance / 12 + hoa)


def dscr(monthly_rent, monthly_pitia) -> Decimal:
    """Debt service coverage ratio: monthly_rent / monthly_pitia, rounded to two places.

    Above 1.00 the rent covers the housing payment. Rent may be 0; PITIA must be above 0.
    """
    rent = _amount(monthly_rent, "Monthly rent", allow_zero=True)
    debt = _amount(monthly_pitia, "Monthly PITIA")
    return (rent / debt).quantize(CENT, rounding=ROUND_HALF_UP)


def fix_and_flip(purchase, rehab, arv, loan_to_cost_pct, months, annual_rate_pct, closing_cost_pct) -> dict[str, Decimal]:
    """Rough numbers for a purchase-and-renovate deal.

      total_cost       = purchase + rehab
      loan_amount      = total_cost * loan_to_cost_pct / 100
      closing_costs    = purchase * closing_cost_pct / 100
      holding_interest = loan_amount * annual_rate_pct / 100 / 12 * months   (interest only, fully drawn,
                         so it is a cautious figure; real draws are released as work is finished)
      cash_needed      = total_cost - loan_amount + closing_costs
      profit_estimate  = arv - total_cost - closing_costs - holding_interest
                         (before selling costs, taxes, insurance and other carrying costs)
      arv_ratio_pct    = total_cost / arv * 100
      loan_to_arv_pct  = loan_amount / arv * 100
    """
    buy = _amount(purchase, "Purchase price")
    fix = _amount(rehab, "Rehab budget", allow_zero=True)
    value = _amount(arv, "After-repair value")
    ltc = _bounded(loan_to_cost_pct, "Loan to cost", 0, 100)
    hold = _bounded(months, "Months held", 1, 60)
    rate = _rate(annual_rate_pct)
    closing_pct = _bounded(closing_cost_pct, "Closing costs", 0, 20)
    with localcontext() as ctx:
        ctx.prec = 50
        total_cost = buy + fix
        loan = total_cost * ltc / 100
        closing = buy * closing_pct / 100
        interest = loan * rate / 1200 * hold
        return {
            "total_cost": money(total_cost),
            "loan_amount": money(loan),
            "closing_costs": money(closing),
            "cash_needed": money(total_cost - loan + closing),
            "holding_interest": money(interest),
            "profit_estimate": money(value - total_cost - closing - interest),
            "arv_ratio_pct": money(total_cost / value * 100),
            "loan_to_arv_pct": money(loan / value * 100),
        }


def cash_to_close(price, down_pct, closing_cost_pct, credits=0) -> dict[str, Decimal]:
    """Cash a buyer brings to closing.

      down_payment  = price * down_pct / 100
      closing_costs = price * closing_cost_pct / 100
      cash_to_close = max(0, down_payment + closing_costs - credits)
      loan_amount   = price - down_payment
    Credits (seller or lender) may not exceed the price.
    """
    cost = _amount(price, "Purchase price")
    down_rate = _bounded(down_pct, "Down payment", 0, 100)
    closing_rate = _bounded(closing_cost_pct, "Closing costs", 0, 20)
    credit = _bounded(credits, "Credits", 0, cost)
    with localcontext() as ctx:
        ctx.prec = 50
        down = cost * down_rate / 100
        closing = cost * closing_rate / 100
        return {
            "down_payment": money(down),
            "closing_costs": money(closing),
            "credits": money(credit),
            "cash_to_close": money(max(ZERO, down + closing - credit)),
            "loan_amount": money(cost - down),
        }


# -- calculator definitions: the form fields and how raw input maps to the functions above ----------
@dataclass(frozen=True)
class Field:
    name: str
    label: str
    hint: str = ""
    required: bool = True
    kind: str = "number"  # number | checkbox


@dataclass(frozen=True)
class Calculator:
    key: str
    title: str
    intro: str
    fields: tuple[Field, ...]
    run: Callable[[Mapping[str, Any]], dict[str, Decimal]]
    labels: dict[str, str]  # result key -> label, in display order


def _opt(raw: Mapping[str, Any], name: str):
    value = raw.get(name)
    return 0 if value is None or str(value).strip() == "" else value


def _checked(raw: Mapping[str, Any], name: str) -> bool:
    value = raw.get(name)
    return value is True or str(value).strip().lower() in ("on", "1", "true", "yes")


def _run_payment(raw):
    return {"monthly_payment": monthly_payment(raw.get("principal"), raw.get("rate"), raw.get("years"),
                                               _checked(raw, "interest_only"))}


def _run_dscr(raw):
    total = pitia(raw.get("principal"), raw.get("rate"), raw.get("years"), _opt(raw, "taxes"),
                  _opt(raw, "insurance"), _opt(raw, "hoa"), _checked(raw, "interest_only"))
    return {"monthly_pitia": total, "dscr": dscr(raw.get("rent"), total)}


def _run_flip(raw):
    return fix_and_flip(raw.get("purchase"), raw.get("rehab"), raw.get("arv"), raw.get("ltc"), raw.get("months"),
                        raw.get("rate"), raw.get("closing"))


def _run_cash(raw):
    return cash_to_close(raw.get("price"), raw.get("down"), raw.get("closing"), _opt(raw, "credits"))


CALCULATORS: dict[str, Calculator] = {c.key: c for c in (
    Calculator(
        "payment", "Monthly payment",
        "Principal and interest for a loan amount, rate and term that you enter. Taxes, insurance and "
        "dues are not included.",
        (Field("principal", "Loan amount ($)"), Field("rate", "Interest rate (percent per year)"),
         Field("years", "Term (years)"),
         Field("interest_only", "Interest-only payment", required=False, kind="checkbox")),
        _run_payment, {"monthly_payment": "Monthly principal and interest"}),
    Calculator(
        "dscr", "DSCR (rental coverage)",
        "Compares a property's monthly rent with its full housing payment: principal, interest, taxes, "
        "insurance and HOA dues.",
        (Field("rent", "Monthly rent ($)"), Field("principal", "Loan amount ($)"),
         Field("rate", "Interest rate (percent per year)"), Field("years", "Term (years)"),
         Field("taxes", "Property taxes per year ($)", "Leave blank if none", required=False),
         Field("insurance", "Insurance per year ($)", "Leave blank if none", required=False),
         Field("hoa", "HOA dues per month ($)", "Leave blank if none", required=False),
         Field("interest_only", "Interest-only payment", required=False, kind="checkbox")),
        _run_dscr, {"monthly_pitia": "Monthly payment (PITIA)", "dscr": "DSCR"}),
    Calculator(
        "fix-and-flip", "Fix and flip deal",
        "Rough cash needed, interest carried and profit for a purchase-and-renovate deal. Every figure "
        "comes from the numbers you enter.",
        (Field("purchase", "Purchase price ($)"), Field("rehab", "Rehab budget ($)"),
         Field("arv", "After-repair value ($)"), Field("ltc", "Loan to cost (percent)"),
         Field("months", "Months until sale"), Field("rate", "Interest rate (percent per year)"),
         Field("closing", "Closing costs (percent of purchase price)")),
        _run_flip, {"total_cost": "Purchase plus rehab", "loan_amount": "Loan amount",
                    "closing_costs": "Closing costs", "cash_needed": "Cash needed",
                    "holding_interest": "Interest while held", "profit_estimate": "Estimated profit before selling costs",
                    "arv_ratio_pct": "Purchase plus rehab as a percent of after-repair value",
                    "loan_to_arv_pct": "Loan as a percent of after-repair value"}),
    Calculator(
        "cash-to-close", "Cash to close",
        "The down payment and closing costs a buyer brings to the table, less any credits.",
        (Field("price", "Purchase price ($)"), Field("down", "Down payment (percent)"),
         Field("closing", "Closing costs (percent of price)"),
         Field("credits", "Seller or lender credits ($)", "Leave blank if none", required=False)),
        _run_cash, {"down_payment": "Down payment", "closing_costs": "Closing costs", "credits": "Credits",
                    "cash_to_close": "Cash to close", "loan_amount": "Loan amount"}),
)}


def run(key: str, raw: Mapping[str, Any]) -> dict[str, Decimal]:
    """Run one calculator by key from raw (text or numeric) input. Raises KeyError or ValueError."""
    return CALCULATORS[key].run(raw)


def display(key: str, value: Decimal) -> str:
    """Text for one result value: ratios plain, percents with a sign, money with a dollar sign."""
    if key == "dscr":
        return f"{value:,.2f}"
    if key.endswith("_pct"):
        return f"{value:,.2f}%"
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"
