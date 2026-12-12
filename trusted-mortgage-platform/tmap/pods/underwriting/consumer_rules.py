"""Consumer (residential) underwriting rules: income, payment, ratios, programs, waiting periods.

Pure functions over plain values: no database. Money is whole cents, ratios are Decimal percentages.
A figure that is not known is None, and a rule that needs it answers "unknown"; unknown never passes.

The agency figures below are starting values carried from the old shadow engine and current published
guidance as of TABLES_AS_OF. They change: each one names its source, and the weekly review asks for them
to be confirmed every January. Loan limits are not here: they are county-specific, change every year,
and are recorded by a person in ProgramLimit.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

D = Decimal
TABLES_AS_OF = "2026-01"

# -- program tables --------------------------------------------------------------------------------
CONVENTIONAL = {
    "min_score": 620,
    "dti_standard": D(45), "dti_max": D(50),     # above 45 needs a strong compensating factor
    # occupancy -> units -> (purchase, rate/term refinance, cash-out) max LTV
    "max_ltv": {"primary": {1: (97, 97, 80), 2: (85, 85, 75), 3: (75, 75, 75), 4: (75, 75, 75)},
                "second_home": {1: (90, 90, 75)},
                "investment": {1: (85, 75, 75), 2: (75, 75, 70), 3: (75, 75, 70), 4: (75, 75, 70)}},
    "reserves": {"primary": {1: 0, 2: 2, 3: 6, 4: 6}, "second_home": {1: 2},
                 "investment": {1: 6, 2: 6, 3: 6, 4: 6}},
    "mi_above_ltv": D(80),
    "source": "Fannie Mae Selling Guide B2-1.1, B3-6-02 and Eligibility Matrix",
}
FHA = {
    "min_score": 500, "full_ltv_score": 580, "max_ltv": D("96.5"), "low_score_max_ltv": D(90),
    "dti_standard": D(43), "dti_max": D("56.99"), "occupancy": ("primary",),
    "reserves": {1: 0, 2: 0, 3: 3, 4: 3},
    "ufmip_pct": D("1.75"), "cash_out_max_ltv": D(80),
    "source": "HUD Handbook 4000.1 II.A; Mortgagee Letter 2023-05 (annual MIP)",
}
# Annual MIP (percent of base loan) by term, size and LTV.  (max_ltv_inclusive, pct) bands per bracket.
FHA_MIP_LARGE_LOAN = 726_200_00
FHA_MIP = {
    "long": {"small": [(D(95), D("0.50")), (D(100), D("0.55"))], "large": [(D(95), D("0.70")), (D(100), D("0.75"))]},
    "short": {"small": [(D(90), D("0.15")), (D(100), D("0.40"))],
              "large": [(D(78), D("0.15")), (D(90), D("0.40")), (D(100), D("0.65"))]},
}
VA = {
    "max_ltv": D(100), "cash_out_max_ltv": D(90), "dti_benchmark": D(41), "residual_cushion": D("1.20"),
    "occupancy": ("primary",), "maintenance_per_sqft_cents": 14,
    "source": "VA Lender's Handbook M26-7 ch. 4 and 8; 38 U.S.C. 3729 funding fee",
}
# Funding fee percent: (purchase or regular refinance) by down payment, first use vs subsequent use.
VA_FUNDING_FEE = {"first": [(D(5), D("2.15")), (D(10), D("1.50")), (None, D("1.25"))],
                  "subsequent": [(D(5), D("3.30")), (D(10), D("1.50")), (None, D("1.25"))]}
VA_FUNDING_FEE_IRRRL = D("0.50")
VA_FUNDING_FEE_CASH_OUT = {"first": D("2.15"), "subsequent": D("3.30")}
VA_REGION = {**{s: "northeast" for s in "CT ME MA NH NJ NY PA RI VT".split()},
             **{s: "midwest" for s in "IL IN IA KS MI MN MO NE ND OH SD WI".split()},
             **{s: "south" for s in "AL AR DE DC FL GA KY LA MD MS NC OK SC TN TX VA WV PR".split()},
             **{s: "west" for s in "AK AZ CA CO HI ID MT NV NM OR UT WA WY".split()}}
# Monthly residual income in whole dollars by household size 1-5, then per extra member.
VA_RESIDUAL = {
    "80k_or_more": {"northeast": (450, 755, 909, 1025, 1062), "midwest": (441, 738, 889, 1003, 1039),
                    "south": (441, 738, 889, 1003, 1039), "west": (491, 823, 990, 1117, 1158), "extra": 80},
    "under_80k": {"northeast": (390, 654, 788, 888, 921), "midwest": (382, 641, 772, 868, 902),
                  "south": (382, 641, 772, 868, 902), "west": (425, 713, 859, 967, 1004), "extra": 75},
}
# Waiting periods in months from the event's completion (discharge, dismissal, sale or deed date).
WAITING_MONTHS = {
    "conventional": {"bankruptcy_ch7": 48, "bankruptcy_ch13_discharged": 24, "bankruptcy_ch13_dismissed": 48,
                     "foreclosure": 84, "short_sale": 48, "deed_in_lieu": 48},
    "fha": {"bankruptcy_ch7": 24, "bankruptcy_ch13_discharged": 0, "bankruptcy_ch13_dismissed": 0,
            "foreclosure": 36, "short_sale": 36, "deed_in_lieu": 36},
    "va": {"bankruptcy_ch7": 24, "bankruptcy_ch13_discharged": 0, "bankruptcy_ch13_dismissed": 0,
           "foreclosure": 24, "short_sale": 24, "deed_in_lieu": 24},
}
# With documented extenuating circumstances the shorter period can apply (conventional).
WAITING_EXTENUATING = {"conventional": {"bankruptcy_ch7": 24, "bankruptcy_ch13_dismissed": 24,
                                        "foreclosure": 36, "short_sale": 24, "deed_in_lieu": 24}}
DEROG_KINDS = tuple(WAITING_MONTHS["conventional"])
STRONG_SCORE, STRONG_RESERVES = 720, D(6)
REVOLVING_BALANCE_PER_PAYMENT_DOLLAR = 50   # paying off $50 of a card balance removes about $1 a month
LARGE_DEPOSIT_SHARE = D("0.5")              # agency practice: deposits over half of monthly income need sourcing


def q2(x: Decimal) -> Decimal:
    return x.quantize(D("0.01"), rounding=ROUND_HALF_UP)


def cents(x: Decimal) -> int:
    return int(x.quantize(D(1), rounding=ROUND_HALF_UP))


def money(c: int | None) -> str:
    return "unknown" if c is None else f"${c / 100:,.2f}"


# -- income ----------------------------------------------------------------------------------------
@dataclass
class Income:
    monthly: int | None              # qualifying monthly income in cents, None when it cannot be worked out
    method: str
    detail: list[str] = field(default_factory=list)   # how it was worked out, in words
    issues: list[tuple[str, str]] = field(default_factory=list)   # (severity, message)


def _months_into_year(d: date) -> Decimal:
    start = date(d.year, 1, 1)
    days_in_year = (date(d.year + 1, 1, 1) - start).days
    return D((d - start).days + 1) * 12 / D(days_in_year)


def wage_income(pay_stubs: list[dict], w2s: list[dict]) -> Income:
    """Salaried or hourly: the lower of the year-to-date average and the two-year W-2 average, or the
    latest year alone when income fell. A falling trend is flagged for the underwriter."""
    inc = Income(None, "wage")
    ytd_monthly = None
    stubs = [s for s in pay_stubs if s.get("ytd_gross") is not None and s.get("pay_date")]
    if stubs:
        s = max(stubs, key=lambda s: s["pay_date"])
        when = date.fromisoformat(s["pay_date"])
        months = _months_into_year(when)
        if months < 1:
            inc.detail.append(f"The pay stub of {when} is too early in the year to average; W-2s are used")
        else:
            ytd_monthly = cents(D(int(s["ytd_gross"])) / months)
            inc.detail.append(f"Year to date {money(int(s['ytd_gross']))} over {q2(months)} months = "
                              f"{money(ytd_monthly)} a month (pay stub of {when})")
    else:
        inc.issues.append(("needs_info", "No confirmed pay stub with year-to-date earnings"))
    by_year: dict[int, int] = {}
    for w in w2s:
        if w.get("wages") is not None and w.get("tax_year"):
            by_year[int(w["tax_year"])] = by_year.get(int(w["tax_year"]), 0) + int(w["wages"])
    years = sorted(by_year, reverse=True)[:2]
    history = None
    if len(years) == 2:
        latest, prior = by_year[years[0]], by_year[years[1]]
        if latest < prior:
            drop = q2(D(prior - latest) * 100 / D(prior))
            history = cents(D(latest) / 12)
            inc.detail.append(f"W-2 income fell {drop}% from {years[1]} to {years[0]}; the {years[0]} figure "
                              f"alone is used: {money(history)} a month")
            inc.issues.append(("exception" if drop > 20 else "condition",
                               f"Wage income fell {drop}% from {years[1]} to {years[0]}; the lender will want "
                               "it explained and to see it has stabilised"))
        else:
            history = cents(D(latest + prior) / 24)
            inc.detail.append(f"W-2s {years[1]} and {years[0]} average {money(history)} a month")
    elif len(years) == 1:
        inc.issues.append(("needs_info", f"Only the {years[0]} W-2 is confirmed; two years are needed"))
    else:
        inc.issues.append(("needs_info", "No confirmed W-2"))
    known = [x for x in (ytd_monthly, history) if x is not None]
    if ytd_monthly is not None and history is not None:
        inc.monthly = min(known)
        inc.detail.append(f"The lower figure is used: {money(inc.monthly)} a month")
    return inc


def self_employed_income(tax_returns: list[dict], business_returns: list[dict], pnls: list[dict]) -> Income:
    """Two years of business net income averaged, or the latest year alone when it fell. A year-to-date
    P&L more than 20% below the latest year's pace replaces it and is flagged. No add-backs are taken
    (depreciation, depletion and the like): a full cash-flow analysis may support more."""
    inc = Income(None, "self_employed")
    by_year: dict[int, int] = {}
    for r in business_returns:
        if r.get("net_income") is not None and r.get("tax_year"):
            by_year[int(r["tax_year"])] = by_year.get(int(r["tax_year"]), 0) + int(r["net_income"])
    years = sorted(by_year, reverse=True)[:2]
    personal = {int(r["tax_year"]) for r in tax_returns if r.get("tax_year")}
    if len(years) < 2:
        inc.issues.append(("needs_info", "Two years of confirmed business tax returns are needed"
                           + (f"; only {years[0]} is confirmed" if years else "")))
        return inc
    missing = [y for y in years if y not in personal]
    if missing:
        inc.issues.append(("needs_info", f"The personal tax return for {', '.join(map(str, missing))} is not confirmed"))
    latest, prior = by_year[years[0]], by_year[years[1]]
    if latest <= 0:
        inc.monthly = 0
        inc.issues.append(("blocker", f"The business showed no profit in {years[0]}"))
        return inc
    if latest < prior:
        drop = q2(D(prior - latest) * 100 / D(prior))
        monthly = cents(D(latest) / 12)
        inc.detail.append(f"Business income fell {drop}% from {years[1]} to {years[0]}; {years[0]} alone is used: "
                          f"{money(monthly)} a month")
        inc.issues.append(("exception" if drop > 20 else "condition",
                           f"Business income fell {drop}% from {years[1]} to {years[0]}; explain the decline"))
    else:
        monthly = cents(D(latest + prior) / 24)
        inc.detail.append(f"Business income {years[1]} and {years[0]} averages {money(monthly)} a month")
    pnl = max((p for p in pnls if p.get("net_income") is not None and p.get("period_end")),
              key=lambda p: p["period_end"], default=None)
    if pnl is not None:
        end = date.fromisoformat(pnl["period_end"])
        months = _months_into_year(end)
        if months >= 1:
            pace = cents(D(int(pnl["net_income"])) / months)
            if pace < cents(D(latest) / 12 * D("0.8")):
                inc.issues.append(("exception", f"The year-to-date P&L runs at {money(pace)} a month, more than 20% "
                                   f"below {years[0]}; the lower figure is used until it is explained"))
                monthly = min(monthly, pace)
    else:
        inc.issues.append(("needs_info", "No confirmed year-to-date profit and loss"))
    inc.monthly = monthly
    inc.detail.append("No add-backs were taken; a full cash-flow analysis (Form 1084) may support more income")
    return inc


# -- payment ---------------------------------------------------------------------------------------
def monthly_pi(principal: int, rate_pct: Decimal, term_months: int) -> int:
    r = rate_pct / 100 / 12
    if r == 0:
        return cents(D(principal) / term_months)
    return cents(D(principal) * r / (1 - (1 + r) ** -term_months))


def fha_annual_mip_pct(base_loan: int, ltv: Decimal, term_months: int) -> Decimal:
    bands = FHA_MIP["long" if term_months > 180 else "short"]["large" if base_loan > FHA_MIP_LARGE_LOAN else "small"]
    for top, pct in bands:
        if ltv <= top:
            return pct
    return bands[-1][1]


def va_funding_fee_pct(*, purpose: str, down_pct: Decimal, subsequent_use: bool, irrrl: bool = False) -> Decimal:
    if irrrl:
        return VA_FUNDING_FEE_IRRRL
    use = "subsequent" if subsequent_use else "first"
    if purpose == "cash_out":
        return VA_FUNDING_FEE_CASH_OUT[use]
    for below, pct in VA_FUNDING_FEE[use]:
        if below is None or down_pct < below:
            return pct
    return VA_FUNDING_FEE[use][-1][1]


def va_residual_required(*, state: str | None, household: int | None, loan: int) -> tuple[int | None, str]:
    region = VA_REGION.get((state or "").upper())
    if region is None or not household:
        return None, "unknown region or household size"
    table = VA_RESIDUAL["80k_or_more" if loan >= 80_000_00 else "under_80k"]
    base = table[region][min(household, 5) - 1] + table["extra"] * max(0, household - 5)
    return base * 100, f"{region.title()}, household of {household}, loan {'$80,000 or more' if loan >= 80_000_00 else 'under $80,000'}"


def ratio(numer: int | None, denom: int | None) -> Decimal | None:
    if numer is None or not denom:
        return None
    return q2(D(numer) * 100 / D(denom))


def max_ltv(program: str, *, occupancy: str, units: int, purpose: str, score: int | None) -> Decimal | None:
    if program == "conventional":
        row = CONVENTIONAL["max_ltv"].get(occupancy, {}).get(units)
        if row is None:
            return None
        return D({"purchase": row[0], "refinance": row[1], "cash_out": row[2]}.get(purpose, row[0]))
    if program == "fha":
        if purpose == "cash_out":
            return FHA["cash_out_max_ltv"]
        if score is not None and score < FHA["full_ltv_score"]:
            return FHA["low_score_max_ltv"]
        return FHA["max_ltv"]
    if program == "va":
        return VA["cash_out_max_ltv"] if purpose == "cash_out" else VA["max_ltv"]
    return None


def months_between(start: date, end: date) -> int:
    return (end.year - start.year) * 12 + end.month - start.month - (1 if end.day < start.day else 0)


def waiting_period(program: str, kind: str, completed: date, today: date, extenuating: bool) -> tuple[int, int]:
    """(months elapsed, months required)."""
    need = WAITING_MONTHS[program][kind]
    if extenuating:
        need = WAITING_EXTENUATING.get(program, {}).get(kind, need)
    return months_between(completed, today), need


# -- find your yes ---------------------------------------------------------------------------------
def max_principal(payment: int, rate_pct: Decimal, term_months: int) -> int:
    """The largest loan a monthly principal-and-interest payment supports."""
    r = rate_pct / 100 / 12
    if r == 0:
        return payment * term_months
    return cents(D(payment) * (1 - (1 + r) ** -term_months) / r)


def dti_moves(*, income: int, housing: int, debts: int, limit: Decimal, rate_pct: Decimal | None,
              term_months: int, loan: int, non_pi: int) -> list[str]:
    """Specific changes that bring the back-end ratio within `limit`, cheapest first."""
    allowed = cents(D(income) * limit / 100)
    over = housing + debts - allowed
    if over <= 0:
        return []
    out = []
    if debts >= over:
        out.append(f"Lower monthly debt payments by {money(over)} (paying off a card balance of about "
                   f"{money(over * REVOLVING_BALANCE_PER_PAYMENT_DOLLAR)} typically does it, or pay off an "
                   "installment loan with that payment)")
    if rate_pct is not None:
        pi_room = allowed - debts - non_pi
        if pi_room > 0:
            fits = max_principal(pi_room, rate_pct, term_months)
            if fits < loan:
                out.append(f"Borrow {money(loan - fits)} less (a loan of {money(fits)} fits at {q2(rate_pct)}%)")
    need_income = cents(D(housing + debts) * 100 / limit)
    out.append(f"Document {money(need_income - income)} more monthly income (a co-borrower or income not yet counted)")
    return out
