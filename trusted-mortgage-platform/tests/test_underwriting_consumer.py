"""Consumer underwriting: reference files with hand-worked answers, program rules, ATR and find-your-yes."""
from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from tmap.kernel import bus, crypto, sentinel
from tmap.kernel.models import set_setting
from tmap.pods.underwriting import consumer_rules as R
from tmap.pods.underwriting.consumer_playbooks import PLAYBOOKS, TEXT

from .conftest import T0, license_consumer
from .test_pricing import SRC

CONSUMER_RULES = {"min_fico": 620, "max_ltv": 97, "loan_min": 50_000, "loan_max": 2_000_000,
                  "property_types": ["sfr", "condo", "2-4"], "occupancy": ["primary", "second_home"]}
CONSUMER_SHEET = {"base_rate": "6.5", "term_months": 360, "points": "0", "adjustments": []}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setenv("TMAP_STORAGE_DIR", str(tmp_path / "store"))


# -- pure rules ------------------------------------------------------------------------------------
def test_wage_income_uses_the_lower_of_year_to_date_and_two_year_average():
    inc = R.wage_income([{"ytd_gross": 110_000_00, "pay_date": "2026-11-30"}],
                        [{"tax_year": 2025, "wages": 115_000_00}, {"tax_year": 2024, "wages": 105_000_00}])
    # Year to date: $110,000 over 334/365*12 = 10.98 months = $10,017.47; W-2 average $9,166.67.
    assert inc.monthly == 9_166_67 and not inc.issues
    assert "$10,017.47 a month" in inc.detail[0]


def test_falling_wages_use_the_latest_year_and_are_flagged():
    inc = R.wage_income([{"ytd_gross": 100_000_00, "pay_date": "2026-11-30"}],
                        [{"tax_year": 2025, "wages": 90_000_00}, {"tax_year": 2024, "wages": 120_000_00}])
    assert inc.monthly == 7_500_00
    assert inc.issues == [("exception", "Wage income fell 25.00% from 2024 to 2025; the lender will want it "
                                        "explained and to see it has stabilised")]


def test_wage_income_is_unknown_without_two_years_of_w2s():
    inc = R.wage_income([{"ytd_gross": 50_000_00, "pay_date": "2026-06-30"}], [{"tax_year": 2025, "wages": 1}])
    assert inc.monthly is None and ("needs_info", "Only the 2025 W-2 is confirmed; two years are needed") in inc.issues


def test_self_employed_income_averages_and_checks_the_pnl_pace():
    returns = [{"tax_year": 2025, "adjusted_gross_income": 1}, {"tax_year": 2024, "adjusted_gross_income": 1}]
    biz = [{"tax_year": 2025, "net_income": 96_000_00}, {"tax_year": 2024, "net_income": 84_000_00}]
    inc = R.self_employed_income(returns, biz, [{"period_end": "2026-06-30", "net_income": 48_000_00}])
    assert inc.monthly == 7_500_00 and not [i for i in inc.issues if i[0] != "info"]
    slow = R.self_employed_income(returns, biz, [{"period_end": "2026-06-30", "net_income": 30_000_00}])
    assert slow.monthly < 6_000_00 and slow.issues[0][0] == "exception"


def test_payment_and_fee_tables():
    assert R.monthly_pi(300_000_00, D("6.5"), 360) == 1_896_20
    assert R.fha_annual_mip_pct(300_000_00, D("96.5"), 360) == D("0.55")
    assert R.fha_annual_mip_pct(300_000_00, D("90"), 360) == D("0.50")
    assert R.fha_annual_mip_pct(800_000_00, D("96.5"), 360) == D("0.75")
    assert R.fha_annual_mip_pct(300_000_00, D("85"), 180) == D("0.15")
    assert R.va_funding_fee_pct(purpose="purchase", down_pct=D(0), subsequent_use=False) == D("2.15")
    assert R.va_funding_fee_pct(purpose="purchase", down_pct=D(0), subsequent_use=True) == D("3.30")
    assert R.va_funding_fee_pct(purpose="purchase", down_pct=D(10), subsequent_use=False) == D("1.25")
    assert R.va_residual_required(state="TX", household=4, loan=300_000_00) == (1_003_00, "South, household of 4, loan $80,000 or more")
    assert R.va_residual_required(state="CA", household=7, loan=300_000_00)[0] == (1158 + 160) * 100
    assert R.max_principal(1_896_20, D("6.5"), 360) == pytest.approx(300_000_00, abs=100)


