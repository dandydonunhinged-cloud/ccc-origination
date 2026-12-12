"""TRID timing and tolerance rules (12 CFR 1026.19(e) and (f)), and the Texas home equity rules
(Tex. Const. art. XVI, sec. 50(a)(6)). Pure functions: no database.

These are starting values for attorney review, not legal advice. Each figure names its source; the weekly
review asks until a review is recorded.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from tmap.pods.disclosures.calendar import add_general, add_specific

D = Decimal
SOURCE = "12 CFR 1026.19(e)-(f) and Official Interpretations"
LE_DELIVERY_DAYS = 3            # general business days after application
MAILBOX_DAYS = 3                # specific business days: received when mailed or sent electronically
LE_WAIT_DAYS = 7                # specific business days from LE delivery to consummation
REVISED_LE_LEAD_DAYS = 4        # a revised LE must be received this many specific days before consummation
CD_WAIT_DAYS = 3                # the CD must be received this many specific days before consummation
REDISCLOSE_DAYS = 3             # general business days to re-disclose after a changed circumstance
CURE_DAYS = 60                  # calendar days after consummation to refund a tolerance excess
APR_TOLERANCE = {"regular": D("0.125"), "irregular": D("0.25")}
TEN_PERCENT = D("1.10")
BUCKETS = ("zero", "ten_percent", "none")
METHODS = ("in_person", "email", "mail", "portal")
CHANGED_CIRCUMSTANCES = {
    "rate_lock": "Interest rate locked (re-disclose within 3 business days of the lock)",
    "borrower_request": "Borrower asked for a change (loan amount, product, closing date)",
    "new_information": "New information about the borrower or property that changes eligibility or fees",
    "extraordinary_event": "An extraordinary event beyond anyone's control",
    "appraisal": "Appraisal came in different from the estimate",
    "expired_estimate": "The Loan Estimate expired (borrower did not proceed within 10 business days)",
    "construction_delay": "New construction: settlement is more than 60 days after the Loan Estimate",
}
TX_SOURCE = "Tex. Const. art. XVI, sec. 50(a)(6) and 50(f-2); 7 TAC ch. 153"
TX_NOTICE_DAYS = 12             # calendar days from the notice to closing
TX_MAX_CLTV = D(80)
TX_FEE_CAP_PCT = D(2)
TX_FEE_CAP_EXCLUDED = ("appraisal", "survey", "title_insurance", "title_exam")


def received_on(sent: date, method: str, evidence_date: date | None = None) -> date:
    """In person: the day given. Otherwise the third specific business day after sending (the mailbox
    rule), unless a recorded acknowledgment shows earlier receipt."""
    if method == "in_person":
        return sent
    presumed = add_specific(sent, MAILBOX_DAYS)
    if evidence_date is not None and sent <= evidence_date < presumed:
        return evidence_date
    return presumed


def le_deadline(application: date, open_days=None) -> date:
    """The last day the Loan Estimate may be delivered or placed in the mail."""
    return add_general(application, LE_DELIVERY_DAYS, *(open_days,) if open_days else ())


def redisclose_deadline(learned: date, open_days=None) -> date:
    return add_general(learned, REDISCLOSE_DAYS, *(open_days,) if open_days else ())


@dataclass
class Clock:
    earliest: date | None
    reasons: list[str] = field(default_factory=list)     # why the earliest date is what it is
    blockers: list[str] = field(default_factory=list)    # why no date can be given yet


def earliest_consummation(*, first_le_sent: date | None, last_revised_le_received: date | None,
                          cd_received: date | None, cd_waits_again: bool, tx_notice: date | None,
                          tx_applies: bool) -> Clock:
    c = Clock(None)
    if first_le_sent is None:
        c.blockers.append("No Loan Estimate has been delivered")
    if cd_received is None:
        c.blockers.append("No Closing Disclosure has been received")
    if tx_applies and tx_notice is None:
        c.blockers.append("The Texas home equity 12-day notice has not been given")
    if c.blockers:
        return c
    dates = []
    d = add_specific(first_le_sent, LE_WAIT_DAYS)
    dates.append(d)
    c.reasons.append(f"Seven business days after the Loan Estimate of {first_le_sent}: {d}")
    if last_revised_le_received is not None:
        d = add_specific(last_revised_le_received, REVISED_LE_LEAD_DAYS)
        dates.append(d)
        c.reasons.append(f"Four business days after the revised Loan Estimate was received on "
                         f"{last_revised_le_received}: {d}")
    d = add_specific(cd_received, CD_WAIT_DAYS)
    dates.append(d)
    c.reasons.append(f"Three business days after the Closing Disclosure was received on {cd_received}: {d}"
                     + (" (a new waiting period after a change that requires it)" if cd_waits_again else ""))
    if tx_applies:
        d = tx_notice + timedelta(days=TX_NOTICE_DAYS)
        dates.append(d)
        c.reasons.append(f"Twelve days after the Texas home equity notice of {tx_notice}: {d}")
    c.earliest = max(dates)
    return c


def cd_needs_new_wait(before: dict, after: dict) -> list[str]:
    """Changes to a Closing Disclosure that start a new three-day wait (1026.19(f)(2)(ii))."""
    out = []
    kind = "irregular" if after.get("apr_irregular") else "regular"
    if before.get("apr") is not None and after.get("apr") is not None:
        rise = D(str(after["apr"])) - D(str(before["apr"]))
        if rise > APR_TOLERANCE[kind]:
            out.append(f"The APR rose {rise} points, beyond the {APR_TOLERANCE[kind]} tolerance")
    if before.get("product") and after.get("product") and before["product"] != after["product"]:
        out.append(f"The loan product changed from {before['product']} to {after['product']}")
    if after.get("prepayment_penalty") and not before.get("prepayment_penalty"):
        out.append("A prepayment penalty was added")
    return out


@dataclass
class Tolerance:
    zero_excess: int = 0
    ten_baseline: int = 0
    ten_final: int = 0
    ten_excess: int = 0
    lines: list[str] = field(default_factory=list)

    @property
    def cure(self) -> int:
        return self.zero_excess + self.ten_excess


def tolerance(baseline: list[dict], final: list[dict]) -> Tolerance:
    """Compare the fees on the baseline Loan Estimate with the Closing Disclosure.

    Fee: {"name", "amount_cents", "bucket": zero|ten_percent|none}. Zero-tolerance fees may not rise at all;
    ten-percent fees together may not rise more than 10%. A fee missing from the estimate counts from zero
    in its bucket (it should have been disclosed)."""
    t = Tolerance()
    base = {f["name"]: f for f in baseline}
    for f in final:
        b = base.get(f["name"])
        before = b["amount_cents"] if b else 0
        bucket = b["bucket"] if b else f["bucket"]
        if bucket == "zero" and f["amount_cents"] > before:
            t.zero_excess += f["amount_cents"] - before
            t.lines.append(f"{f['name']}: ${before / 100:,.2f} on the estimate, ${f['amount_cents'] / 100:,.2f} at "
                           "closing (zero tolerance)")
        elif bucket == "ten_percent":
            t.ten_final += f["amount_cents"]
    t.ten_baseline = sum(f["amount_cents"] for f in baseline if f["bucket"] == "ten_percent")
    allowed = int((D(t.ten_baseline) * TEN_PERCENT).to_integral_value())
    if t.ten_final > allowed:
        t.ten_excess = t.ten_final - allowed
        t.lines.append(f"Ten-percent fees total ${t.ten_final / 100:,.2f} against ${t.ten_baseline / 100:,.2f} "
                       f"estimated; ${t.ten_excess / 100:,.2f} over the 10% allowance")
    return t


def texas_home_equity_applies(*, state: str | None, occupancy: str | None, purpose: str | None,
                              cash_out_cents: int | None) -> bool:
    """A Texas homestead loan that takes equity out is a 50(a)(6) loan."""
    return (state or "").upper() == "TX" and occupancy == "primary" and (
        purpose == "cash_out" or bool(cash_out_cents))


def texas_fee_cap(principal: int, fees: list[dict]) -> tuple[int, int, list[str]]:
    """(fees counted, cap) for the 2% limit. Fees marked with an excluded kind do not count."""
    counted = [f for f in fees if f.get("tx_kind") not in TX_FEE_CAP_EXCLUDED and f.get("borrower_paid", True)]
    total = sum(f["amount_cents"] for f in counted)
    cap = int((D(principal) * TX_FEE_CAP_PCT / 100).to_integral_value())
    return total, cap, [f["name"] for f in counted]
