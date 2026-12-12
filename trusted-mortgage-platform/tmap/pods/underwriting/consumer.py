"""Underwriting for consumer (residential) loans: conventional, FHA and VA.

The same runs, findings and conditions as investor underwriting, with consumer rules in place of the
investor file checks: qualifying income from confirmed documents, the full housing payment, debt-to-income
and VA residual income, the program's score, LTV, occupancy, loan-limit, reserve and waiting-period rules,
and the eight ability-to-repay factors of Regulation Z (12 CFR 1026.43(c)(2)). Every shortfall comes with
the specific change that would fix it.

Rules decide. Figures the borrower stated count only until a document confirms them, and a file built on
stated figures is never "ready".
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String, UniqueConstraint, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import audit, get_setting
from tmap.kernel.pod import Check, CheckResult
from tmap.pods.underwriting import consumer_playbooks
from tmap.pods.underwriting import consumer_rules as R
from tmap.pods.underwriting.consumer_playbooks import SELF_EMPLOYED, ConsumerCtx
from tmap.pods.underwriting.pod import UnderwritingInvestorPod

D = Decimal
PROGRAMS = ("conventional", "fha", "va")
LIMIT_PROGRAMS = ("conforming", "fha")
INCOME_CODES = ("pay_stub", "w2", "tax_return", "business_tax_return", "ytd_pnl", "credit_report")
CREDIT_REPORT_MAX_DAYS = 120
REFRESH_DAYS = 7
ATR_FACTORS = (
    ("income_or_assets", "Current or reasonably expected income or assets"),
    ("employment", "Current employment status"),
    ("payment", "Monthly payment on this loan"),
    ("simultaneous_loan", "Monthly payment on any simultaneous loan"),
    ("mortgage_obligations", "Monthly mortgage-related obligations (taxes, insurance, HOA, MI)"),
    ("debts", "Current debts, alimony and child support"),
    ("dti_or_residual", "Monthly debt-to-income ratio or residual income"),
    ("credit_history", "Credit history"),
)
PROFILE_MONEY = ("monthly_debts", "alimony_child_support", "second_lien", "second_lien_payment", "mi_monthly",
                 "closing_costs", "gift_funds", "monthly_tax_withholding")
PROFILE_OTHER = ("household_size", "county", "square_feet", "va_exempt", "va_subsequent_use", "first_time_buyer",
                 "derogatory_events", "employment_verified")


class ConsumerProfile(Base):
    """What the consumer rules need beyond the application: stated until a document confirms it."""
    __tablename__ = "uw_consumer_profiles"
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    household_size: Mapped[int | None] = mapped_column(Integer)
    county: Mapped[str | None] = mapped_column(String(80))
    square_feet: Mapped[int | None] = mapped_column(Integer)
    monthly_debts_cents: Mapped[int | None] = mapped_column(Integer)          # stated; the credit report confirms
    alimony_child_support_cents: Mapped[int | None] = mapped_column(Integer)
    second_lien_cents: Mapped[int | None] = mapped_column(Integer)            # simultaneous second, 0 when none
    second_lien_payment_cents: Mapped[int | None] = mapped_column(Integer)
    mi_monthly_cents: Mapped[int | None] = mapped_column(Integer)             # conventional MI quote
    closing_costs_cents: Mapped[int | None] = mapped_column(Integer)          # estimate until disclosures
    gift_funds_cents: Mapped[int | None] = mapped_column(Integer)
    monthly_tax_withholding_cents: Mapped[int | None] = mapped_column(Integer)  # VA residual uses net income
    va_exempt: Mapped[bool] = mapped_column(Boolean, default=False)
    va_subsequent_use: Mapped[bool] = mapped_column(Boolean, default=False)
    first_time_buyer: Mapped[bool | None] = mapped_column(Boolean)
    employment_verified: Mapped[bool] = mapped_column(Boolean, default=False)  # set when the VOE is recorded
    derogatory_events: Mapped[Any] = mapped_column(JSON, default=list)
    # [{"kind": "bankruptcy_ch7", "completed_on": "2021-03-01", "extenuating": false}]
    updated_by: Mapped[str] = mapped_column(String(320), default="")
    updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class ProgramLimit(Base):
    """A county loan limit for a year, recorded by a person from the published FHFA or HUD figure."""
    __tablename__ = "uw_program_limits"
    __table_args__ = (UniqueConstraint("company_id", "year", "program", "state", "county", "units"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    year: Mapped[int] = mapped_column(Integer)
    program: Mapped[str] = mapped_column(String(12))      # conforming | fha
    state: Mapped[str] = mapped_column(String(2))
    county: Mapped[str] = mapped_column(String(80))       # lower case, without "county"
    units: Mapped[int] = mapped_column(Integer)
    limit_cents: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(300))
    verified_by: Mapped[str] = mapped_column(String(320))
    verified_at: Mapped[datetime] = mapped_column(UTCDateTime)


def county_key(county: str | None) -> str:
    c = (county or "").strip().lower()
    for suffix in (" county", " parish", " borough"):
        if c.endswith(suffix):
            c = c[: -len(suffix)]
    return c


class UnderwritingConsumerPod(UnderwritingInvestorPod):
    name = "underwriting_consumer"
    sections = ("consumer",)
    playbooks = consumer_playbooks.PLAYBOOKS
    text = consumer_playbooks.TEXT

    # -- inputs ------------------------------------------------------------------------------
    def profile(self, session: Session, loan) -> ConsumerProfile | None:
        return session.get(ConsumerProfile, loan.id)

    def set_profile(self, session: Session, loan, *, actor: str, now: datetime | None = None, **fields) -> ConsumerProfile:
        if loan.section not in self.sections:
            raise ValueError(f"{loan.section} files have no consumer profile")
        unknown = set(fields) - set(PROFILE_MONEY) - set(PROFILE_OTHER)
        if unknown:
            raise ValueError(f"unknown field(s): {', '.join(sorted(unknown))}")
        from tmap.pods.intake.pod import cents
        p = self.profile(session, loan) or ConsumerProfile(loan_file_id=loan.id, company_id=loan.company_id,
                                                           derogatory_events=[])
        before = {}
        for k, v in fields.items():
            if k in PROFILE_MONEY:
                col, value = f"{k}_cents", cents(v)
            elif k == "derogatory_events":
                col, value = k, self._derog(v)
            elif k == "county":
                col, value = k, (str(v).strip()[:80] or None) if v is not None else None
            elif k in ("household_size", "square_feet"):
                col, value = k, None if v in (None, "") else int(v)
                if value is not None and value < (1 if k == "household_size" else 100):
                    raise ValueError(f"{k.replace('_', ' ')} is not plausible")
            else:
                col, value = k, None if v is None and k == "first_time_buyer" else bool(v)
            before[col] = getattr(p, col, None)
            setattr(p, col, value)
        p.updated_by, p.updated_at = actor[:320], now or utcnow()
        session.add(p)
        session.flush()
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="consumer_profile", after={"fields": sorted(fields)})
        self._rerun(session, loan.id, "profile changed", now)
        return p

    @staticmethod
    def _derog(events) -> list[dict]:
        out = []
        for e in events or []:
            kind = e.get("kind")
            if kind not in R.DEROG_KINDS:
                raise ValueError(f"credit event kind must be one of {', '.join(R.DEROG_KINDS)}")
            when = date.fromisoformat(str(e.get("completed_on")))
            out.append({"kind": kind, "completed_on": when.isoformat(), "extenuating": bool(e.get("extenuating"))})
        return out

    def record_limit(self, session: Session, *, company_id: int, year: int, program: str, state: str, county: str,
                     units: int, limit, source: str, actor: str, now: datetime | None = None) -> ProgramLimit:
        from tmap.pods.intake.pod import LoanFile, cents
        if program not in LIMIT_PROGRAMS:
            raise ValueError(f"program must be one of {', '.join(LIMIT_PROGRAMS)}")
        if units not in (1, 2, 3, 4):
            raise ValueError("units must be 1 to 4")
        if not source.strip():
            raise ValueError("name where the limit was published")
        amount = cents(limit)
        if not amount:
            raise ValueError("the limit must be a positive amount")
        key = dict(company_id=company_id, year=year, program=program, state=state.upper()[:2],
                   county=county_key(county), units=units)
        row = session.scalar(select(ProgramLimit).filter_by(**key)) or ProgramLimit(**key, limit_cents=0, source="",
                                                                                     verified_by="", verified_at=now or utcnow())
        row.limit_cents, row.source, row.verified_by, row.verified_at = amount, source.strip()[:300], actor[:320], now or utcnow()
        session.add(row)
        session.flush()
        audit(session, company_id=company_id, actor=actor, entity="program_limit", entity_id=row.id,
              action="record", after={**key, "limit_cents": amount})
        # Only the open files this limit can change: same county and state.
        files = session.scalars(select(LoanFile).join(ConsumerProfile, ConsumerProfile.loan_file_id == LoanFile.id)
                                .where(LoanFile.company_id == company_id, LoanFile.section == "consumer",
                                       LoanFile.status == "completed")).all()
        intake = self.registry.get("intake")
        for loan in files:
            prof = self.profile(session, loan)
            if county_key(prof.county) != key["county"]:
                continue
            if any((p.state or "").upper() == key["state"] for p in intake.properties(session, loan)):
                self.underwrite(session, loan, reason="loan limit recorded", now=now)
        return row

    def _limit(self, session: Session, loan, program: str, state: str | None, county: str | None, units: int,
               year: int) -> ProgramLimit | None:
        return session.scalar(select(ProgramLimit).filter_by(company_id=loan.company_id, year=year, program=program,
                                                             state=(state or "").upper(), county=county_key(county),
                                                             units=units))

    def _ctx(self, session, loan, parties, props, verified) -> ConsumerCtx:
        prof = self.profile(session, loan)
        subject = self._subject(props, verified)
        value = self._value(loan, subject)
        ltv = R.ratio(loan.requested_amount_cents, value) if value else None
        return ConsumerCtx(loan=loan, parties=parties, props=props, verified=verified, profile=prof, ltv=ltv)

    def _extra_inputs(self, session: Session, loan):
        prof = self.profile(session, loan)
        facts = self.registry.get("documents").confirmed_facts(session, loan.id, INCOME_CODES)
        limits = session.execute(select(ProgramLimit.id, ProgramLimit.limit_cents)
                                 .where(ProgramLimit.company_id == loan.company_id).order_by(ProgramLimit.id)).all()
        rate = get_setting(session, loan.company_id, "consumer_qualifying_rate_pct")
        return {"profile": None if prof is None else {c.name: getattr(prof, c.name) for c in ConsumerProfile.__table__.columns
                                                      if c.name not in ("updated_by", "updated_at")},
                "facts": facts, "limits": [list(x) for x in limits], "rate": rate}

    # -- helpers -----------------------------------------------------------------------------
    @staticmethod
    def _subject(props, verified):
        from tmap.pods.pricing.pod import _with_verified
        if not props:
            return None
        home = next((p for p in props if p.occupancy in ("primary", "second_home")), props[0])
        return _with_verified(home, verified.get("properties", {}).get(home.id, {}))

    @staticmethod
    def _value(loan, s) -> int | None:
        if s is None:
            return None
        if loan.purpose == "purchase" and not s.owned:
            known = [v for v in (s.purchase_price_cents, s.as_is_value_cents) if v]
            return min(known) if known else None
        return s.as_is_value_cents

    @staticmethod
    def _people(parties):
        return [p for p in parties if p.role in ("borrower", "co_borrower")]

    # -- the consumer findings ---------------------------------------------------------------
    def _file_findings(self, session: Session, loan, ctx, result) -> list[tuple[str, str, str, str]]:
        shared = [f for f in super()._file_findings(session, loan, ctx, result)
                  if f[0].startswith(("changed:", "flag:"))]
        out: list[tuple[str, str, str, str]] = []
        add = lambda key, sev, msg, src: out.append((key, sev, msg, src))  # noqa: E731
        program = loan.loan_type
        src = {"conventional": R.CONVENTIONAL["source"], "fha": R.FHA["source"], "va": R.VA["source"]}.get(program, "")
        today = (getattr(self, "_now", None) or utcnow()).date()
        prof = ctx.profile
        people = self._people(ctx.parties)
        if prof is None:
            add("profile", "needs_info", "The consumer details (household, debts, county, closing costs) are not "
                "recorded yet", "consumer profile")
        if program not in PROGRAMS:
            add("program", "info", f"{program or 'This loan type'} is decided by the lender's guideline alone; "
                "no agency rules are applied", "underwriting")
        if len(ctx.props) != 1:
            add("collateral", "blocker", f"A consumer loan is secured by one home; this file has {len(ctx.props)} "
                "properties", "intake")
            return out + shared
        s = self._subject(ctx.props, ctx.verified)
        occupancy, units = s.occupancy or "primary", s.units
        if units is None:
            add("units", "needs_info", "The number of units is not recorded", "intake")
            units = 1
        value = self._value(loan, s)
        base = loan.requested_amount_cents or 0
        term = loan.term_months or 360

        # Credit: a tri-merge report per borrower, scores and debts.
        scores, debts_verified, debts_confirmed = self._credit(session, loan, people, today, add)
        rep = None
        if scores:
            rep = (round(sum(scores) / len(scores)) if program == "conventional" else min(scores))
        # Income.
        income, income_verified = self._income(session, loan, people, add)
        # Rate and the full payment.
        rate_s = (result.rate_pct if result is not None and result.rate_pct else
                  get_setting(session, loan.company_id, "consumer_qualifying_rate_pct"))
        rate = D(str(rate_s)) if rate_s else None
        if rate is None:
            add("rate", "needs_info", "No rate to qualify at: no verified rate sheet prices this file and no "
                "qualifying rate is set", "pricing; setting consumer_qualifying_rate_pct")
        ltv = R.ratio(base, value) if value else None
        if value is None:
            add("value", "needs_info", "The home's value (price and appraised value) is not known", "intake")
        financed_fee, fee_note = 0, None
        if program == "fha" and base:
            financed_fee = R.cents(D(base) * R.FHA["ufmip_pct"] / 100)
            fee_note = f"upfront MIP {R.FHA['ufmip_pct']}% ({R.money(financed_fee)}) financed"
        if program == "va" and base and value:
            if prof is not None and prof.va_exempt:
                fee_note = "VA funding fee: exempt"
            else:
                down = D(100) - (ltv or D(100))
                pct = R.va_funding_fee_pct(purpose=loan.purpose or "purchase", down_pct=down,
                                           subsequent_use=bool(prof and prof.va_subsequent_use))
                financed_fee = R.cents(D(base) * pct / 100)
                fee_note = f"VA funding fee {pct}% ({R.money(financed_fee)}) financed"
        loan_total = base + financed_fee
        pi = R.monthly_pi(loan_total, rate, term) if rate is not None and loan_total else None
        taxes = s.annual_taxes_cents
        insurance = s.annual_insurance_cents
        hoa = s.monthly_hoa_cents if s.monthly_hoa_cents is not None else 0
        mi = 0
        mi_known = True
        if program == "conventional" and ltv is not None and ltv > R.CONVENTIONAL["mi_above_ltv"]:
            mi = prof.mi_monthly_cents if prof is not None and prof.mi_monthly_cents is not None else None
            if mi is None:
                mi_known = False
                add("mi", "needs_info", f"At {ltv}% of value the loan needs mortgage insurance; no MI quote is "
                    "recorded, so the payment is incomplete", R.CONVENTIONAL["source"])
        if program == "fha" and base and ltv is not None:
            pct = R.fha_annual_mip_pct(base, ltv, term)
            mi = R.cents(D(base) * pct / 100 / 12)
            fee_note = (fee_note + "; " if fee_note else "") + f"annual MIP {pct}% ({R.money(mi)} a month)"
        if taxes is None:
            add("taxes", "needs_info", "Property taxes are not known", "intake; tax bill")
        if insurance is None:
            add("insurance", "needs_info", "Homeowner's insurance is not known", "intake; insurance quote")
        second_pay = prof.second_lien_payment_cents if prof is not None else None
        housing = None
        if pi is not None and taxes is not None and insurance is not None and mi is not None:
            housing = pi + R.cents(D(taxes) / 12) + R.cents(D(insurance) / 12) + hoa + mi + (second_pay or 0)
            add("payment", "info", f"Housing payment {R.money(housing)} a month: principal and interest "
                f"{R.money(pi)} on {R.money(loan_total)} at {rate}% over {term} months, taxes "
                f"{R.money(R.cents(D(taxes) / 12))}, insurance {R.money(R.cents(D(insurance) / 12))}, HOA "
                f"{R.money(hoa)}, mortgage insurance {R.money(mi)}"
                + (f", second lien {R.money(second_pay)}" if second_pay else "")
                + (f" ({fee_note})" if fee_note else ""), "underwriting calculation")
        other = None
        if debts_verified is not None or (prof is not None and prof.monthly_debts_cents is not None):
            other = (debts_verified if debts_verified is not None else prof.monthly_debts_cents) + \
                ((prof.alimony_child_support_cents or 0) if prof is not None else 0)
        front = R.ratio(housing, income)
        back = R.ratio(None if housing is None or other is None else housing + other, income)
        if income is not None and housing is not None and other is not None:
            add("dti", "info", f"Debt-to-income {front}% housing, {back}% total on {R.money(income)} monthly "
                f"income{'' if income_verified else ' (stated, not yet confirmed)'} and {R.money(other)} other "
                f"debts{'' if debts_confirmed else ' (stated)'}", "underwriting calculation")

        # Reserves and money to close.
        liquid = ctx.verified.get("liquid_assets")
        gift = (prof.gift_funds_cents or 0) if prof is not None else 0
        costs = prof.closing_costs_cents if prof is not None else None
        if loan.purpose == "purchase" and not s.owned:
            price = s.purchase_price_cents or 0
            to_close = max(0, price - base) + (costs or 0)
        else:
            to_close = max(0, (s.existing_liens_cents or 0) + (costs or 0) - base)
        if costs is None:
            add("closing_costs", "needs_info", "No closing cost estimate is recorded; money to close is incomplete",
                "consumer profile")
        reserves = None
        if liquid is None:
            add("funds_to_close", "needs_info", f"{R.money(to_close)} is needed to close; no bank statement is "
                "confirmed yet", "documents")
        else:
            available = liquid + gift
            if available < to_close:
                add("funds_to_close", "blocker", f"{R.money(to_close)} is needed to close but {R.money(available)} is "
                    "confirmed" + (f" including {R.money(gift)} of gift funds" if gift else ""), "confirmed bank statements")
                add("yes:funds", "info", f"Find {R.money(to_close - available)} more: a documented gift from a relative, "
                    "seller-paid closing costs, or a lower price", "find your yes")
            else:
                add("funds_to_close", "info", f"{R.money(available)} confirmed covers the {R.money(to_close)} needed to "
                    "close", "confirmed bank statements")
            if housing:
                reserves = R.q2(D(max(0, liquid - max(0, to_close - gift))) / D(housing))

        # Program rules.
        strong = (rep is not None and rep >= R.STRONG_SCORE) or (reserves is not None and reserves >= R.STRONG_RESERVES)
        factors = [x for x in ((f"credit score {rep}" if rep is not None and rep >= R.STRONG_SCORE else None),
                               (f"{reserves} months of reserves" if reserves is not None and reserves >= R.STRONG_RESERVES
                                else None)) if x]
        if program in PROGRAMS:
            self._program(add, program, src, loan, prof, s, occupancy, units, rep, ltv, value, base, back, front,
                          income, housing, other, reserves, strong, factors, rate, term, pi, today, session)
        # Ability to repay.
        employment_ok = bool(prof and prof.employment_verified) or income_verified
        atr = {
            "income_or_assets": income_verified,
            "employment": employment_ok,
            "payment": pi is not None,
            "simultaneous_loan": prof is not None and (prof.second_lien_cents is not None),
            "mortgage_obligations": taxes is not None and insurance is not None and mi_known,
            "debts": debts_confirmed,
            "dti_or_residual": back is not None and income_verified and debts_confirmed,
            "credit_history": bool(scores) and debts_confirmed,
        }
        missing = [label for key, label in ATR_FACTORS if not atr[key]]
        if missing:
            add("atr", "needs_info", f"Ability to repay: {len(missing)} of 8 factors not yet verified: "
                + "; ".join(missing), "12 CFR 1026.43(c)(2)")
        else:
            add("atr", "info", "Ability to repay: all 8 factors are verified from documents", "12 CFR 1026.43(c)(2)")
        return out + shared

    def _credit(self, session, loan, people, today, add):
        documents = self.registry.get("documents")
        reports = documents.confirmed_facts(session, loan.id, ("credit_report",))
        by_party: dict[int, dict] = {}
        for r in reports:
            if r["party_id"] is None:
                continue
            cur = by_party.get(r["party_id"])
            if cur is None or (r["facts"].get("report_date") or "") > (cur["facts"].get("report_date") or ""):
                by_party[r["party_id"]] = r
        scores, debts, confirmed = [], 0, True
        for p in people:
            r = by_party.get(p.id)
            if r is None:
                confirmed = False
                add(f"credit:{p.id}", "needs_info", f"No confirmed credit report for {p.full_name}"
                    + (f"; their estimate of {p.credit_score_estimate} is used meanwhile" if p.credit_score_estimate else ""),
                    "documents")
                if p.credit_score_estimate:
                    scores.append(p.credit_score_estimate)
                continue
            f = r["facts"]
            if f.get("middle_score") is not None:
                scores.append(int(f["middle_score"]))
            else:
                confirmed = False
                add(f"credit:{p.id}", "needs_info", f"{p.full_name}'s credit report has no middle score confirmed",
                    f"document {r['document_id']}")
            if f.get("monthly_debt_payments") is not None:
                debts += int(f["monthly_debt_payments"])
            else:
                confirmed = False
            if f.get("report_date"):
                age = (today - date.fromisoformat(f["report_date"])).days
                if age > CREDIT_REPORT_MAX_DAYS:
                    add(f"credit_age:{p.id}", "condition", f"{p.full_name}'s credit report is {age} days old; "
                        f"lenders want one under {CREDIT_REPORT_MAX_DAYS} days at closing", f"document {r['document_id']}")
        return scores, (debts if confirmed and people else None), confirmed and bool(people)

    def _income(self, session, loan, people, add):
        documents = self.registry.get("documents")
        rows = documents.confirmed_facts(session, loan.id, INCOME_CODES)
        total, verified = 0, bool(people)
        for p in people:
            mine = lambda code: [r["facts"] for r in rows if r["code"] == code and r["party_id"] == p.id]  # noqa: E731
            kind = ((p.employment or {}).get("type") or "").lower()
            if kind in SELF_EMPLOYED:
                inc = R.self_employed_income(mine("tax_return"), mine("business_tax_return"), mine("ytd_pnl"))
            else:
                inc = R.wage_income(mine("pay_stub"), mine("w2"))
            for i, (sev, msg) in enumerate(inc.issues):
                add(f"income:{p.id}:{i}", sev, f"{p.full_name}: {msg}", "confirmed income documents")
            if inc.monthly is None:
                verified = False
                if p.monthly_income_cents is None:
                    add(f"income_amount:{p.id}", "needs_info", f"{p.full_name}: no income is known", "intake")
                    return None, False
                total += p.monthly_income_cents
            else:
                total += inc.monthly
                add(f"income_calc:{p.id}", "info", f"{p.full_name}: qualifying income {R.money(inc.monthly)} a month. "
                    + ". ".join(inc.detail), "confirmed income documents")
                stated = p.monthly_income_cents
                if stated and inc.monthly < stated * 0.9:
                    add(f"income_gap:{p.id}", "info", f"{p.full_name}: documents support {R.money(inc.monthly)} a month, "
                        f"below the {R.money(stated)} on the application", "confirmed income documents")
        return (total if people else None), verified

    def _program(self, add, program, src, loan, prof, s, occupancy, units, rep, ltv, value, base, back, front,
                 income, housing, other, reserves, strong, factors, rate, term, pi, today, session):
        purpose = loan.purpose or "purchase"
        # Occupancy.
        allowed_occ = {"fha": R.FHA["occupancy"], "va": R.VA["occupancy"]}.get(program)
        if allowed_occ and occupancy not in allowed_occ:
            add("occupancy", "blocker", f"{program.upper()} loans are for the borrower's own home; this one is "
                f"{occupancy.replace('_', ' ')}", src)
        if units > 4:
            add("units", "blocker", f"{units} units: consumer programs cover 1 to 4 units", src)
            return
        # Score.
        if rep is None:
            add("score", "needs_info", "No credit score is known", "credit report")
        elif program == "conventional" and rep < R.CONVENTIONAL["min_score"]:
            add("score", "blocker", f"Credit score {rep} is below the conventional minimum of "
                f"{R.CONVENTIONAL['min_score']}", src)
            add("yes:score", "info", f"Raise the score {R.CONVENTIONAL['min_score'] - rep} points (pay revolving "
                "balances under 10% of their limits and rescore), or look at FHA", "find your yes")
        elif program == "fha" and rep < R.FHA["min_score"]:
            add("score", "blocker", f"Credit score {rep} is below FHA's minimum of {R.FHA['min_score']}", src)
        else:
            add("score", "info", f"Credit score {rep} meets the {program.upper() if program != 'conventional' else 'conventional'} "
                "minimum" + (" (no agency minimum; lenders usually set one)" if program == "va" else ""), src)
        # LTV.
        cap = R.max_ltv(program, occupancy=occupancy, units=units, purpose=purpose, score=rep)
        if ltv is not None:
            cltv = R.ratio(base + ((prof.second_lien_cents or 0) if prof else 0), value) if value else None
            if cap is None:
                add("ltv", "blocker", f"{occupancy.replace('_', ' ')} {units}-unit {purpose.replace('_', ' ')} is not "
                    f"eligible for {program}", src)
            elif ltv > cap:
                add("ltv", "blocker", f"Loan-to-value {ltv}% is over the {cap}% maximum for this "
                    f"{program} loan", src)
                fits = R.cents(D(value) * cap / 100)
                add("yes:ltv", "info", f"Put {R.money(base - fits)} more down (a loan of {R.money(fits)} is "
                    f"{cap}% of value), or a higher appraisal", "find your yes")
            else:
                add("ltv", "info", f"Loan-to-value {ltv}% is within the {cap}% maximum"
                    + (f"; combined {cltv}%" if cltv is not None and cltv != ltv else ""), src)
            if program == "conventional" and ltv > 95 and purpose == "purchase" and prof is not None \
                    and prof.first_time_buyer is False and occupancy == "primary":
                add("ltv_97", "exception", "Above 95% loan-to-value usually needs at least one first-time buyer "
                    "(or a HomeReady/Home Possible loan); confirm the lender's program", src)
        # Loan limits.
        if program in ("conventional", "fha"):
            lp = "conforming" if program == "conventional" else "fha"
            county = prof.county if prof is not None else None
            if not county:
                add("loan_limit", "needs_info", "The county is not recorded, so the loan limit cannot be checked",
                    "consumer profile")
            else:
                lim = self._limit(session, loan, lp, s.state, county, units, today.year)
                if lim is None:
                    add("loan_limit", "needs_info", f"The {today.year} {lp} limit for {county} County, {s.state} "
                        f"({units} unit) is not recorded", "program limits")
                elif base > lim.limit_cents:
                    add("loan_limit", "blocker", f"The loan of {R.money(base)} is over the {today.year} {lp} limit of "
                        f"{R.money(lim.limit_cents)} for {lim.county.title()} County"
                        + ("; this is a jumbo loan" if program == "conventional" else ""),
                        f"{lim.source}, recorded by {lim.verified_by}")
                    add("yes:limit", "info", f"Borrow {R.money(base - lim.limit_cents)} less to stay within the limit, "
                        "or price it as a jumbo loan", "find your yes")
                else:
                    add("loan_limit", "info", f"Within the {today.year} {lp} limit of {R.money(lim.limit_cents)}",
                        f"{lim.source}, recorded by {lim.verified_by}")
        # Ratios.
        if back is not None and income:
            if program == "conventional":
                self._dti_rule(add, back, R.CONVENTIONAL["dti_standard"], R.CONVENTIONAL["dti_max"], strong, factors,
                               src, income, housing, other, rate, term, base, pi, "conventional", needs_strong=True)
            elif program == "fha":
                self._dti_rule(add, back, R.FHA["dti_standard"], R.FHA["dti_max"], bool(factors) or (
                    reserves is not None and reserves >= 3) or (rep is not None and rep >= 680),
                    factors or ([f"{reserves} months of reserves"] if reserves is not None and reserves >= 3 else [])
                    or ([f"credit score {rep}"] if rep is not None and rep >= 680 else []),
                    src, income, housing, other, rate, term, base, pi, "FHA", needs_strong=False)
            elif program == "va":
                self._va_residual(add, prof, s, income, housing, other, back, base, src)
        # Reserves.
        need = None
        if program == "conventional":
            need = R.CONVENTIONAL["reserves"].get(occupancy, {}).get(units)
        elif program == "fha":
            need = R.FHA["reserves"].get(units)
        if need:
            if reserves is None:
                add("reserves", "needs_info", f"{need} months of reserves are required; they cannot be worked out yet", src)
            elif reserves < need:
                add("reserves", "blocker", f"{reserves} months of reserves; {need} are required", src)
                add("yes:reserves", "info", f"Show {R.money(R.cents((D(need) - reserves) * D(housing)))} more in "
                    "savings or retirement accounts", "find your yes")
            else:
                add("reserves", "info", f"{reserves} months of reserves meet the {need} required", src)
        # Waiting periods after credit events.
        for i, e in enumerate((prof.derogatory_events or []) if prof is not None else []):
            elapsed, required = R.waiting_period(program, e["kind"], date.fromisoformat(e["completed_on"]), today,
                                                 e.get("extenuating", False))
            label = e["kind"].replace("_", " ").replace("ch", "chapter ")
            if elapsed < required:
                ready = date.fromisoformat(e["completed_on"])
                months = ready.month - 1 + required
                ready = date(ready.year + months // 12, months % 12 + 1, min(ready.day, 28))
                add(f"waiting:{i}", "blocker", f"{label.capitalize()} completed {e['completed_on']}: {elapsed} months "
                    f"have passed, {required} are required", src)
                add(f"yes:waiting:{i}", "info", f"Eligible for {program} from about {ready:%B %Y}"
                    + ("" if e.get("extenuating") else "; documented extenuating circumstances may shorten the wait"),
                    "find your yes")
            else:
                add(f"waiting:{i}", "condition", f"{label.capitalize()} completed {e['completed_on']}: the "
                    f"{required}-month wait is met; the lender will want the dated papers", src)
            if program in ("fha", "va") and e["kind"].startswith("bankruptcy_ch13") and elapsed < 12:
                add(f"ch13:{i}", "exception", "A chapter 13 under a year old needs 12 months of on-time plan payments "
                    "and the court's permission", src)

    def _dti_rule(self, add, back, standard, ceiling, strong, factors, src, income, housing, other, rate, term,
                  base, pi, label, needs_strong):
        if back > ceiling:
            add("dti_limit", "blocker", f"Total debt-to-income {back}% is over the {label} maximum of {ceiling}%", src)
        elif back > standard:
            if strong:
                add("dti_limit", "condition", f"Debt-to-income {back}% is above {standard}%; supported by "
                    f"{', '.join(factors)}. Document the compensating factor(s)", src)
                return
            add("dti_limit", "exception", f"Debt-to-income {back}% is above {standard}% with no "
                f"{'strong ' if needs_strong else ''}compensating factor (720+ score or 6+ months of reserves); "
                "the automated decision is likely a refer", src)
        else:
            add("dti_limit", "info", f"Debt-to-income {back}% is within {standard}%", src)
            return
        target = standard if back <= ceiling else ceiling
        moves = R.dti_moves(income=income, housing=housing, debts=other, limit=target, rate_pct=rate,
                            term_months=term, loan=base, non_pi=housing - (pi or 0))
        for i, m in enumerate(moves):
            add(f"yes:dti:{i}", "info", f"To reach {target}%: {m}", "find your yes")

    def _va_residual(self, add, prof, s, income, housing, other, back, base, src):
        need, basis = R.va_residual_required(state=s.state, household=prof.household_size if prof else None, loan=base)
        withholding = prof.monthly_tax_withholding_cents if prof is not None else None
        sqft = prof.square_feet if prof is not None else None
        if need is None or withholding is None or sqft is None:
            missing = [n for n, v in (("household size", need), ("monthly tax withholding", withholding),
                                      ("square footage", sqft)) if v is None]
            add("residual", "needs_info", f"VA residual income needs: {', '.join(missing)}", src)
            if back > R.VA["dti_benchmark"]:
                add("dti_limit", "needs_info", f"Debt-to-income {back}% is above VA's 41% benchmark; it is allowed "
                    "only with residual income at least 20% above the requirement", src)
            return
        maintenance = sqft * R.VA["maintenance_per_sqft_cents"]
        residual = income - withholding - housing - other - maintenance
        detail = (f"{R.money(income)} income less {R.money(withholding)} taxes, {R.money(housing)} housing, "
                  f"{R.money(other)} debts and {R.money(maintenance)} maintenance and utilities = {R.money(residual)}; "
                  f"{R.money(need)} required ({basis})")
        if residual < need:
            add("residual", "blocker", f"VA residual income is short: {detail}", src)
            add("yes:residual", "info", f"Reduce monthly debts or the payment by {R.money(need - residual)}", "find your yes")
        elif back > R.VA["dti_benchmark"] and residual < R.cents(D(need) * R.VA["residual_cushion"]):
            add("residual", "exception", f"Debt-to-income {back}% is above 41% and residual income is under 120% of "
                f"the requirement; the underwriter must justify it. {detail}", src)
        else:
            add("residual", "info", f"VA residual income: {detail}", src)
            if back > R.VA["dti_benchmark"]:
                add("dti_limit", "info", f"Debt-to-income {back}% is above 41%, allowed because residual income is at "
                    "least 20% over the requirement", src)

    # -- self-checks and review --------------------------------------------------------------
    def checks(self) -> list[Check]:
        base = super().checks()

        def limits(session, now):
            from tmap.pods.intake.pod import LoanFile
            files = session.scalars(select(LoanFile).where(LoanFile.section == "consumer",
                                                           LoanFile.status == "completed",
                                                           LoanFile.loan_type.in_(("conventional", "fha")))).all()
            missing = []
            for loan in files:
                prof = self.profile(session, loan)
                props = self.registry.get("intake").properties(session, loan)
                if prof is None or not prof.county or len(props) != 1:
                    continue
                lp = "conforming" if loan.loan_type == "conventional" else "fha"
                if self._limit(session, loan, lp, props[0].state, prof.county, props[0].units or 1, now.year) is None:
                    missing.append(f"{prof.county} {props[0].state} {lp}")
            return CheckResult(not missing, f"{len(missing)} open file(s) without a current-year loan limit"
                               + (f": {', '.join(sorted(set(missing)))}" if missing else ""))

        def aged(session, now):
            from tmap.pods.underwriting.pod import Run
            cutoff = now - timedelta(days=REFRESH_DAYS)
            runs = session.scalars(select(Run).where(Run.current.is_(True), Run.ran_at < cutoff)).all()
            return [r for r in runs if self._loan(session, r.loan_file_id) is not None]

        def aged_check(session, now):
            n = len(aged(session, now))
            return CheckResult(n == 0, f"{n} consumer file(s) not re-checked in {REFRESH_DAYS} days; waiting periods "
                               "and credit report ages move with the calendar")

        def refresh(session, now):
            for r in aged(session, now):
                self.underwrite(session, self._loan(session, r.loan_file_id), reason="weekly refresh", now=now, force=True)

        return base + [Check("loan_limits_current", limits,
                             description="Every open conventional and FHA file has its county's limit for this year"),
                       Check("time_rules_current", aged_check, remedy=refresh,
                             description="Date-based rules are re-checked at least weekly")]

    def optimize(self, session: Session, now: datetime) -> list[dict]:
        out = super().optimize(session, now)
        out.append({"kind": "agency_tables", "as_of": R.TABLES_AS_OF,
                    "note": "Confirm the conventional, FHA and VA tables (MIP, funding fee, residual income, "
                            "waiting periods) against current guides" if now.month == 1 or
                    now.strftime("%Y-%m") > R.TABLES_AS_OF[:4] + "-12" else "Agency tables are current for the year"})
        return out