def test_ltv_limits_by_program():
    assert R.max_ltv("conventional", occupancy="primary", units=1, purpose="purchase", score=740) == 97
    assert R.max_ltv("conventional", occupancy="investment", units=2, purpose="cash_out", score=740) == 70
    assert R.max_ltv("conventional", occupancy="second_home", units=2, purpose="purchase", score=740) is None
    assert R.max_ltv("fha", occupancy="primary", units=1, purpose="purchase", score=560) == 90
    assert R.max_ltv("va", occupancy="primary", units=1, purpose="cash_out", score=None) == 90


def test_waiting_periods_count_whole_months():
    assert R.waiting_period("conventional", "bankruptcy_ch7", date(2023, 1, 15), date(2026, 12, 7), False) == (46, 48)
    assert R.waiting_period("conventional", "bankruptcy_ch7", date(2023, 1, 15), date(2026, 12, 7), True) == (46, 24)
    assert R.waiting_period("fha", "foreclosure", date(2023, 1, 15), date(2026, 12, 7), False) == (46, 36)


def test_dti_moves_name_specific_changes():
    moves = R.dti_moves(income=8_000_00, housing=3_000_00, debts=900_00, limit=D(45), rate_pct=D("6.5"),
                        term_months=360, loan=400_000_00, non_pi=500_00)
    # Allowed $3,600; over by $300.
    assert moves[0].startswith("Lower monthly debt payments by $300.00 (paying off a card balance of about $15,000.00")
    assert moves[1].startswith("Borrow ") and moves[2] == "Document $666.67 more monthly income (a co-borrower or income not yet counted)"


def test_consumer_playbooks_have_wording():
    assert set(PLAYBOOKS) | {"other"} == set(TEXT)
    assert {p.stage for p in PLAYBOOKS.values()} <= {"submission", "closing"}


# -- reference files -------------------------------------------------------------------------------
def consumer_lender(session, registry, company, product="conventional", rules=CONSUMER_RULES):
    lp = registry.get("lenders")
    lender = lp.add_lender(session, company.id, slug=f"home-{product}", name=f"Home {product}", channels=["broker"],
                           states=["TX"], actor="owner")
    program = lp.add_program(session, lender, key=f"home-{product}", name=f"{product} 30", section="consumer",
                             product_type=product)
    tier = lp.add_guideline(session, program, rules, source=SRC, actor="owner")
    lp.verify(session, "guideline", tier.id, verified_by="Owner", source=SRC, now=T0)
    s = lp.add_rate_sheet(session, program, CONSUMER_SHEET, effective_from=T0 - timedelta(days=1),
                          effective_to=T0 + timedelta(days=30), source=SRC, actor="owner")
    lp.verify(session, "rate_sheet", s.id, verified_by="Owner", source=SRC, now=T0)
    session.commit()


def consumer_file(session, registry, company, *, loan_type="conventional", amount=360_000, price=400_000,
                  employment="w2", occupancy="primary", fico=740, lender=True):
    if lender:
        consumer_lender(session, registry, company, product=loan_type)
    license_consumer(session, registry, company)
    intake = registry.get("intake")
    loan = intake.start(session, company.id, section="consumer", actor="owner",
                        borrower={"full_name": "Sam Buyer", "email": "sam@example.com", "phone": "2145550101",
                                  "credit_score_estimate": fico})
    b = intake.parties(session, loan)[0]
    intake.update_party(session, loan, b, actor="owner", tax_id="123-45-6789", date_of_birth="1985-04-02",
                        monthly_income=9_500, employment={"type": employment, "employer": "Acme", "years": 6})
    intake.add_property(session, loan, address="10 Home St", city="Dallas", state="TX", property_type="sfr", units=1,
                        occupancy=occupancy, purchase_price=price, as_is_value=price, annual_taxes=9_600,
                        annual_insurance=2_400, actor="owner")
    intake.set_request(session, loan, purpose="purchase", loan_type=loan_type, requested_amount=amount,
                       term_months=360, actor="owner")
    intake.complete(session, loan, actor="owner")
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=1))
    return loan


