from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from tmap.kernel import bus, crypto, sentinel
from tmap.kernel.models import Event
from tmap.pods.pricing import calc
from tmap.pods.pricing.pod import PricingResult, outcome_of, reference_deal_answers

from .conftest import T0, certify

SRC = "https://lender.example/guidelines.pdf"
SHEET = {"base_rate": "10.5", "term_months": 12, "interest_only": True, "points": "2",
         "adjustments": [{"fico_max": 699, "add": "0.5", "label": "Score under 700"},
                         {"properties_min": 2, "add": "0.25", "label": "Blanket loan"},
                         {"ltv_min": "80", "add": "1", "label": "High leverage"}]}
RULES = {"min_fico": 680, "max_ltv": 75, "max_ltc": 85, "max_arv_ltv": 70, "loan_min": 100_000,
         "loan_max": 2_000_000, "property_types": ["sfr", "2-4"], "occupancy": ["investment"],
         "cross_collateral_ok": True}


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())


def lender_program(session, registry, company, rules=RULES, sheet=SHEET, bps=100, slug="acme"):
    lp = registry.get("lenders")
    lender = lp.add_lender(session, company.id, slug=slug, name=slug.title(), channels=["broker"], states=["TX"],
                           actor="owner")
    program = lp.add_program(session, lender, key=f"{slug}-blanket", name="Blanket rehab", section="investor",
                             product_type="blanket")
    tier = lp.add_guideline(session, program, rules, source=SRC, actor="owner")
    lp.verify(session, "guideline", tier.id, verified_by="Owner", source=SRC, now=T0)
    if sheet is not None:
        s = lp.add_rate_sheet(session, program, sheet, effective_from=T0 - timedelta(days=1),
                              effective_to=T0 + timedelta(days=30), source=SRC, actor="owner")
        lp.verify(session, "rate_sheet", s.id, verified_by="Owner", source=SRC, now=T0)
    if bps is not None:
        c = lp.add_compensation(session, lender, channel="broker", bps=bps, effective_from=T0 - timedelta(days=1),
                                source=SRC, actor="owner", max_amount_cents=3_000_00)
        lp.verify(session, "compensation", c.id, verified_by="Owner", source=SRC, now=T0)
    session.commit()
    return lender, program, tier


def reference_file(session, registry, company, fico=720):
    """The three-property reference deal. If a web lead has already opened an empty file (the lifecycle
    rehearsal), that file is used, so the whole chain runs from the lead."""
    from tmap.pods.intake.pod import LoanFile
    intake = registry.get("intake")
    loan = session.scalars(select(LoanFile).where(LoanFile.company_id == company.id, LoanFile.lead_id.is_not(None),
                                                  LoanFile.status == "started")).first()
    if loan is not None and not intake.properties(session, loan):
        borrower = next(p for p in intake.parties(session, loan) if p.role == "borrower")
        borrower.credit_score_estimate = fico
    else:
        loan = intake.start(session, company.id, section="investor", actor="owner",
                            borrower={"full_name": "Pat Example", "email": "pat@example.com", "phone": "2145550100",
                                      "credit_score_estimate": fico})
    common = dict(state="TX", property_type="sfr", occupancy="investment", actor="owner")
    intake.add_property(session, loan, address="1 Buy St", purchase_price=180_000, as_is_value=180_000,
                        rehab_budget=40_000, after_repair_value=275_000, **common)
    intake.add_property(session, loan, address="2 Own St", owned=True, as_is_value=210_000, existing_liens=60_000,
                        rehab_budget="25000.50", after_repair_value=260_000, **common)
    intake.add_property(session, loan, address="3 Own St", owned=True, as_is_value=150_000, rehab_budget=15_000,
                        after_repair_value=205_000, **common)
    intake.set_request(session, loan, purpose="purchase", loan_type="blanket", requested_amount=400_000,
                       actor="owner")
    certify(session, registry, loan)
    return loan


def test_reference_deals_return_their_known_answers():
    assert all(ok for _, ok in reference_deal_answers())


def test_completed_reference_deal_is_priced_with_reasons(session, registry, company):
    lender_program(session, registry, company)
    loan = reference_file(session, registry, company)
    registry.get("intake").complete(session, loan, actor="owner")
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=1))
    [r] = registry.get("pricing").current_results(session, loan.id)
    by_rule = {x["rule"]: x for x in r.rules}
    assert r.outcome == "pass", r.rules
    assert by_rule["ltv"]["reason"].startswith("74.07%")
    assert by_rule["ltc"]["result"] == "pass" and by_rule["cross_collateral"]["result"] == "pass"
    # 10.5% base + 0.25% blanket = 10.75% interest-only on $400,000 = $3,583.33.
    assert r.rate_pct == "10.75" and r.monthly_payment_cents == 3_583_33
    assert r.compensation_cents == 3_000_00  # 1% of $400,000 capped at $3,000
    assert "Blanket loan: +0.25%" in r.price_notes
    ev = session.scalars(select(Event).where(Event.type == "loan.priced")).one()
    assert ev.payload["outcomes"] == {"pass": 1}


