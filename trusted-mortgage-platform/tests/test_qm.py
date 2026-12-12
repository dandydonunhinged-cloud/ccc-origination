from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from tmap.kernel.models import AuditLog
from tmap.pods.disclosures import qm

from .conftest import T0
from .test_disclosures import consumer_application

# Test figures in the shape of the yearly thresholds. They are not the published values for any year.
TH = {"pf_tier_a_min": 130_000_00, "pf_tier_b_fee": 3_900_00, "pf_tier_b_min": 78_000_00,
      "pf_tier_c_min": 26_000_00, "pf_tier_d_fee": 1_300_00, "pf_tier_d_min": 16_250_00,
      "qm_spread_first_a_min": 130_000_00, "qm_spread_first_b_min": 78_000_00, "qm_spread_sub_min": 78_000_00,
      "hoepa_pf_min": 26_000_00, "hoepa_pf_fee": 1_300_00, "conforming_limit": 830_000_00}


def fee(name, amount, kind=None, **flags):
    return {"name": name, "amount_cents": amount * 100, "bucket": "zero", **({"tx_kind": kind} if kind else {}), **flags}


def test_points_and_fees_tiers():
    assert qm.pf_limit(300_000_00, TH) == 9_000_00          # 3%
    assert qm.pf_limit(100_000_00, TH) == 3_900_00          # fixed dollar tier
    assert qm.pf_limit(50_000_00, TH) == 2_500_00           # 5%
    assert qm.pf_limit(20_000_00, TH) == 1_300_00
    assert qm.pf_limit(10_000_00, TH) == 800_00             # 8%


def test_a_plain_loan_is_a_safe_harbor_qm():
    r = qm.run(amount_cents=300_000_00, apr=D("6.9"), apor=D("6.2"), first_lien=True, thresholds=TH,
               fees=[fee("Origination", 3000), fee("Title policy", 1500, "title_insurance"),
                     fee("Appraisal", 600, "appraisal")], originator_comp_cents=3_000_00)
    assert r.points_and_fees_cents == 6_000_00 and r.pf_limit_cents == 9_000_00
    assert r.qm and r.safe_harbor and not r.hpml and not r.high_cost and r.blocks == []


def test_affiliated_title_counts_and_bona_fide_points_are_left_out_near_apor():
    fees = [fee("Title policy", 2000, "title_insurance", affiliate=True),
            fee("Discount points", 6000, "discount_points", bona_fide=True)]
    near = qm.run(amount_cents=300_000_00, apr=D("6.5"), apor=D("6.2"), first_lien=True, thresholds=TH, fees=fees,
                  undiscounted_rate=D("7.0"))
    # Two points (6,000) excluded: the rate before the discount is within 1 point of APOR.
    assert near.points_and_fees_cents == 2_000_00
    far = qm.run(amount_cents=300_000_00, apr=D("6.5"), apor=D("6.2"), first_lien=True, thresholds=TH, fees=fees,
                 undiscounted_rate=D("7.9"))
    assert far.points_and_fees_cents == 5_000_00            # only one point excluded
    none = qm.run(amount_cents=300_000_00, apr=D("6.5"), apor=D("6.2"), first_lien=True, thresholds=TH, fees=fees)
    assert none.points_and_fees_cents == 8_000_00


def test_higher_priced_and_rebuttable_presumption():
    r = qm.run(amount_cents=300_000_00, apr=D("8.0"), apor=D("6.2"), first_lien=True, thresholds=TH, fees=[])
    assert r.hpml and r.qm and not r.safe_harbor and r.blocks == []
    assert any("escrow" in f.text for f in r.findings if f.level == "require")
    jumbo = qm.run(amount_cents=900_000_00, apr=D("8.0"), apor=D("6.2"), first_lien=True, thresholds=TH, fees=[])
    assert not jumbo.hpml                                      # jumbo line is 2.5


def test_over_the_limits_blocks_when_the_company_makes_only_qm_loans():
    r = qm.run(amount_cents=300_000_00, apr=D("8.6"), apor=D("6.2"), first_lien=True, thresholds=TH,
               fees=[fee("Origination", 10_000)])
    assert not r.qm and any("over the QM limit" in b for b in r.blocks)
    assert any("above the general QM limit" in b for b in r.blocks)
    io = qm.run(amount_cents=300_000_00, apr=D("6.5"), apor=D("6.2"), first_lien=True, thresholds=TH, fees=[],
                interest_only=True, qm_only=False)
    assert not io.qm and io.blocks == [] and any(f.level == "require" for f in io.findings)


def test_high_cost_is_always_blocked():
    r = qm.run(amount_cents=300_000_00, apr=D("13.0"), apor=D("6.2"), first_lien=True, thresholds=TH, fees=[],
               qm_only=False)
    assert r.high_cost and any("High-cost" in b for b in r.blocks)
    small = qm.run(amount_cents=20_000_00, apr=D("6.5"), apor=D("6.2"), first_lien=True, thresholds=TH,
                   fees=[fee("Origination", 1400)], qm_only=False)
    assert small.high_cost                                     # over the lesser of 8% and the dollar figure