def confirmed(monkeypatch, registry, loan, *, credit=(740, 600_00, "2026-11-20"), liquid=80_000_00,
              stubs=({"ytd_gross": "11000000", "pay_date": "2026-11-30"},),
              w2s=({"tax_year": "2025", "wages": "11500000"}, {"tax_year": "2024", "wages": "10500000"}), extra=()):
    """Stand in for documents a person has confirmed."""
    docs, intake = registry.get("documents"), registry.get("intake")

    def facts(session, loan_id, codes=None):
        b = next(p for p in intake.parties(session, loan) if p.role == "borrower")
        out = []
        i = 0
        for code, items in (("pay_stub", stubs), ("w2", w2s)):
            for f in items:
                i += 1
                out.append({"document_id": i, "code": code, "party_id": b.id, "property_id": None, "facts": dict(f)})
        if credit is not None:
            out.append({"document_id": 99, "code": "credit_report", "party_id": b.id, "property_id": None,
                        "facts": {"middle_score": str(credit[0]), "monthly_debt_payments": str(credit[1]),
                                  "report_date": credit[2]}})
        out += [dict(x, party_id=b.id) for x in extra]
        return [r for r in out if codes is None or r["code"] in codes]

    monkeypatch.setattr(docs, "confirmed_facts", facts)
    monkeypatch.setattr(docs, "verified_figures",
                        lambda s, i: {"properties": {}, "liquid_assets": liquid, "accounts": 1 if liquid else 0})


def prepare(session, registry, company, loan, monkeypatch, *, mi=150, county="Dallas", limit=832_750, **kw):
    uw = registry.get("underwriting_consumer")
    confirmed(monkeypatch, registry, loan, **kw)
    uw.set_profile(session, loan, actor="owner", household_size=3, county=county, monthly_debts=550,
                   closing_costs=12_000, second_lien=0, mi_monthly=mi, now=T0 + timedelta(minutes=2))
    if limit:
        uw.record_limit(session, company_id=company.id, year=2026, program="conforming" if loan.loan_type != "fha"
                        else "fha", state="TX", county="Dallas County", units=1, limit=limit,
                        source="FHFA 2026 conforming loan limits", actor="owner", now=T0 + timedelta(minutes=3))
    return uw, {f.key: f for f in uw.findings(session, uw.current_run(session, loan.id).id)}


def test_reference_conventional_purchase(session, registry, company, monkeypatch):
    loan = consumer_file(session, registry, company)
    uw, by = prepare(session, registry, company, loan, monkeypatch)
    # Payment: P&I $2,275.44 on $360,000 at 6.5%, taxes $800, insurance $200, MI $150 = $3,425.44.
    assert "Housing payment $3,425.44 a month" in by["payment"].message
    # Income $9,166.67 (W-2 average, below the year-to-date pace); debts $600 from the credit report.
    assert by["dti"].message.startswith("Debt-to-income 37.37% housing, 43.91% total on $9,166.67")
    assert by["dti_limit"].severity == "info" and by["ltv"].message.startswith("Loan-to-value 90.00%")
    assert by["score"].severity == "info" and by["loan_limit"].severity == "info"
    assert by["funds_to_close"].message == "$80,000.00 confirmed covers the $52,000.00 needed to close"
    assert by["atr"].severity == "info"
    assert not [f for f in by.values() if f.severity in ("blocker", "needs_info")]
    run = uw.current_run(session, loan.id)
    assert run.lender_id is not None and run.decision == "conditions"  # documents and appraisal still to come
    conds = {c.code for c in uw.conditions(session, loan.id)}
    assert {"wage_income_docs", "credit_report", "mortgage_insurance", "voe", "appraisal"} <= conds
    assert "self_employed_income_docs" not in conds and "va_coe" not in conds


def test_high_dti_shows_the_specific_moves(session, registry, company, monkeypatch):
    loan = consumer_file(session, registry, company)
    uw, by = prepare(session, registry, company, loan, monkeypatch, credit=(700, 1_500_00, "2026-11-20"),
                     liquid=60_000_00)
    # $3,425.44 + $1,500 on $9,166.67 = 53.73%: over the 50% maximum by $342.10 ($4,925.44 - $4,583.34).
    assert by["dti_limit"].severity == "blocker" and "53.73%" in by["dti_limit"].message
    moves = [f.message for k, f in sorted(by.items()) if k.startswith("yes:dti")]
    assert moves[0].startswith("To reach 50%: Lower monthly debt payments by $342.10")
    assert uw.current_run(session, loan.id).decision == "ineligible"


