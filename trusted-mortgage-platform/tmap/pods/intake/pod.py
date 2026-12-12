"""Intake pod: turns a lead that reaches the application stage into a loan file.

A loan file holds the parties (borrowers, guarantors, entities), one or more properties,
and the loan request. One file may carry several properties: a blanket or cross-collateral
loan is one file, not several.

Sensitive identifiers (SSN, EIN, date of birth) are stored encrypted with the kernel key;
only the last four digits of an SSN or EIN are kept in clear, for display and matching.
Money is whole cents. Percentages are not stored: other pods compute them from these facts.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import JSON, ForeignKey, Integer, String, UniqueConstraint, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel import crypto
from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Task, audit
from tmap.kernel.pod import Check, CheckResult, Pod

FOLLOW_UP_AFTER = timedelta(days=2)
MAX_CENTS = 100_000_000_000_00  # $100 billion: far above any real loan, well inside a 64-bit column
SECTIONS = ("investor", "commercial", "consumer")
# How a file that did not fund ends. Each maps to the HMDA action it implies.
OUTCOMES = {"withdrawn": "The borrower withdrew", "denied": "The credit was denied",
            "incomplete": "Closed because the file was incomplete"}
FINISHED = ("funded", *OUTCOMES)
BP_METHODS = {"signed_form": "Signed paper or PDF form", "e_sign": "Electronic signature",
              "portal": "Confirmed in the borrower portal"}
# Shown to the borrower when no approved wording has been published under Compliance.
BP_DRAFT_WORDING = ("I certify that this loan is for business or investment purposes and not for personal, family "
                    "or household use; that neither I nor any member of my family lives or will live in the "
                    "property; and that I understand the lender relies on this statement.")


def _street(text) -> str:
    """'123 Main St., Apt 4, Dallas' and '123 main st' compare equal: first line, letters and digits only."""
    if isinstance(text, dict):
        text = text.get("line1") or text.get("street") or text.get("address") or ""
    return re.sub(r"[^a-z0-9]", "", str(text or "").split(",")[0].lower())
PURPOSES = ("purchase", "refinance", "cash_out", "construction")
LOAN_TYPES = {  # loan type -> section
    "dscr": "investor", "fix_flip": "investor", "bridge": "investor", "blanket": "investor",
    "foreign_national": "investor", "multifamily": "commercial", "mixed_use": "commercial",
    "small_balance_commercial": "commercial", "conventional": "consumer", "fha": "consumer", "va": "consumer",
    "jumbo": "consumer", "non_qm": "consumer",
}
PARTY_ROLES = ("borrower", "co_borrower", "guarantor", "entity")
OCCUPANCY = ("investment", "primary", "second_home")
STEPS = ("parties", "properties", "loan", "review")

# What must be known before an application counts as complete, by loan type.
# Each entry names a fact; `missing_facts` explains in words what is absent.
_INVESTOR_PROPERTY = ("address", "state", "property_type", "occupancy", "as_is_value")
REQUIRED: dict[str, dict[str, tuple[str, ...]]] = {
    "dscr": {"property": _INVESTOR_PROPERTY + ("monthly_rent", "annual_taxes", "annual_insurance")},
    "fix_flip": {"property": _INVESTOR_PROPERTY + ("rehab_budget", "after_repair_value")},
    "bridge": {"property": _INVESTOR_PROPERTY},
    "blanket": {"property": _INVESTOR_PROPERTY},
    "foreign_national": {"property": _INVESTOR_PROPERTY + ("monthly_rent",)},
    "multifamily": {"property": _INVESTOR_PROPERTY + ("units", "monthly_rent", "annual_taxes", "annual_insurance")},
    "mixed_use": {"property": _INVESTOR_PROPERTY + ("units", "monthly_rent")},
    "small_balance_commercial": {"property": _INVESTOR_PROPERTY + ("monthly_rent",)},
    "conventional": {"property": ("address", "state", "property_type", "occupancy", "as_is_value")},
    "fha": {"property": ("address", "state", "property_type", "occupancy", "as_is_value")},
    "va": {"property": ("address", "state", "property_type", "occupancy", "as_is_value")},
    "jumbo": {"property": ("address", "state", "property_type", "occupancy", "as_is_value")},
    "non_qm": {"property": ("address", "state", "property_type", "occupancy", "as_is_value")},
}
# Facts every file needs, whatever the type.
BORROWER_FACTS = ("full_name", "email", "phone", "credit_score_estimate")
CONSUMER_BORROWER_FACTS = ("date_of_birth", "ssn", "monthly_income", "employment")
LOAN_FACTS = ("purpose", "loan_type", "requested_amount")


class LoanFile(Base):
    __tablename__ = "intake_loan_files"
    __table_args__ = (UniqueConstraint("company_id", "lead_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    lead_id: Mapped[int | None] = mapped_column(Integer)
    section: Mapped[str] = mapped_column(String(12))
    purpose: Mapped[str | None] = mapped_column(String(14))
    loan_type: Mapped[str | None] = mapped_column(String(30))
    requested_amount_cents: Mapped[int | None] = mapped_column(Integer)
    cash_out_cents: Mapped[int | None] = mapped_column(Integer)
    term_months: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(12), default="started", index=True)  # started|completed|funded|<OUTCOMES>
    step: Mapped[str] = mapped_column(String(12), default="parties")
    notes: Mapped[str | None] = mapped_column(String(4000))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    last_activity_at: Mapped[datetime] = mapped_column(UTCDateTime)
    follow_up_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    end_reason: Mapped[str | None] = mapped_column(String(500))
    # Business-purpose certification: what keeps an investor or commercial loan outside consumer lending rules.
    bp_certified_by: Mapped[str | None] = mapped_column(String(200))
    bp_method: Mapped[str | None] = mapped_column(String(20))
    bp_signed_on: Mapped[date | None] = mapped_column()
    bp_wording_version: Mapped[int | None] = mapped_column(Integer)
    bp_recorded_by: Mapped[str | None] = mapped_column(String(320))
    # Consumer files: when the six facts that make an application under 12 CFR 1026.2(a)(3)(ii) were first
    # all on file. The Loan Estimate clock starts here, whether or not the file is complete.
    trid_application_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Party(Base):
    __tablename__ = "intake_parties"
    id: Mapped[int] = mapped_column(primary_key=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    role: Mapped[str] = mapped_column(String(12))
    full_name: Mapped[str] = mapped_column(String(200))  # a person's name, or an entity's legal name
    email: Mapped[str | None] = mapped_column(String(320))
    phone: Mapped[str | None] = mapped_column(String(20))
    contact_id: Mapped[int | None] = mapped_column(Integer)
    entity_type: Mapped[str | None] = mapped_column(String(20))  # llc, corporation, trust, partnership
    entity_state: Mapped[str | None] = mapped_column(String(2))
    ownership_pct: Mapped[int | None] = mapped_column(Integer)  # guarantor's share of the entity, 0-100
    tax_id_enc: Mapped[str | None] = mapped_column(String(300))  # SSN for a person, EIN for an entity
    tax_id_last4: Mapped[str | None] = mapped_column(String(4))
    date_of_birth_enc: Mapped[str | None] = mapped_column(String(300))
    credit_score_estimate: Mapped[int | None] = mapped_column(Integer)
    citizenship: Mapped[str | None] = mapped_column(String(20))  # us_citizen, permanent_resident, foreign_national
    experience: Mapped[Any] = mapped_column(JSON, default=dict)  # e.g. {"flips_36mo": 3, "rentals_owned": 5}
    monthly_income_cents: Mapped[int | None] = mapped_column(Integer)
    employment: Mapped[Any] = mapped_column(JSON, default=dict)  # consumer files: employer, years, type
    address: Mapped[Any] = mapped_column(JSON, default=dict)


class Property(Base):
    __tablename__ = "intake_properties"
    id: Mapped[int] = mapped_column(primary_key=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    address: Mapped[str | None] = mapped_column(String(300))
    city: Mapped[str | None] = mapped_column(String(100))
    state: Mapped[str | None] = mapped_column(String(2))
    zip: Mapped[str | None] = mapped_column(String(10))
    property_type: Mapped[str | None] = mapped_column(String(40))
    units: Mapped[int | None] = mapped_column(Integer)
    occupancy: Mapped[str | None] = mapped_column(String(12))
    owned: Mapped[bool] = mapped_column(default=False)  # already owned (pledged or refinanced) vs being bought
    purchase_price_cents: Mapped[int | None] = mapped_column(Integer)
    as_is_value_cents: Mapped[int | None] = mapped_column(Integer)
    rehab_budget_cents: Mapped[int | None] = mapped_column(Integer)
    after_repair_value_cents: Mapped[int | None] = mapped_column(Integer)
    existing_liens_cents: Mapped[int | None] = mapped_column(Integer)
    monthly_rent_cents: Mapped[int | None] = mapped_column(Integer)
    annual_taxes_cents: Mapped[int | None] = mapped_column(Integer)
    annual_insurance_cents: Mapped[int | None] = mapped_column(Integer)
    monthly_hoa_cents: Mapped[int | None] = mapped_column(Integer)


# -- helpers -------------------------------------------------------------------
PARTY_FIELDS = {"email", "phone", "contact_id", "entity_type", "entity_state", "ownership_pct",
                "credit_score_estimate", "citizenship", "experience", "monthly_income", "employment", "address"}
PROPERTY_FIELDS = {"address", "city", "state", "zip", "property_type", "units", "occupancy", "owned"}
_MONEY_FIELDS = {"purchase_price", "as_is_value", "rehab_budget", "after_repair_value", "existing_liens",
                 "monthly_rent", "annual_taxes", "annual_insurance", "monthly_hoa"}


def cents(value) -> int | None:
    """Whole dollars or a '$1,250.50' string -> cents. None stays None. Negative amounts are refused."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("not an amount")
    if isinstance(value, int):
        out = value * 100
    else:
        text = str(value).replace(",", "").replace("$", "").strip()
        if not re.fullmatch(r"\d+(\.\d{1,2})?", text):
            raise ValueError("not an amount")
        whole, _, frac = text.partition(".")
        out = int(whole) * 100 + int((frac + "00")[:2])
    if out < 0:
        raise ValueError("amounts cannot be negative")
    if out > MAX_CENTS:
        raise ValueError("amount is too large")
    return out


