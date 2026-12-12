"""Pricing pod: for a completed loan file, every usable guideline tier gets pass, fail, exception or
needs-info on each rule, with the reason in words, and a rate, payment and compensation estimate
when a usable rate sheet exists.

Rules decide. Nothing here guesses: a figure the file does not have is "unknown", and a tier with
any unknown cannot pass. "exception" means it fails by a narrow margin a person might ask the
lender to waive; the system never treats it as a pass.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Task, audit
from tmap.kernel.pod import Check, CheckResult, Pod
from tmap.pods.pricing import calc
from tmap.pods.pricing.calc import Collateral, D

# How far outside a limit still counts as an exception worth asking about.
EXCEPTION_MARGIN = {"ltv": D(5), "ltc": D(5), "arv_ltv": D(5), "fico": 20, "dscr": D("0.05")}
DEFAULT_TERM = 360


# -- rate sheets ----------------------------------------------------------------------------
class Adjustment(BaseModel):
    """A price change that applies when every stated condition holds."""
    model_config = ConfigDict(extra="forbid")
    fico_min: int | None = None
    fico_max: int | None = None
    ltv_min: Decimal | None = None
    ltv_max: Decimal | None = None
    dscr_min: Decimal | None = None
    dscr_max: Decimal | None = None
    loan_min: int | None = None  # whole dollars
    loan_max: int | None = None
    property_types: list[str] | None = None
    properties_min: int | None = None
    add: Decimal = Field(ge=-5, le=5)  # rate change, in percent
    label: str = Field(max_length=120)


class SheetTerms(BaseModel):
    """The structured terms a rate sheet must carry before pricing reads it."""
    model_config = ConfigDict(extra="allow")  # the sheet as published may carry more
    base_rate: Decimal = Field(gt=0, le=30)
    term_months: int = Field(default=DEFAULT_TERM, ge=1, le=480)
    interest_only: bool = False
    points: Decimal = Field(default=D(0), ge=0, le=10)
    adjustments: list[Adjustment] = []


def _applies(a: Adjustment, fico: int | None, m: calc.DealMetrics, types: set[str], n: int) -> bool | None:
    """True or False, or None when the file lacks a figure the condition needs."""
    tests = []
    if a.fico_min is not None or a.fico_max is not None:
        if fico is None:
            return None
        tests += [a.fico_min is None or fico >= a.fico_min, a.fico_max is None or fico <= a.fico_max]
    if a.ltv_min is not None or a.ltv_max is not None:
        if m.ltv is None:
            return None
        tests += [a.ltv_min is None or m.ltv >= a.ltv_min, a.ltv_max is None or m.ltv <= a.ltv_max]
    if a.dscr_min is not None or a.dscr_max is not None:
        if m.dscr is None:
            return None
        tests += [a.dscr_min is None or m.dscr >= a.dscr_min, a.dscr_max is None or m.dscr <= a.dscr_max]
    dollars = m.loan // 100
    tests += [a.loan_min is None or dollars >= a.loan_min, a.loan_max is None or dollars <= a.loan_max]
    if a.property_types is not None:
        tests.append(types <= set(a.property_types))
    if a.properties_min is not None:
        tests.append(n >= a.properties_min)
    return all(tests)


# -- results --------------------------------------------------------------------------------
class PricingResult(Base):
    __tablename__ = "pricing_results"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    run_id: Mapped[str] = mapped_column(String(40), index=True)
    current: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    lender_id: Mapped[int] = mapped_column(Integer)
    program_id: Mapped[int] = mapped_column(Integer)
    tier_id: Mapped[int] = mapped_column(Integer)
    tier_version: Mapped[int] = mapped_column(Integer)
    rate_sheet_id: Mapped[int | None] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(String(12))  # pass | exception | needs_info | fail
    rules: Mapped[Any] = mapped_column(JSON)  # [{"rule", "result", "reason"}]
    metrics: Mapped[Any] = mapped_column(JSON)
    rate_pct: Mapped[str | None] = mapped_column(String(12))
    monthly_payment_cents: Mapped[int | None] = mapped_column(Integer)
    compensation_cents: Mapped[int | None] = mapped_column(Integer)
    price_notes: Mapped[Any] = mapped_column(JSON, default=list)
    priced_at: Mapped[datetime] = mapped_column(UTCDateTime)
    reason: Mapped[str] = mapped_column(String(60))  # why this run happened


OUTCOME_ORDER = {"pass": 0, "exception": 1, "needs_info": 2, "fail": 3}


def _rule(rule: str, result: str, reason: str) -> dict:
    return {"rule": rule, "result": result, "reason": reason}


def _limit(rule: str, actual, limit, *, at_most: bool, unit: str, margin) -> dict:
    if limit is None:
        return _rule(rule, "unknown", f"the guideline does not state a {rule.replace('_', ' ')} limit")
    if actual is None:
        return _rule(rule, "unknown", f"the file does not have what {rule.replace('_', ' ')} needs")
    ok = actual <= limit if at_most else actual >= limit
    word = "at most" if at_most else "at least"
    if ok:
        return _rule(rule, "pass", f"{actual}{unit} is within the limit ({word} {limit}{unit})")
    gap = (actual - limit) if at_most else (limit - actual)
    if margin is not None and gap <= margin:
        return _rule(rule, "exception", f"{actual}{unit} misses the limit ({word} {limit}{unit}) by {gap}{unit}")
    return _rule(rule, "fail", f"{actual}{unit} is outside the limit ({word} {limit}{unit})")


def evaluate_tier(rules: dict, lender_states: list[str], *, section: str, loan_type: str | None,
                  fico: int | None, props: list, m: calc.DealMetrics, multi_ok_needed: bool,
                  liquid_assets: int | None = None, cash_to_close: int | None = None) -> list[dict]:
    """Every rule the tier states, checked against the file. Pure: no database."""
    out: list[dict] = []
    states = rules.get("states") or lender_states or []
    prop_states = {p.state for p in props}
    if not states:
        out.append(_rule("states", "unknown", "the lender's states are not recorded"))
    elif None in prop_states:
        out.append(_rule("states", "unknown", "a property has no state"))
    else:
        outside = sorted(prop_states - set(states))
        out.append(_rule("states", "fail" if outside else "pass",
                         f"not lending in {', '.join(outside)}" if outside else "every property is in a lending state"))
    out.append(_limit("fico", fico, rules.get("min_fico"), at_most=False, unit="", margin=EXCEPTION_MARGIN["fico"]))
    if loan_type in ("fix_flip", "bridge", "blanket") or rules.get("max_ltc") is not None:
        out.append(_limit("ltc", m.ltc, _d(rules.get("max_ltc")), at_most=True, unit="%", margin=EXCEPTION_MARGIN["ltc"]))
    if rules.get("max_arv_ltv") is not None:
        out.append(_limit("arv_ltv", m.arv_ltv, _d(rules.get("max_arv_ltv")), at_most=True, unit="%",
                          margin=EXCEPTION_MARGIN["arv_ltv"]))
    out.append(_limit("ltv", m.ltv, _d(rules.get("max_ltv")), at_most=True, unit="%", margin=EXCEPTION_MARGIN["ltv"]))
    if loan_type in ("dscr", "foreign_national", "multifamily", "mixed_use", "small_balance_commercial") \
            or rules.get("min_dscr") is not None:
        out.append(_limit("dscr", m.dscr, _d(rules.get("min_dscr")), at_most=False, unit="",
                          margin=EXCEPTION_MARGIN["dscr"]))
    dollars = m.loan // 100
    if rules.get("loan_min") is not None or rules.get("loan_max") is not None:
        lo, hi = rules.get("loan_min"), rules.get("loan_max")
        ok = (lo is None or dollars >= lo) and (hi is None or dollars <= hi)
        out.append(_rule("loan_amount", "pass" if ok else "fail",
                         f"${dollars:,} is {'inside' if ok else 'outside'} the range "
                         f"${lo or 0:,} to {'$' + format(hi, ',') if hi is not None else 'no stated maximum'}"))
    else:
        out.append(_rule("loan_amount", "unknown", "the guideline does not state loan limits"))
    if rules.get("property_types") is not None:
        types = {p.property_type for p in props}
        bad = sorted(t or "not given" for t in types - set(rules["property_types"]))
        out.append(_rule("property_type", "unknown" if None in types else ("fail" if bad else "pass"),
                         f"not allowed: {', '.join(bad)}" if bad else "every property type is allowed"))
    if rules.get("occupancy") is not None:
        occ = {p.occupancy for p in props}
        bad = sorted(o or "not given" for o in occ - set(rules["occupancy"]))
        out.append(_rule("occupancy", "unknown" if None in occ else ("fail" if bad else "pass"),
                         f"not allowed: {', '.join(bad)}" if bad else "occupancy is allowed"))
    if rules.get("min_units") is not None or rules.get("max_units") is not None:
        units = [p.units for p in props]
        if None in units:
            out.append(_rule("units", "unknown", "a property has no unit count"))
        else:
            lo, hi = rules.get("min_units") or 1, rules.get("max_units")
            bad = [u for u in units if u < lo or (hi is not None and u > hi)]
            out.append(_rule("units", "fail" if bad else "pass",
                             f"unit counts {bad} are outside {lo} to {hi or 'any'}" if bad else "unit counts are allowed"))
    if multi_ok_needed:
        ok = rules.get("cross_collateral_ok")
        out.append(_rule("cross_collateral", "unknown" if ok is None else ("pass" if ok else "fail"),
                         "the guideline does not say whether several properties may secure one loan" if ok is None
                         else ("several properties may secure one loan" if ok else "one property per loan only")))
    if rules.get("reserves_months"):
        need = D(str(rules["reserves_months"]))
        if liquid_assets is None:
            out.append(_rule("reserves", "unknown",
                             f"{need} months of reserves are required; no bank statement is confirmed yet"))
        elif not m.monthly_pitia:
            out.append(_rule("reserves", "unknown", "the monthly payment is not known yet, so reserves cannot be counted"))
        else:
            left = liquid_assets - (cash_to_close or 0)
            have = calc.reserves_months(max(left, 0), m.monthly_pitia)
            basis = (f"${liquid_assets / 100:,.2f} confirmed, less ${(cash_to_close or 0) / 100:,.2f} needed to close "
                     "(before closing costs)")
            out.append(_rule("reserves", "pass" if have >= need else "fail",
                             f"{have} months after closing ({basis}); {need} required"))
    return out


class _Verified:
    """A property with confirmed document figures laid over what the application stated."""
    def __init__(self, prop, overrides: dict):
        self._prop, self._over = prop, {f"{k}_cents": v for k, v in overrides.items()}

    def __getattr__(self, name):
        if name in self._over:
            return self._over[name]
        return getattr(self._prop, name)


def _with_verified(prop, overrides: dict):
    return _Verified(prop, overrides) if overrides else prop


def _d(v) -> Decimal | None:
    return None if v is None else D(str(v))


def outcome_of(rules: list[dict]) -> str:
    results = {r["result"] for r in rules}
    if "fail" in results:
        return "fail"
    if "unknown" in results:
        return "needs_info"
    if "exception" in results:
        return "exception"
    return "pass"


class PricingPod(Pod):
    name = "pricing"
    emits = frozenset({"loan.priced"})

    def consumes(self):
        return {"loan.application.completed": self.on_completed,
                "document.fact.verified": self.on_fact_verified,
                "lenders.guideline.changed": self.on_market_changed,
                "rates.published": self.on_market_changed}

    def on_completed(self, session: Session, event) -> None:
        loan = self._loan(session, event.payload["loan_file_id"])
        if loan is not None and loan.status == "completed":
            self.price(session, loan, reason="application completed")

    def on_market_changed(self, session: Session, event) -> None:
        """New guidelines or rates: re-price every file that is currently priced in this company."""
        ids = set(session.scalars(select(PricingResult.loan_file_id).where(
            PricingResult.company_id == event.company_id, PricingResult.current.is_(True))))
        for loan_id in sorted(ids):
            loan = self._loan(session, loan_id)
            if loan is not None and loan.status == "completed":
                self.price(session, loan, reason=event.type)

    def _loan(self, session: Session, loan_id: int):
        from tmap.pods.intake.pod import LoanFile
        return session.get(LoanFile, loan_id)

    # -- the calculation ----------------------------------------------------------------
    PRICED_FACTS = frozenset({"bank_statement"})

    def on_fact_verified(self, session: Session, event) -> None:
        """Re-price once a document that can change the answer has every fact decided."""
        from tmap.pods.documents.rules import PROPERTY_TARGETS
        p = event.payload
        if p.get("code") not in self.PRICED_FACTS and (p.get("code"), p.get("fact")) not in PROPERTY_TARGETS:
            return
        documents = self.registry.get("documents")
        if any(f.status == "proposed" for f in documents.facts(session, p["document_id"])):
            return  # wait for the rest of this document
        loan = self._loan(session, p["loan_file_id"])
        if loan is not None and loan.status == "completed":
            self.price(session, loan, reason="document facts confirmed")

    def _verified(self, session: Session, loan) -> dict:
        try:
            documents = self.registry.get("documents")
        except KeyError:
            return {"properties": {}, "liquid_assets": None, "accounts": 0}
        return documents.verified_figures(session, loan.id)

    def price(self, session: Session, loan, *, reason: str, now: datetime | None = None) -> list[PricingResult]:
        from tmap.pods.lenders.pod import Compensation, RateSheet, is_usable
        intake, lenders = self.registry.get("intake"), self.registry.get("lenders")
        now = now or utcnow()
        props = intake.properties(session, loan)
        parties = intake.parties(session, loan)
        verified = self._verified(session, loan)
        props = [_with_verified(p, verified["properties"].get(p.id, {})) for p in props]
        scores = [p.credit_score_estimate for p in parties if p.role in ("borrower", "co_borrower", "guarantor")]
        fico = None if not scores or None in scores else min(scores)  # the weakest score qualifies the loan
        collateral = [Collateral(owned=p.owned, purchase_price=p.purchase_price_cents, as_is_value=p.as_is_value_cents,
                                 rehab_budget=p.rehab_budget_cents, after_repair_value=p.after_repair_value_cents,
                                 existing_liens=p.existing_liens_cents, monthly_rent=p.monthly_rent_cents,
                                 annual_taxes=p.annual_taxes_cents, annual_insurance=p.annual_insurance_cents,
                                 monthly_hoa=p.monthly_hoa_cents) for p in props]
        types = {p.property_type for p in props if p.property_type}
        used = sorted({f for v in verified["properties"].values() for f in v})
        uses = sum((p.purchase_price_cents or 0) for p in props if not p.owned) + \
            sum((p.rehab_budget_cents or 0) + (p.existing_liens_cents or 0) for p in props)
        cash_to_close = max(0, uses - (loan.requested_amount_cents or 0))
        run_id = f"{loan.id}-{now.strftime('%Y%m%d%H%M%S%f')}"
        session.execute(update(PricingResult).where(PricingResult.loan_file_id == loan.id,
                                                    PricingResult.current.is_(True)).values(current=False))
        results = []
        for lender, program, tier in lenders.usable_tiers(session, loan.company_id, now=now, section=loan.section):
            if loan.loan_type and program.product_type != loan.loan_type:
                continue
            sheets = [s for s in session.scalars(select(RateSheet).where(RateSheet.program_id == program.id,
                                                                         RateSheet.status == "verified"))
                      if is_usable(s, now)]
            sheet = max(sheets, key=lambda s: s.effective_from) if sheets else None
            terms, notes, rate = None, [], None
            if sheet is not None:
                try:
                    terms = SheetTerms.model_validate(sheet.data)
                except ValueError:
                    notes.append("the rate sheet is not in the structured form pricing reads")
            else:
                notes.append("no current verified rate sheet: eligibility only, no price")
            term = loan.term_months or (terms.term_months if terms else None)
            m = calc.deal_metrics(loan.requested_amount_cents or 0, collateral,
                                  rate_pct=terms.base_rate if terms else None, term_months=term,
                                  interest_only=terms.interest_only if terms else False)
            if terms is not None:
                rate = terms.base_rate
                for a in terms.adjustments:
                    hit = _applies(a, fico, m, types, len(props))
                    if hit is None:
                        notes.append(f"could not tell whether '{a.label}' applies")
                    elif hit:
                        rate += a.add
                        notes.append(f"{a.label}: {'+' if a.add >= 0 else ''}{a.add}%")
                m = calc.deal_metrics(m.loan, collateral, rate_pct=rate, term_months=term,
                                      interest_only=terms.interest_only)
            rules = evaluate_tier(tier.rules, lender.states or [], section=loan.section, loan_type=loan.loan_type,
                                  fico=fico, props=props, m=m, multi_ok_needed=len(props) > 1,
                                  liquid_assets=verified["liquid_assets"], cash_to_close=cash_to_close)
            if used:
                notes.append("uses figures confirmed from documents: " + ", ".join(f.replace("_", " ") for f in used))
            comp = self._compensation(session, lender.id, lender.channels, m.loan, now, Compensation, is_usable)
            r = PricingResult(company_id=loan.company_id, loan_file_id=loan.id, run_id=run_id, lender_id=lender.id,
                              program_id=program.id, tier_id=tier.id, tier_version=tier.version,
                              rate_sheet_id=sheet.id if terms else None, outcome=outcome_of(rules), rules=rules,
                              metrics=_jsonable(asdict(m)), rate_pct=str(rate) if rate is not None else None,
                              monthly_payment_cents=m.monthly_pi if rate is not None else None,
                              compensation_cents=comp, price_notes=notes, priced_at=now, reason=reason[:60])
            session.add(r)
            results.append(r)
        session.flush()
        audit(session, company_id=loan.company_id, actor="pricing", entity="loan_file", entity_id=loan.id,
              action="price", after={"run_id": run_id, "reason": reason, "results": len(results),
                                     "passing": sum(r.outcome == "pass" for r in results)})
        self.emit(session, "loan.priced", {"loan_file_id": loan.id, "run_id": run_id, "results": len(results),
                                           "outcomes": _count(results)}, loan.company_id)
        return sorted(results, key=lambda r: (OUTCOME_ORDER[r.outcome], D(r.rate_pct) if r.rate_pct else D(99)))

    def _compensation(self, session, lender_id, channels, loan_cents, now, Compensation, is_usable) -> int | None:
        rows = [c for c in session.scalars(select(Compensation).where(Compensation.lender_id == lender_id,
                                                                      Compensation.status == "verified"))
                if is_usable(c, now) and c.effective_from <= now]
        broker = [c for c in rows if c.channel == "broker"] or rows
        if not broker:
            return None
        c = max(broker, key=lambda c: c.effective_from)
        amount = loan_cents * c.bps // 10_000
        if c.min_amount_cents is not None:
            amount = max(amount, c.min_amount_cents)
        if c.max_amount_cents is not None:
            amount = min(amount, c.max_amount_cents)
        return amount

    def current_results(self, session: Session, loan_id: int) -> list[PricingResult]:
        rows = session.scalars(select(PricingResult).where(PricingResult.loan_file_id == loan_id,
                                                           PricingResult.current.is_(True))).all()
        return sorted(rows, key=lambda r: (OUTCOME_ORDER[r.outcome], D(r.rate_pct) if r.rate_pct else D(99)))

    # -- self-checks ----------------------------------------------------------------------
    def _stale(self, session: Session, now: datetime) -> list[int]:
        """Files whose current price uses a rate sheet or guideline that is no longer usable."""
        from tmap.pods.lenders.pod import GuidelineTier, RateSheet, is_usable
        stale = set()
        for r in session.scalars(select(PricingResult).where(PricingResult.current.is_(True))):
            sheet = session.get(RateSheet, r.rate_sheet_id) if r.rate_sheet_id else None
            tier = session.get(GuidelineTier, r.tier_id)
            if (sheet is not None and not is_usable(sheet, now)) or tier is None or not is_usable(tier, now) \
                    or tier.version != r.tier_version:
                stale.add(r.loan_file_id)
        return sorted(stale)

    def checks(self) -> list[Check]:
        def reference(session, now):
            changed = [name for name, ok in reference_deal_answers() if not ok]
            return CheckResult(not changed, f"reference deals with changed answers: {', '.join(changed) or 'none'}")

        def stale(session, now):
            n = len(self._stale(session, now))
            return CheckResult(n == 0, f"{n} loan file(s) priced on a rate sheet or guideline no longer in force")

        def reprice(session, now):
            for loan_id in self._stale(session, now):
                loan = self._loan(session, loan_id)
                if loan is not None:
                    self.price(session, loan, reason="superseded terms", now=now)

        return [
            # No remedy: a changed reference answer means the calculator changed; a person must look.
            Check("reference_deals", reference, description="Every reference deal returns its known answer"),
            Check("priced_on_superseded_terms", stale, remedy=reprice,
                  description="No loan is priced on a rate sheet or guideline that is no longer in force"),
        ]

    def optimize(self, session: Session, now: datetime) -> list[dict]:
        rows = session.scalars(select(PricingResult).where(PricingResult.current.is_(True),
                                                           PricingResult.priced_at >= now - timedelta(days=28))).all()
        unknown: dict[str, int] = {}
        for r in rows:
            for rule in r.rules:
                if rule["result"] == "unknown":
                    unknown[rule["rule"]] = unknown.get(rule["rule"], 0) + 1
        return [{"kind": "rules_most_often_unknown", "window_days": 28,
                 "rows": sorted(unknown.items(), key=lambda kv: -kv[1])},
                {"kind": "estimate_vs_actual", "status": "waiting for the submission pod to record lender terms"}]


def _count(results) -> dict:
    out: dict[str, int] = {}
    for r in results:
        out[r.outcome] = out.get(r.outcome, 0) + 1
    return out


def _jsonable(d: dict) -> dict:
    return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in d.items()}


# -- reference deals: fixed inputs with answers worked out by hand -----------------------------
def reference_deal_answers() -> list[tuple[str, bool]]:
    out = []
    # 30-year fixed, $300,000 at 6.5%: $1,896.20 a month.
    out.append(("30yr_payment", calc.monthly_payment(300_000_00, D("6.5"), 360) == 1_896_20))
    # Interest-only $400,000 at 11%: $3,666.67 a month.
    out.append(("interest_only_payment", calc.monthly_payment(400_000_00, D("11"), 12, True) == 3_666_67))
    # DSCR rental: $200,000 loan at 7.5%/30yr ($1,398.43) + $3,600 taxes + $1,200 insurance = $1,798.43;
    # $2,100 rent -> DSCR 1.17.
    m = calc.deal_metrics(200_000_00, [Collateral(owned=True, as_is_value=280_000_00, monthly_rent=2_100_00,
                                                  annual_taxes=3_600_00, annual_insurance=1_200_00)],
                          rate_pct=D("7.5"), term_months=360)
    out.append(("dscr_rental", (m.monthly_pi, m.monthly_pitia, m.dscr, m.ltv) ==
                (1_398_43, 1_798_43, D("1.17"), D("71.43"))))
    # Three-property blanket (one bought at $180,000 + $40,000 rehab, two owned at $210,000 and $150,000 with
    # $25,000.50 and $15,000 rehab), $400,000 loan: value $540,000 -> LTV 74.07%; cost $620,000.50 -> LTC 64.52%;
    # ARV $740,000 -> 54.05%.
    m = calc.deal_metrics(400_000_00, [
        Collateral(owned=False, purchase_price=180_000_00, as_is_value=180_000_00, rehab_budget=40_000_00,
                   after_repair_value=275_000_00),
        Collateral(owned=True, as_is_value=210_000_00, rehab_budget=25_000_50, after_repair_value=260_000_00),
        Collateral(owned=True, as_is_value=150_000_00, rehab_budget=15_000_00, after_repair_value=205_000_00)])
    out.append(("three_property_blanket", (m.value, m.cost, m.ltv, m.ltc, m.arv_ltv) ==
                (540_000_00, 620_000_50, D("74.07"), D("64.52"), D("54.05"))))
    # Purchase LTV uses the lower of price and value: $200,000 price, $190,000 appraisal, $150,000 loan -> 78.95%.
    m = calc.deal_metrics(150_000_00, [Collateral(owned=False, purchase_price=200_000_00, as_is_value=190_000_00)])
    out.append(("lower_of_price_and_value", m.ltv == D("78.95")))
    return out