def test_dti_between_45_and_50_needs_a_strong_factor(session, registry, company, monkeypatch):
    loan = consumer_file(session, registry, company)
    _, by = prepare(session, registry, company, loan, monkeypatch, credit=(700, 900_00, "2026-11-20"),
                    liquid=60_000_00)
    assert by["dti_limit"].severity == "exception" and "47.19%" in by["dti_limit"].message
    loan2 = consumer_file(session, registry, company, lender=False)
    _, by2 = prepare(session, registry, company, loan2, monkeypatch, credit=(760, 900_00, "2026-11-20"),
                     liquid=60_000_00, limit=None)
    assert by2["dti_limit"].severity == "condition" and "credit score 760" in by2["dti_limit"].message


def test_stated_figures_keep_the_file_from_ready(session, registry, company, monkeypatch):
    loan = consumer_file(session, registry, company)
    uw, by = prepare(session, registry, company, loan, monkeypatch, credit=None, stubs=(), w2s=())
    assert by["atr"].severity == "needs_info"
    for factor in ("Current or reasonably expected income or assets", "Current debts", "Credit history"):
        assert factor in by["atr"].message
    assert "estimate of 740 is used" in next(f.message for k, f in by.items() if k.startswith("credit:"))
    assert uw.current_run(session, loan.id).decision == "needs_info"


def test_missing_loan_limit_and_over_the_limit(session, registry, company, monkeypatch):
    loan = consumer_file(session, registry, company)
    uw, by = prepare(session, registry, company, loan, monkeypatch, limit=None)
    assert by["loan_limit"].severity == "needs_info" and "2026 conforming limit for Dallas County" in by["loan_limit"].message
    check = next(c for c in uw.checks() if c.name == "loan_limits_current")
    assert not check.fn(session, T0).ok
    uw.record_limit(session, company_id=company.id, year=2026, program="conforming", state="TX", county="dallas",
                    units=1, limit=350_000, source="test", actor="owner", now=T0 + timedelta(minutes=5))
    by = {f.key: f for f in uw.findings(session, uw.current_run(session, loan.id).id)}
    assert by["loan_limit"].severity == "blocker" and "jumbo" in by["loan_limit"].message
    assert by["yes:limit"].message.startswith("Borrow $10,000.00 less")
    assert check.fn(session, T0).ok


def test_fha_file_adds_mip_and_the_case_number(session, registry, company, monkeypatch):
    loan = consumer_file(session, registry, company, loan_type="fha", amount=386_000, price=400_000)
    uw, by = prepare(session, registry, company, loan, monkeypatch, mi=None, limit=600_000)
    # 96.5% LTV; upfront MIP 1.75% = $6,755 financed; annual MIP 0.55% of $386,000 = $176.92 a month.
    assert "upfront MIP 1.75% ($6,755.00) financed" in by["payment"].message
    assert "annual MIP 0.55% ($176.92 a month)" in by["payment"].message
    assert by["ltv"].severity == "info" and "96.50%" in by["ltv"].message
    assert "fha_case_number" in {c.code for c in uw.conditions(session, loan.id)}


def test_fha_is_for_the_borrowers_own_home(session, registry, company, monkeypatch):
    loan = consumer_file(session, registry, company, loan_type="fha", amount=300_000, occupancy="second_home",
                         lender=False)
    _, by = prepare(session, registry, company, loan, monkeypatch, mi=None, limit=600_000)
    assert by["occupancy"].severity == "blocker"