def _digits(value: str, n: int, label: str) -> str:
    d = re.sub(r"\D", "", value or "")
    if len(d) != n:
        raise ValueError(f"{label} must have {n} digits")
    return d


def set_tax_id(party: Party, value: str | None) -> None:
    """SSN (person) or EIN (entity): nine digits, stored encrypted; last four kept for display."""
    if not value:
        party.tax_id_enc = party.tax_id_last4 = None
        return
    d = _digits(value, 9, "Tax ID")
    party.tax_id_enc, party.tax_id_last4 = crypto.encrypt(d), d[-4:]


def tax_id(party: Party) -> str | None:
    return crypto.decrypt(party.tax_id_enc) if party.tax_id_enc else None


def set_date_of_birth(party: Party, value: date | str | None) -> None:
    if not value:
        party.date_of_birth_enc = None
        return
    try:
        d = value if isinstance(value, date) else date.fromisoformat(str(value))
    except ValueError:
        raise ValueError("date of birth must be YYYY-MM-DD") from None
    if not date(1900, 1, 1) <= d <= utcnow().date() - timedelta(days=18 * 365):
        raise ValueError("date of birth is out of range")
    party.date_of_birth_enc = crypto.encrypt(d.isoformat())


def date_of_birth(party: Party) -> date | None:
    return date.fromisoformat(crypto.decrypt(party.date_of_birth_enc)) if party.date_of_birth_enc else None


