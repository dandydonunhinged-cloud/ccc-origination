"""Conditions a lender usually sets on a consumer (residential) file, when each is expected, and what
satisfies it. Shared conditions (appraisal, title, flood, insurance, bank statements, purchase contract)
reuse the investor wording; the rest is consumer wording written here in the same shape.
"""
from __future__ import annotations

from dataclasses import dataclass

from tmap.pods.underwriting.playbook_text import TEXT as INVESTOR_TEXT
from tmap.pods.underwriting.playbooks import PLAYBOOKS as INVESTOR, Ctx, Playbook

SELF_EMPLOYED = ("self_employed", "self-employed", "1099", "business_owner")


@dataclass
class ConsumerCtx(Ctx):
    profile: object = None
    ltv: object = None   # Decimal or None


def _people(c: Ctx):
    return [p for p in c.parties if p.role in ("borrower", "co_borrower")]


def _self_employed(c: Ctx) -> bool:
    return any(((p.employment or {}).get("type") or "").lower() in SELF_EMPLOYED for p in _people(c))


def _wage(c: Ctx) -> bool:
    return any(((p.employment or {}).get("type") or "").lower() not in SELF_EMPLOYED for p in _people(c))


def _profile(c: Ctx, name: str, default=None):
    return getattr(c.profile, name, default) if getattr(c, "profile", None) is not None else default


CONSUMER_TEXT: dict[str, dict] = {
    "wage_income_docs": {
        "title": "Pay stubs and W-2s",
        "what_they_want": "Pay stubs covering the most recent 30 days and W-2s for the last two years.",
        "borrower_failure_modes": ["Sends one pay stub instead of 30 days", "Pay stub has no year-to-date figures",
                                   "Sends a W-2 for one year only"],
        "response_template": "Ask for the two most recent pay stubs with year-to-date totals and both W-2s. "
                             "If the employer changed, ask for the W-2 from each employer.",
        "cleared_when": "The income on the stubs and W-2s supports the income used.", "sla_hours": 24},
    "self_employed_income_docs": {
        "title": "Tax returns and year-to-date profit and loss",
        "what_they_want": "Two years of personal and business tax returns with all schedules, and a year-to-date P&L.",
        "borrower_failure_modes": ["Returns missing schedules or K-1s", "Unsigned P&L", "Prior-year return not yet filed"],
        "response_template": "Ask for complete signed returns, every schedule and K-1, and a P&L through the most "
                             "recent month. If the latest return is on extension, ask for the extension and the "
                             "P&L for that full year.",
        "cleared_when": "Two years of income are documented and the current year is not falling.", "sla_hours": 48},
    "credit_report": {
        "title": "Tri-merge credit report",
        "what_they_want": "A current credit report with scores from all three bureaus for every borrower.",
        "borrower_failure_modes": ["A credit freeze blocks the pull", "The report is older than 120 days at closing"],
        "response_template": "Pull a tri-merge report. If a bureau is frozen, ask the borrower to lift the freeze "
                             "for a day and pull again.",
        "cleared_when": "A report under 120 days old is in the file for each borrower.", "sla_hours": 4},
    "voe": {
        "title": "Verbal verification of employment",
        "what_they_want": "A call to the employer within 10 business days of closing confirming the borrower still works there.",
        "borrower_failure_modes": ["Employer HR uses a verification service that needs a fee",
                                   "Borrower changed jobs during the loan"],
        "response_template": "Call the employer's listed number (not the number the borrower gives) or order "
                             "through The Work Number. Record who confirmed, their title and the date.",
        "cleared_when": "The verification is dated within 10 business days of the note date.", "sla_hours": 24},
    "gift_letter": {
        "title": "Gift letter and transfer of gift funds",
        "what_they_want": "A signed gift letter stating no repayment is expected, and proof the money moved.",
        "borrower_failure_modes": ["The donor is not an allowed relative", "No proof of the transfer",
                                   "The gift is deposited without a paper trail"],
        "response_template": "Ask for the signed gift letter (donor, relationship, amount, no repayment) and the "
                             "donor's withdrawal plus the borrower's deposit, or the wire to the title company.",
        "loe_template": '"I, [DONOR], [RELATIONSHIP] of [BORROWER], am giving $[AMOUNT] toward the purchase of '
                        '[ADDRESS]. No repayment is expected or implied."',
        "cleared_when": "The letter is signed and the funds are traced into the borrower's account or to closing.",
        "sla_hours": 24},
    "credit_explanation": {
        "title": "Letter of explanation for credit events",
        "what_they_want": "The borrower's explanation of a bankruptcy, foreclosure, short sale or late payments, "
                          "with dates and the papers that show it is resolved.",
        "borrower_failure_modes": ["No discharge papers", "Explanation does not give dates"],
        "response_template": "Ask for a signed letter giving what happened, when it ended and why it will not "
                             "happen again, plus the discharge order, deed or settlement statement.",
        "cleared_when": "The waiting period is met from the dated papers.", "sla_hours": 48},
    "mortgage_insurance": {
        "title": "Mortgage insurance certificate",
        "what_they_want": "Private mortgage insurance approval for the loan amount and coverage the program requires.",
        "borrower_failure_modes": [],
        "response_template": "Order the MI from the lender's approved insurer once the loan is approved.",
        "cleared_when": "The MI certificate is in the file before closing.", "sla_hours": 24},
    "va_coe": {
        "title": "VA certificate of eligibility",
        "what_they_want": "The certificate showing the veteran's entitlement and whether the funding fee is exempt.",
        "borrower_failure_modes": ["Discharge papers (DD-214) not at hand"],
        "response_template": "Order the certificate through the VA portal; ask for the DD-214 if it does not come back.",
        "cleared_when": "The certificate shows enough entitlement for the loan.", "sla_hours": 24},
    "fha_case_number": {
        "title": "FHA case number",
        "what_they_want": "The case number assigned when the lender orders it in FHA Connection.",
        "borrower_failure_modes": [],
        "response_template": "The lender assigns it; ask for it so the appraisal can be ordered under the case.",
        "cleared_when": "The case number is on the file.", "sla_hours": 24},
}

