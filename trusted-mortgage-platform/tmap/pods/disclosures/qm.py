"""Price tests for consumer loans secured by a dwelling: points and fees for a Qualified Mortgage, the general QM
price limit, the QM safe harbor, higher-priced mortgage loans (HPML) and high-cost mortgages (HOEPA).

Percentages fixed by the regulation are written here. Dollar amounts the CFPB adjusts every year are not: they
come from `thresholds`, which a person enters and verifies for the year against the published figure. A test
that needs a figure that is missing says so and blocks; it never guesses.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

D = Decimal
SOURCE = "12 CFR 1026.32, 1026.35 and 1026.43"
# Yearly dollar figures, by key; each must be entered and verified for the year of consummation.
THRESHOLD_KEYS = {
    "pf_tier_a_min": "QM points and fees: smallest loan held to 3%",
    "pf_tier_b_fee": "QM points and fees: dollar limit for the second tier",
    "pf_tier_b_min": "QM points and fees: smallest loan in the second tier",
    "pf_tier_c_min": "QM points and fees: smallest loan held to 5%",
    "pf_tier_d_fee": "QM points and fees: dollar limit for the fourth tier",
    "pf_tier_d_min": "QM points and fees: smallest loan in the fourth tier",
    "qm_spread_first_a_min": "General QM price limit: smallest first lien held to 2.25 points over APOR",
    "qm_spread_first_b_min": "General QM price limit: smallest first lien held to 3.5 points over APOR",
    "qm_spread_sub_min": "General QM price limit: smallest subordinate lien held to 3.5 points over APOR",
    "hoepa_pf_min": "High-cost points and fees: smallest loan held to 5%",
    "hoepa_pf_fee": "High-cost points and fees: dollar limit for smaller loans",
    "conforming_limit": "Freddie Mac one-unit loan limit (HPML jumbo test)",
}
HPML_FIRST, HPML_JUMBO, HPML_SUB = D("1.5"), D("2.5"), D("3.5")
SAFE_HARBOR_FIRST, SAFE_HARBOR_SUB = D("1.5"), D("3.5")
HOEPA_FIRST, HOEPA_SUB = D("6.5"), D("8.5")
QM_SPREADS = (D("2.25"), D("3.5"), D("6.5"))
# Fees paid to unaffiliated third parties for these services are not points and fees (1026.32(b)(1)(iii)).
EXCLUDED_KINDS = ("title_insurance", "title_exam", "appraisal", "survey", "credit_report", "flood_cert",
                  "pest_inspection", "recording", "transfer_tax", "escrow_deposit", "prepaid_interest",
                  "homeowners_insurance", "property_tax")


@dataclass
class Finding:
    level: str      # block | require | info
    text: str


@dataclass
class PriceTest:
    apr: D | None
    apor: D | None
    spread: D | None
    points_and_fees_cents: int
    total_loan_amount_cents: int
    pf_limit_cents: int | None
    hpml: bool | None
    high_cost: bool | None
    qm: bool | None
    safe_harbor: bool | None
    findings: list[Finding] = field(default_factory=list)

    @property
    def blocks(self) -> list[str]:
        return [f.text for f in self.findings if f.level == "block"]


def counted_fees(fees: list[dict], undiscounted_rate: D | None, apor: D | None) -> tuple[int, list[str]]:
    """Points and fees from the fee list. Bona fide discount points are left out where the rate before the
    discount is close enough to APOR: up to two points within 1 point of APOR, one point within 2."""
    total, names, discount = 0, [], 0
    for f in fees:
        if not f.get("borrower_paid", True):
            continue
        kind = f.get("tx_kind")
        if kind in EXCLUDED_KINDS and not f.get("affiliate"):
            continue
        if kind == "discount_points" and f.get("bona_fide"):
            discount += f["amount_cents"]
            continue
        total += f["amount_cents"]
        names.append(f["name"])
    return total, names + (["discount points"] if discount else []), discount


def pf_limit(total_loan: int, t: dict[str, int]) -> int:
    if total_loan >= t["pf_tier_a_min"]:
        return total_loan * 3 // 100
    if total_loan >= t["pf_tier_b_min"]:
        return t["pf_tier_b_fee"]
    if total_loan >= t["pf_tier_c_min"]:
        return total_loan * 5 // 100
    if total_loan >= t["pf_tier_d_min"]:
        return t["pf_tier_d_fee"]
    return total_loan * 8 // 100


def qm_spread_limit(amount: int, first_lien: bool, t: dict[str, int]) -> D:
    if first_lien:
        if amount >= t["qm_spread_first_a_min"]:
            return QM_SPREADS[0]
        return QM_SPREADS[1] if amount >= t["qm_spread_first_b_min"] else QM_SPREADS[2]
    return QM_SPREADS[1] if amount >= t["qm_spread_sub_min"] else QM_SPREADS[2]


def run(*, amount_cents: int, apr: D | None, apor: D | None, first_lien: bool, fees: list[dict],
        thresholds: dict[str, int], originator_comp_cents: int = 0, undiscounted_rate: D | None = None,
        financed_cents: int = 0, interest_only: bool = False, negative_amortization: bool = False,
        balloon: bool = False, term_months: int | None = None, qm_only: bool = True) -> PriceTest:
    out: list[Finding] = []
    missing = [k for k in THRESHOLD_KEYS if k not in thresholds]
    total_loan = amount_cents - financed_cents
    fees_cents, _, discount = counted_fees(fees, undiscounted_rate, apor)
    excluded_discount = 0
    if discount and undiscounted_rate is not None and apor is not None:
        if undiscounted_rate - apor <= 1:
            excluded_discount = min(discount, amount_cents * 2 // 100)
        elif undiscounted_rate - apor <= 2:
            excluded_discount = min(discount, amount_cents // 100)
    pf = fees_cents + (discount - excluded_discount) + originator_comp_cents
    spread = (apr - apor) if apr is not None and apor is not None else None
    if apr is None:
        out.append(Finding("block", "No APR on the latest disclosure: the price tests cannot run"))
    if apor is None:
        out.append(Finding("block", "No verified average prime offer rate for the week the rate was set: enter it"))
    if missing:
        out.append(Finding("block", "Yearly thresholds not verified: " + ", ".join(THRESHOLD_KEYS[k] for k in missing)))
    limit = pf_limit(total_loan, thresholds) if not missing else None
    hpml = high = qm = harbor = None
    if spread is not None and not missing:
        jumbo = first_lien and amount_cents > thresholds["conforming_limit"]
        hpml_line = (HPML_JUMBO if jumbo else HPML_FIRST) if first_lien else HPML_SUB
        hpml = spread >= hpml_line
        hoepa_pf = (total_loan * 5 // 100 if total_loan >= thresholds["hoepa_pf_min"]
                    else min(total_loan * 8 // 100, thresholds["hoepa_pf_fee"]))
        high = spread > (HOEPA_FIRST if first_lien else HOEPA_SUB) or pf > hoepa_pf
        features_ok = not (interest_only or negative_amortization or balloon) and (term_months or 0) <= 360
        within_price = spread < qm_spread_limit(amount_cents, first_lien, thresholds)
        qm = features_ok and pf <= limit and within_price
        harbor = qm and spread < (SAFE_HARBOR_FIRST if first_lien else SAFE_HARBOR_SUB)
        if high:
            out.append(Finding("block", "High-cost mortgage (HOEPA): the company does not make these loans"))
        if pf > limit:
            out.append(Finding("block" if qm_only else "require",
                               f"Points and fees ${pf / 100:,.2f} are over the QM limit ${limit / 100:,.2f}"))
        if not features_ok:
            out.append(Finding("block" if qm_only else "require",
                               "Interest-only, negative amortization, a balloon or a term over 30 years is not a QM"))
        if not within_price:
            out.append(Finding("block" if qm_only else "require",
                               f"APR is {spread} points over APOR, above the general QM limit"))
        if hpml:
            out.append(Finding("require", "Higher-priced mortgage loan: escrow for taxes and insurance on a first "
                                          "lien, and an interior appraisal by a certified or licensed appraiser"))
        if qm and not harbor:
            out.append(Finding("info", "QM with a rebuttable presumption, not the safe harbor"))
    return PriceTest(apr=apr, apor=apor, spread=spread, points_and_fees_cents=pf, total_loan_amount_cents=total_loan,
                     pf_limit_cents=limit, hpml=hpml, high_cost=high, qm=qm, safe_harbor=harbor, findings=out)