def test_va_residual_income(session, registry, company, monkeypatch):
    loan = consumer_file(session, registry, company, loan_type="va", amount=400_000, price=400_000, lender=False)
    set_setting(session, company.id, "consumer_qualifying_rate_pct", "6.25")  # no lender prices it: staff set a rate
    uw, by = prepare(session, registry, company, loan, monkeypatch, mi=None, limit=None)
    assert by["residual"].severity == "needs_info"
    assert "monthly tax withholding" in by["residual"].message and "square footage" in by["residual"].message
    uw.set_profile(session, loan, actor="owner", monthly_tax_withholding=1_800, square_feet=2_000,
                   now=T0 + timedelta(minutes=6))
    by = {f.key: f for f in uw.findings(session, uw.current_run(session, loan.id).id)}
    # Funding fee 2.15% of $400,000 = $8,600 financed; residual is required at $889 for a household of 3 in the South.
    assert "VA funding fee 2.15% ($8,600.00) financed" in by["payment"].message
    assert "$889.00 required (South, household of 3" in by["residual"].message
    assert "va_coe" in {c.code for c in uw.conditions(session, loan.id)}
    uw.set_profile(session, loan, actor="owner", va_exempt=True, now=T0 + timedelta(minutes=7))
    by = {f.key: f for f in uw.findings(session, uw.current_run(session, loan.id).id)}
    assert "VA funding fee: exempt" in by["payment"].message


def test_waiting_period_blocks_and_says_when(session, registry, company, monkeypatch):
    loan = consumer_file(session, registry, company, lender=False)
    uw, _ = prepare(session, registry, company, loan, monkeypatch)
    uw.set_profile(session, loan, actor="owner", now=T0 + timedelta(minutes=8),
                   derogatory_events=[{"kind": "bankruptcy_ch7", "completed_on": "2023-01-15"}])
    by = {f.key: f for f in uw.findings(session, uw.current_run(session, loan.id).id)}
    assert by["waiting:0"].severity == "blocker" and "46 months have passed, 48 are required" in by["waiting:0"].message
    assert by["yes:waiting:0"].message.startswith("Eligible for conventional from about January 2027")
    assert "credit_explanation" in {c.code for c in uw.conditions(session, loan.id)}
    with pytest.raises(ValueError):
        uw.set_profile(session, loan, actor="owner", derogatory_events=[{"kind": "eviction", "completed_on": "2020-01-01"}])


def test_portal_never_asks_the_borrower_for_the_credit_report(session, registry, company, monkeypatch):
    loan = consumer_file(session, registry, company)
    reqs = registry.get("documents").requirements(session, loan.id)
    assert "credit_report" in {r.code for r in reqs}
    portal = registry.get("portal")
    ps = type("PS", (), {"email": "sam@example.com"})()
    status = portal.status(session, ps, loan)
    assert "Tri-merge credit report" not in [i["label"].split(" - ")[0] for i in status["items"]]
    report = next(r for r in reqs if r.code == "credit_report")
    with pytest.raises(LookupError):
        portal.upload(session, ps, loan, report.id, b"x", "report.pdf")


def test_investor_pod_ignores_consumer_files(session, registry, company, monkeypatch):
    loan = consumer_file(session, registry, company)
    assert registry.get("underwriting_investor").current_run(session, loan.id).id == \
        registry.get("underwriting_consumer").current_run(session, loan.id).id  # one shared run, made by the consumer pod
    with pytest.raises(ValueError):
        registry.get("underwriting_investor").underwrite(session, loan, reason="x")
    registry.get("underwriting_investor").on_lender_condition(
        session, type("E", (), {"payload": {"loan_file_id": loan.id, "code": "appraisal", "text": "x"}})())
    assert not [c for c in registry.get("underwriting_consumer").conditions(session, loan.id) if c.origin == "lender"]


def test_weekly_refresh_re_runs_date_based_rules(session, registry, company, monkeypatch):
    loan = consumer_file(session, registry, company)
    uw, _ = prepare(session, registry, company, loan, monkeypatch)
    first = uw.current_run(session, loan.id).id
    sentinel.run_checks(session, registry, now=T0 + timedelta(days=8))
    run = uw.current_run(session, loan.id)
    assert run.id != first and run.reason == "weekly refresh"


def test_old_credit_report_is_a_condition(session, registry, company, monkeypatch):
    loan = consumer_file(session, registry, company)
    _, by = prepare(session, registry, company, loan, monkeypatch, credit=(740, 600_00, "2026-07-01"))
    f = next(f for k, f in by.items() if k.startswith("credit_age:"))
    assert f.severity == "condition" and "159 days old" in f.message