def test_missing_figures_block_and_never_guess():
    r = qm.run(amount_cents=300_000_00, apr=None, apor=None, first_lien=True, thresholds={}, fees=[])
    assert len(r.blocks) == 3 and r.qm is None


def test_disclosures_pod_runs_the_tests_and_closing_honours_them(session, registry, company):
    loan = consumer_application(session, registry, company)
    dp, cl = registry.get("disclosures"), registry.get("closing")
    for k, v in TH.items():
        dp.set_threshold(session, company.id, key=k, year=2026, amount=v / 100,
                         source="Test figures, not the published values", actor="owner")
    with pytest.raises(ValueError, match="name the source"):
        dp.set_threshold(session, company.id, key="pf_tier_a_min", year=2026, amount=1, source="x", actor="owner")
    dp.add_apor(session, company.id, effective_on=date(2026, 12, 7), product="fixed", term_years=30, rate_pct="6.2",
                source="FFIEC rate spread table", actor="owner")
    dp.add_apor(session, company.id, effective_on=date(2026, 12, 7), product="fixed", term_years=15, rate_pct="5.6",
                source="FFIEC rate spread table", actor="owner")
    dp.record(session, loan, kind="le", issued_by="lender", lender_name="Home Lending", method="email",
              sent_on=date(2026, 12, 9), actor="owner",
              figures={"apr": "8.0", "rate_pct": "7.75", "rate_set_on": "2026-12-08", "loan_amount_cents": 300_000_00},
              fees=[{"name": "Origination", "amount": "3000", "bucket": "zero"}], now=T0)
    r = dp.price_test(session, loan)
    assert r.apor == D("6.2") and r.spread == D("1.8") and r.hpml
    assert any("originator compensation" in b for b in r.blocks)
    dp.record(session, loan, kind="cd", issued_by="lender", lender_name="Home Lending", method="email",
              sent_on=date(2026, 12, 14), acknowledged_on=date(2026, 12, 14), receipt_evidence="e-sign", actor="owner",
              figures={"apr": "8.0", "rate_set_on": "2026-12-08", "loan_amount_cents": 300_000_00,
                       "originator_comp_cents": 0},
              fees=[{"name": "Origination", "amount": "3000", "bucket": "zero"}], now=T0)
    r = dp.price_test(session, loan)
    assert r.blocks == [] and r.hpml and r.qm and not r.safe_harbor
    # HPML adds two closing items.
    from types import SimpleNamespace
    cl.on_ctc(session, SimpleNamespace(payload={"loan_file_id": loan.id, "lender_id": None}, company_id=company.id))
    codes = {i.code for i in cl.items(session, loan.id)}
    assert {"hpml_escrow", "hpml_appraisal"} <= codes
    # A CD that pushes the loan into high-cost blocks the closing date.
    dp.record(session, loan, kind="revised_cd", issued_by="lender", lender_name="Home Lending", method="email",
              sent_on=date(2026, 12, 15), acknowledged_on=date(2026, 12, 15), receipt_evidence="e-sign",
              actor="owner", figures={"apr": "13.5", "rate_set_on": "2026-12-08", "loan_amount_cents": 300_000_00,
                                      "originator_comp_cents": 0},
              fees=[{"name": "Origination", "amount": "3000", "bucket": "zero"}], now=T0)
    problems = cl.date_problems(session, loan, date(2026, 12, 28), "title_office")
    assert any("High-cost" in p for p in problems)


def test_apor_entry_refuses_bad_rates_and_duplicates_and_can_be_corrected(session, registry, company):
    dp = registry.get("disclosures")
    args = dict(effective_on=date(2026, 12, 7), product="fixed", term_years=30, source="FFIEC table 2026-12-07",
                actor="owner")
    for bad in ("NaN", "Infinity", "abc", "0", "25", "6.12345", ""):
        with pytest.raises(ValueError):
            dp.add_apor(session, company.id, rate_pct=bad, **args)
    with pytest.raises(ValueError, match="whole number"):
        dp.add_apor(session, company.id, rate_pct="6.2", **{**args, "term_years": "thirty"})
    row = dp.add_apor(session, company.id, rate_pct="6.2000", **args)
    assert row.rate_pct == "6.2"
    with pytest.raises(ValueError, match="already recorded"):
        dp.add_apor(session, company.id, rate_pct="6.3", **args)
    with pytest.raises(ValueError, match="already recorded"):
        dp.correct_apor(session, row, rate_pct="6.2", source="FFIEC table 2026-12-07", actor="owner")
    dp.correct_apor(session, row, rate_pct="6.25", source="FFIEC table 2026-12-07, re-read", actor="owner")
    assert row.rate_pct == "6.25"
    log = session.scalars(select(AuditLog).where(AuditLog.entity == "apor", AuditLog.action == "correct")).one()
    assert log.before == {"rate": "6.2"} and log.after == {"rate": "6.25"}