def test_failures_and_exceptions_name_the_rule(session, registry, company):
    lender_program(session, registry, company, rules={**RULES, "max_ltv": 70, "min_fico": 700})
    loan = reference_file(session, registry, company, fico=650)
    results = registry.get("pricing").price(session, loan, reason="test")
    by_rule = {x["rule"]: x for x in results[0].rules}
    assert by_rule["ltv"]["result"] == "exception"  # 74.07% against 70%: within the 5-point margin
    assert by_rule["fico"]["result"] == "fail" and "650" in by_rule["fico"]["reason"]
    assert results[0].outcome == "fail"
    assert "Score under 700: +0.5%" in results[0].price_notes


def test_missing_facts_are_unknown_never_a_pass(session, registry, company):
    lender_program(session, registry, company, rules={"min_fico": 680, "max_ltv": 75})
    loan = reference_file(session, registry, company, fico=None)
    [r] = registry.get("pricing").price(session, loan, reason="test")
    by_rule = {x["rule"]: x["result"] for x in r.rules}
    assert by_rule["fico"] == "unknown" and by_rule["loan_amount"] == "unknown"
    assert by_rule["cross_collateral"] == "unknown" and r.outcome == "needs_info"
    assert outcome_of([{"result": "pass"}, {"result": "exception"}]) == "exception"


def test_unverified_or_mismatched_programs_are_not_priced(session, registry, company):
    lp = registry.get("lenders")
    lender = lp.add_lender(session, company.id, slug="raw", name="Raw", channels=["broker"], states=["TX"],
                           actor="owner")
    program = lp.add_program(session, lender, key="raw-blanket", name="B", section="investor", product_type="blanket")
    lp.add_guideline(session, program, RULES, source=SRC, actor="owner")  # never verified
    other = lp.add_program(session, lender, key="raw-dscr", name="D", section="investor", product_type="dscr")
    lp.verify(session, "guideline", lp.add_guideline(session, other, RULES, source=SRC, actor="owner").id,
              verified_by="Owner", source=SRC, now=T0)
    loan = reference_file(session, registry, company)
    assert registry.get("pricing").price(session, loan, reason="test") == []


def test_no_rate_sheet_means_eligibility_without_a_price(session, registry, company):
    lender_program(session, registry, company, sheet=None, bps=None)
    loan = reference_file(session, registry, company)
    [r] = registry.get("pricing").price(session, loan, reason="test")
    assert r.rate_pct is None and r.monthly_payment_cents is None and r.compensation_cents is None
    assert any("no current verified rate sheet" in n for n in r.price_notes)


def test_new_rates_reprice_and_superseded_terms_are_repriced_by_the_check(session, registry, company):
    lender, program, tier = lender_program(session, registry, company)
    loan = reference_file(session, registry, company)
    registry.get("intake").complete(session, loan, actor="owner")
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=1))
    lp = registry.get("lenders")
    s = lp.add_rate_sheet(session, program, {**SHEET, "base_rate": "9.5"}, effective_from=T0,
                          effective_to=T0 + timedelta(days=60), source=SRC, actor="owner")
    lp.verify(session, "rate_sheet", s.id, verified_by="Owner", source=SRC, now=T0 + timedelta(minutes=2))
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=3))
    [r] = registry.get("pricing").current_results(session, loan.id)
    assert r.rate_pct == "9.75" and r.reason == "rates.published"
    # Sixty-one days on, both sheets have expired: the check finds the stale price and re-prices without a rate.
    later = T0 + timedelta(days=61)
    out = sentinel.run_checks(session, registry, now=later)
    session.commit()
    [r] = registry.get("pricing").current_results(session, loan.id)
    assert out["auto_corrected"] >= 1 and r.reason == "superseded terms" and r.rate_pct is None
    assert len(session.scalars(select(PricingResult).where(PricingResult.current.is_(False))).all()) == 2


def test_calc_edge_cases():
    assert calc.pct(1, 0) is None and calc.dscr(100, 0) is None and calc.monthly_payment(1200_00, Decimal(0), 12) == 100_00
    m = calc.deal_metrics(100_00, [calc.Collateral(owned=False, purchase_price=None, as_is_value=None)])
    assert m.ltv is None and "value" in m.unknown and "rate" in m.unknown
    with pytest.raises(ValueError):
        calc.monthly_payment(-1, Decimal(5), 12)