PLAYBOOKS: dict[str, Playbook] = {p.code: p for p in [
    INVESTOR["bank_statements"],
    INVESTOR["purchase_contract"],
    Playbook("wage_income_docs", "submission", satisfied_by=("pay_stub", "w2"), all_of=True,
             applies=lambda c: "a borrower is paid wages" if _wage(c) else None),
    Playbook("self_employed_income_docs", "submission", satisfied_by=("tax_return", "business_tax_return", "ytd_pnl"),
             all_of=True, applies=lambda c: "a borrower is self-employed" if _self_employed(c) else None),
    Playbook("credit_report", "submission", satisfied_by=("credit_report",),
             applies=lambda c: "credit and debts are verified from a tri-merge report"),
    Playbook("gift_letter", "submission", satisfied_by=("gift_letter",),
             applies=lambda c: "gift funds are part of the money to close" if _profile(c, "gift_funds_cents") else None),
    Playbook("credit_explanation", "submission", satisfied_by=("letter_of_explanation",),
             applies=lambda c: "there is a past credit event" if _profile(c, "derogatory_events") else None),
    Playbook("va_coe", "submission", satisfied_by=("va_coe",),
             applies=lambda c: "the loan is VA" if c.loan.loan_type == "va" else None),
    Playbook("fha_case_number", "submission", third_party=True,
             applies=lambda c: "the loan is FHA" if c.loan.loan_type == "fha" else None),
    Playbook("mortgage_insurance", "closing", third_party=True,
             applies=lambda c: f"conventional loan at {c.ltv}% of value"
             if c.loan.loan_type == "conventional" and getattr(c, "ltv", None) is not None and c.ltv > 80 else None),
    Playbook("voe", "closing", third_party=True,
             applies=lambda c: "employment is confirmed again just before closing" if _wage(c) else None),
    INVESTOR["appraisal"],
    INVESTOR["title_commitment"],
    INVESTOR["flood_cert"],
    INVESTOR["insurance"],
]}

TEXT: dict[str, dict] = {**{k: INVESTOR_TEXT[k] for k in PLAYBOOKS if k in INVESTOR_TEXT},
                         **CONSUMER_TEXT, "other": INVESTOR_TEXT["other"]}

assert set(PLAYBOOKS) | {"other"} == set(TEXT), "every consumer playbook has wording, and the reverse"


def text_for(code: str) -> dict:
    """Wording for any condition code, investor or consumer."""
    return TEXT.get(code) or INVESTOR_TEXT.get(code) or INVESTOR_TEXT["other"]


def playbook_for(code: str) -> Playbook | None:
    return PLAYBOOKS.get(code) or INVESTOR.get(code)