def _state(value) -> str:
    s = str(value).strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", s):
        raise ValueError("state must be a two-letter code")
    return s


def deal_totals(properties: list[Property]) -> dict[str, int]:
    """Sums across every property on the file, in cents. Missing figures count as 0 and are listed."""
    out: dict[str, Any] = {}
    for field in ("purchase_price", "as_is_value", "rehab_budget", "after_repair_value", "existing_liens",
                  "monthly_rent"):
        values = [getattr(p, f"{field}_cents") for p in properties]
        out[field] = sum(v or 0 for v in values)
    # Equity already held in owned properties: what could be pledged toward the deal.
    out["owned_equity"] = sum(max(0, (p.as_is_value_cents or 0) - (p.existing_liens_cents or 0))
                              for p in properties if p.owned)
    out["properties"] = len(properties)
    return out


class IntakePod(Pod):
    name = "intake"
    emits = frozenset({"loan.application.started", "loan.application.completed", "loan.application.received",
                       "loan.ended"})

    def consumes(self):
        return {"lead.stage.changed": self.on_stage_changed, "loan.funded": self.on_funded}

    def on_funded(self, session: Session, event) -> None:
        loan = session.get(LoanFile, event.payload["loan_file_id"])
        if loan is None or loan.status == "funded":
            return
        loan.status, loan.ended_at, loan.follow_up_at = "funded", event.created_at, None
        audit(session, company_id=loan.company_id, actor="intake", entity="loan_file", entity_id=loan.id,
              action="funded")

    def end_file(self, session: Session, loan: "LoanFile", *, outcome: str, reason: str, actor: str,
                 now: datetime | None = None) -> "LoanFile":
        """Close a file that will not fund. Every pod that holds part of it hears `loan.ended` and winds down."""
        if outcome not in OUTCOMES:
            raise ValueError("choose withdrawn, denied or incomplete")
        if loan.status in FINISHED:
            raise ValueError(f"the file is already {loan.status}")
        if len(reason.strip()) < 5:
            raise ValueError("say why the file ended (five characters or more)")
        closing = self.registry.get("closing").get(session, loan.id) if self.registry else None
        if closing is not None and closing.status == "closed":
            raise ValueError("the loan has closed; a cancellation after closing is a rescission, recorded in funding")
        now = now or utcnow()
        loan.status, loan.ended_at, loan.end_reason = outcome, now, reason.strip()[:500]
        loan.last_activity_at, loan.follow_up_at = now, None
        for task in session.scalars(select(Task).where(Task.company_id == loan.company_id, Task.entity == "loan_file",
                                                       Task.entity_id == str(loan.id), Task.done_at.is_(None))):
            task.done_at = now  # work on a file that has ended is no longer due
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="ended", after={"outcome": outcome})
        self.emit(session, "loan.ended", {"loan_file_id": loan.id, "lead_id": loan.lead_id, "section": loan.section,
                                          "outcome": outcome, "reason": loan.end_reason,
                                          "ended_on": now.date().isoformat()}, loan.company_id)
        return loan

    # -- starting a file -----------------------------------------------------
    def on_stage_changed(self, session: Session, event) -> None:
        if event.payload.get("to") != "application":
            return
        crm = self.registry.get("crm")
        lead_id = event.payload["lead_id"]
        if session.scalar(select(func.count()).select_from(LoanFile).where(
                LoanFile.company_id == event.company_id, LoanFile.lead_id == lead_id)):
            return
        info = crm.lead_summary(session, lead_id)
        self.start(session, event.company_id, section=info["segment"], lead_id=lead_id,
                   borrower={"full_name": info["full_name"], "email": info["email"], "phone": info["phone"],
                             "contact_id": info["contact_id"]},
                   actor="intake", now=event.created_at)

    def start(self, session: Session, company_id: int, *, section: str, actor: str, lead_id: int | None = None,
              borrower: dict | None = None, now: datetime | None = None) -> LoanFile:
        if section not in SECTIONS:
            raise ValueError(f"unknown section {section}")
        now = now or utcnow()
        loan = LoanFile(company_id=company_id, lead_id=lead_id, section=section, created_at=now,
                        last_activity_at=now, follow_up_at=now + FOLLOW_UP_AFTER)
        session.add(loan)
        session.flush()
        if borrower:
            self.add_party(session, loan, role="borrower", actor=actor, now=now, **borrower)
        audit(session, company_id=company_id, actor=actor, entity="loan_file", entity_id=loan.id, action="start",
              after={"section": section, "lead_id": lead_id})
        self.emit(session, "loan.application.started",
                  {"loan_file_id": loan.id, "lead_id": lead_id, "section": section}, company_id)
        return loan

    # -- editing -------------------------------------------------------------
    def _touch(self, loan: LoanFile, now: datetime) -> None:
        if loan.status != "started":
            raise ValueError(f"the file is {loan.status}; reopen it before changing it")
        loan.last_activity_at, loan.follow_up_at = now, now + FOLLOW_UP_AFTER

    def add_party(self, session: Session, loan: LoanFile, *, role: str, full_name: str, actor: str,
                  tax_id: str | None = None, date_of_birth=None, now: datetime | None = None, **fields) -> Party:
        if role not in PARTY_ROLES:
            raise ValueError(f"unknown role {role}")
        if loan.status != "started":
            raise ValueError(f"the file is {loan.status}; reopen it before changing it")
        if not full_name or not full_name.strip():
            raise ValueError("a name is required")
        party = Party(loan_file_id=loan.id, role=role, full_name=full_name.strip()[:200])
        self._apply_party_fields(party, fields)
        if tax_id:
            set_tax_id(party, tax_id)
        if date_of_birth:
            set_date_of_birth(party, date_of_birth)
        self._touch(loan, now or utcnow())
        session.add(party)
        session.flush()
        # The audit names what changed, never the identifiers themselves.
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="add_party", after={"party_id": party.id, "role": role,
                                         "tax_id_given": bool(tax_id), "dob_given": bool(date_of_birth)})
        self._trid_check(session, loan, now or utcnow())
        return party

    @staticmethod
    def _apply_party_fields(party: Party, fields: dict) -> None:
        unknown = set(fields) - PARTY_FIELDS
        if unknown:
            raise ValueError(f"unknown party fields: {', '.join(sorted(unknown))}")
        for k, v in fields.items():
            if k == "monthly_income":
                party.monthly_income_cents = cents(v)
            elif k == "entity_state":
                party.entity_state = _state(v) if v else None
            else:
                setattr(party, k, v)
        if party.ownership_pct is not None and not 0 <= party.ownership_pct <= 100:
            raise ValueError("ownership must be 0 to 100 percent")
        if party.credit_score_estimate is not None and not 300 <= party.credit_score_estimate <= 850:
            raise ValueError("credit score must be 300 to 850")

    def update_party(self, session: Session, loan: LoanFile, party: Party, *, actor: str,
                     tax_id: str | None = None, date_of_birth=None, now: datetime | None = None,
                     **fields) -> Party:
        """Fill in or correct a party. Identifiers are replaced only when a new value is given."""
        if party.loan_file_id != loan.id:
            raise ValueError("that party is not on this file")
        if loan.status != "started":
            raise ValueError(f"the file is {loan.status}; reopen it before changing it")
        full_name = fields.pop("full_name", None)
        if full_name is not None:
            if not full_name.strip():
                raise ValueError("a name is required")
            party.full_name = full_name.strip()[:200]
        self._apply_party_fields(party, fields)
        if tax_id:
            set_tax_id(party, tax_id)
        if date_of_birth:
            set_date_of_birth(party, date_of_birth)
        self._touch(loan, now or utcnow())
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="update_party", after={"party_id": party.id, "fields": sorted(fields),
                                            "tax_id_given": bool(tax_id), "dob_given": bool(date_of_birth)})
        self._trid_check(session, loan, now or utcnow())
        return party

    def remove_party(self, session: Session, loan: LoanFile, party: Party, *, actor: str,
                     now: datetime | None = None) -> None:
        if party.loan_file_id != loan.id:
            raise ValueError("that party is not on this file")
        self._touch(loan, now or utcnow())
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="remove_party", before={"party_id": party.id, "role": party.role})
        session.delete(party)

    def remove_property(self, session: Session, loan: LoanFile, prop: Property, *, actor: str,
                        now: datetime | None = None) -> None:
        if prop.loan_file_id != loan.id:
            raise ValueError("that property is not on this file")
        self._touch(loan, now or utcnow())
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="remove_property", before={"property_id": prop.id, "address": prop.address})
        session.delete(prop)

    def add_property(self, session: Session, loan: LoanFile, *, actor: str, now: datetime | None = None,
                     **fields) -> Property:
        if loan.status != "started":
            raise ValueError(f"the file is {loan.status}; reopen it before changing it")
        unknown = set(fields) - PROPERTY_FIELDS - _MONEY_FIELDS
        if unknown:
            raise ValueError(f"unknown property fields: {', '.join(sorted(unknown))}")
        values: dict[str, Any] = {}
        for k, v in fields.items():
            values[f"{k}_cents" if k in _MONEY_FIELDS else k] = cents(v) if k in _MONEY_FIELDS else v
        if values.get("state"):
            values["state"] = _state(values["state"])
        if values.get("zip") and not re.fullmatch(r"\d{5}(-\d{4})?", str(values["zip"])):
            raise ValueError("ZIP must be 5 digits or ZIP+4")
        if values.get("units") is not None and not 1 <= int(values["units"]) <= 10_000:
            raise ValueError("units must be 1 to 10,000")
        if values.get("occupancy") and values["occupancy"] not in OCCUPANCY:
            raise ValueError(f"unknown occupancy {values['occupancy']}")
        for k in ("address", "city", "property_type"):
            if values.get(k) and len(str(values[k])) > {"address": 300, "city": 100, "property_type": 40}[k]:
                raise ValueError(f"{k.replace('_', ' ')} is too long")
        self._touch(loan, now or utcnow())
        prop = Property(loan_file_id=loan.id, **values)
        session.add(prop)
        session.flush()
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="add_property", after={"property_id": prop.id, "state": prop.state})
        self._trid_check(session, loan, now or utcnow())
        return prop

    def set_request(self, session: Session, loan: LoanFile, *, actor: str, purpose: str, loan_type: str,
                    requested_amount, cash_out=None, term_months: int | None = None,
                    now: datetime | None = None) -> LoanFile:
        if purpose not in PURPOSES:
            raise ValueError(f"unknown purpose {purpose}")
        if LOAN_TYPES.get(loan_type) != loan.section:
            raise ValueError(f"{loan_type} is not a {loan.section} loan type")
        amount, cash = cents(requested_amount), cents(cash_out)
        if not amount:
            raise ValueError("the requested amount must be more than zero")
        if term_months is not None and not 1 <= int(term_months) <= 480:
            raise ValueError("term must be 1 to 480 months")
        self._touch(loan, now or utcnow())
        before = {"purpose": loan.purpose, "loan_type": loan.loan_type, "amount": loan.requested_amount_cents}
        loan.purpose, loan.loan_type = purpose, loan_type
        loan.requested_amount_cents, loan.cash_out_cents = amount, cash
        loan.term_months = term_months
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="set_request", before=before,
              after={"purpose": purpose, "loan_type": loan_type, "amount": loan.requested_amount_cents})
        self._trid_check(session, loan, now or utcnow())
        return loan

    def trid_facts_missing(self, session: Session, loan: LoanFile) -> list[str]:
        """Which of the six application facts (name, income, SSN, address, value, amount) are missing."""
        people = [p for p in self.parties(session, loan) if p.role in ("borrower", "co_borrower")]
        props = self.properties(session, loan)
        have = {
            "name": any(p.full_name for p in people),
            "income": any(p.monthly_income_cents is not None for p in people),
            "ssn": any(p.tax_id_enc for p in people),
            "property address": any(p.address for p in props),
            "estimated value": any(p.purchase_price_cents or p.as_is_value_cents for p in props),
            "loan amount": bool(loan.requested_amount_cents),
        }
        return [k for k, ok in have.items() if not ok]

    def _trid_check(self, session: Session, loan: LoanFile, now: datetime) -> None:
        if loan.section != "consumer" or loan.trid_application_at is not None:
            return
        session.flush()
        if self.trid_facts_missing(session, loan):
            return
        loan.trid_application_at = now
        audit(session, company_id=loan.company_id, actor="intake", entity="loan_file", entity_id=loan.id,
              action="trid_application", after={"at": now.isoformat()})
        self.emit(session, "loan.application.received", {"loan_file_id": loan.id, "received_at": now.isoformat()},
                  loan.company_id)

    # -- completeness ----------------------------------------------------------
    def parties(self, session: Session, loan: LoanFile) -> list[Party]:
        return session.scalars(select(Party).where(Party.loan_file_id == loan.id).order_by(Party.id)).all()

    def properties(self, session: Session, loan: LoanFile) -> list[Property]:
        return session.scalars(select(Property).where(Property.loan_file_id == loan.id).order_by(Property.id)).all()

    def missing_facts(self, session: Session, loan: LoanFile) -> list[str]:
        out = []
        for fact in LOAN_FACTS:
            col = "requested_amount_cents" if fact == "requested_amount" else fact
            if getattr(loan, col) in (None, ""):
                out.append(f"loan: {fact.replace('_', ' ')}")
        parties = self.parties(session, loan)
        borrowers = [p for p in parties if p.role in ("borrower", "co_borrower")]
        if not borrowers:
            out.append("parties: no borrower")
        for p in borrowers:
            need = BORROWER_FACTS + (CONSUMER_BORROWER_FACTS if loan.section == "consumer" else ())
            for fact in need:
                present = {"ssn": p.tax_id_enc, "date_of_birth": p.date_of_birth_enc,
                           "monthly_income": p.monthly_income_cents, "employment": p.employment}.get(fact,
                                                                                                  getattr(p, fact, None))
                if present in (None, "", {}):
                    out.append(f"{p.full_name}: {fact.replace('_', ' ')}")
        entities = [p for p in parties if p.role == "entity"]
        for e in entities:
            if not e.tax_id_enc:
                out.append(f"{e.full_name}: EIN")
            if not any(g.role == "guarantor" for g in parties):
                out.append(f"{e.full_name}: no guarantor named")
        if loan.section == "consumer" and entities:
            out.append("consumer loans cannot be made to an entity")
        props = self.properties(session, loan)
        if not props:
            out.append("properties: none")
        if loan.loan_type == "blanket" and len(props) < 2:
            out.append("blanket loan: needs at least two properties")
        for i, prop in enumerate(props, 1):
            label = prop.address or f"property {i}"
            for fact in REQUIRED.get(loan.loan_type or "", {}).get("property", ()):
                col = f"{fact}_cents" if fact in _MONEY_FIELDS else fact
                if getattr(prop, col) in (None, ""):
                    out.append(f"{label}: {fact.replace('_', ' ')}")
            if loan.section != "consumer" and prop.occupancy in ("primary", "second_home"):
                out.append(f"{label}: investor and commercial loans cannot be on a home the borrower lives in "
                           "(a second home is personal use)")
            if loan.section != "consumer" and _street(prop.address) and any(
                    _street(p.address) == _street(prop.address) for p in borrowers + [
                        g for g in parties if g.role == "guarantor"]):
                out.append(f"{label}: a borrower or guarantor gives this as their home address; "
                           "it cannot secure a business-purpose loan")
            if loan.purpose == "purchase" and not prop.owned and prop.purchase_price_cents is None:
                out.append(f"{label}: purchase price")
        if loan.section != "consumer" and not loan.bp_certified_by:
            out.append("business-purpose certification: not signed")
        return out

    def certify_business_purpose(self, session: Session, loan: LoanFile, *, certified_by: str, method: str,
                                 signed_on: date, actor: str, now: datetime | None = None) -> LoanFile:
        """Record that the borrower certified the loan is for business purposes. A signer must be a borrower,
        guarantor or an entity's guarantor named on the file; the wording shown is the version published under
        Compliance at the time (or the built-in draft, recorded as version 0)."""
        if loan.section == "consumer":
            raise ValueError("a consumer loan is not a business-purpose loan")
        if loan.status in FINISHED:
            raise ValueError(f"the file is {loan.status}")
        if method not in BP_METHODS:
            raise ValueError("choose how it was signed: signed form, electronic signature or the borrower portal")
        now = now or utcnow()
        if signed_on > now.date() or signed_on < loan.created_at.date() - timedelta(days=30):
            raise ValueError("the signing date must be recent and not in the future")
        signers = {p.full_name.strip().lower() for p in self.parties(session, loan)
                   if p.role in ("borrower", "co_borrower", "guarantor")}
        if certified_by.strip().lower() not in signers:
            raise ValueError("the person signing must be a borrower or guarantor named on the file")
        wording = self.registry.get("compliance").wording(session, loan.company_id, "business_purpose_certification") \
            if self.registry else None
        loan.bp_certified_by, loan.bp_method, loan.bp_signed_on = certified_by.strip()[:200], method, signed_on
        loan.bp_wording_version, loan.bp_recorded_by = (wording.version if wording else 0), actor[:320]
        self._touch(loan, now)
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="business_purpose_certified",
              after={"by": loan.bp_certified_by, "method": method, "signed_on": signed_on.isoformat(),
                     "wording_version": loan.bp_wording_version})
        return loan

    def complete(self, session: Session, loan: LoanFile, *, actor: str, now: datetime | None = None) -> LoanFile:
        missing = self.missing_facts(session, loan)
        if missing:
            raise ValueError("the application is missing: " + "; ".join(missing))
        if self.registry is not None:
            self.registry.get("compliance").require_consumer_licence(session, loan, (now or utcnow()).date())
        now = now or utcnow()
        self._touch(loan, now)
        loan.status, loan.step, loan.completed_at, loan.follow_up_at = "completed", "review", now, None
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="complete")
        self.emit(session, "loan.application.completed",
                  {"loan_file_id": loan.id, "lead_id": loan.lead_id, "section": loan.section,
                   "loan_type": loan.loan_type, "properties": len(self.properties(session, loan))}, loan.company_id)
        return loan

    def reopen(self, session: Session, loan: LoanFile, *, actor: str, now: datetime | None = None) -> LoanFile:
        if loan.status != "completed":
            raise ValueError(f"only a completed file can be reopened; this one is {loan.status}")
        now = now or utcnow()
        loan.status, loan.completed_at = "started", None
        loan.last_activity_at, loan.follow_up_at = now, now + FOLLOW_UP_AFTER
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="reopen")
        return loan

    # -- self-checks -------------------------------------------------------------
    def _idle(self, session: Session, now: datetime) -> list[LoanFile]:
        return session.scalars(select(LoanFile).where(LoanFile.status == "started",
                                                      LoanFile.follow_up_at <= now)).all()

    def _without_task(self, session: Session, now: datetime) -> list[LoanFile]:
        tasked = select(Task.entity_id).where(Task.entity == "loan_file", Task.kind == "application_follow_up",
                                              Task.done_at.is_(None))
        open_ids = set(session.scalars(tasked))
        return [f for f in self._idle(session, now) if str(f.id) not in open_ids]

    def _completed_but_missing(self, session: Session) -> list[LoanFile]:
        return [f for f in session.scalars(select(LoanFile).where(LoanFile.status == "completed"))
                if self.missing_facts(session, f)]

    def checks(self) -> list[Check]:
        def idle(session, now):
            n = len(self._without_task(session, now))
            return CheckResult(n == 0, f"{n} application(s) idle past their follow-up date with no task")

        def follow_up(session, now):
            for f in self._without_task(session, now):
                session.add(Task(company_id=f.company_id, pod=self.name, kind="application_follow_up",
                                 title=f"Application {f.id} has had no activity: follow up with the borrower",
                                 entity="loan_file", entity_id=str(f.id), due_at=now))

        def incomplete(session, now):
            n = len(self._completed_but_missing(session))
            return CheckResult(n == 0, f"{n} completed application(s) are missing required facts")

        return [
            Check("applications_idle", idle, remedy=follow_up,
                  description="Every idle application has a follow-up task"),
            # No remedy: whether to reopen a completed file is a person's call.
            Check("completed_applications_missing_facts", incomplete,
                  description="Every completed application has the facts its loan type needs"),
        ]

    # -- weekly review -------------------------------------------------------------
    def optimize(self, session: Session, now: datetime) -> list[dict]:
        rows = session.execute(select(LoanFile.status, LoanFile.step, func.count())
                               .where(LoanFile.created_at >= now - timedelta(days=28))
                               .group_by(LoanFile.status, LoanFile.step)
                               .order_by(LoanFile.status, LoanFile.step)).all()
        return [{"kind": "applications_by_status_and_step", "window_days": 28, "rows": [list(r) for r in rows]}]
