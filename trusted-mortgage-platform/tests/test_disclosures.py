"""Disclosure timing, tolerance and Texas home equity rules, with hand-counted calendar answers."""
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import bus, crypto, sentinel
from tmap.kernel.models import Event, Task
from tmap.pods.disclosures import calendar as C
from tmap.pods.disclosures import rules as R

from .conftest import T0, license_consumer


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())


# -- calendar --------------------------------------------------------------------------------------
def test_legal_holidays_and_observed_dates():
    h = C.legal_holidays(2026)
    assert h[date(2026, 11, 26)] == "Thanksgiving Day" and h[date(2026, 6, 19)].startswith("Juneteenth")
    assert date(2026, 1, 19) in h and date(2026, 5, 25) in h and date(2026, 10, 12) in h
    # July 4, 2026 is a Saturday: closed for the company's deadlines on Friday the 3rd.
    assert not C.is_general_business_day(date(2026, 7, 3)) and not C.is_specific_business_day(date(2026, 7, 4))
    assert not C.is_specific_business_day(date(2026, 7, 3))  # waiting periods treat both days as holidays
    assert C.is_specific_business_day(date(2026, 12, 26))    # Saturdays count for waiting periods
    assert not C.is_specific_business_day(date(2026, 12, 27))  # Sundays never do


def test_loan_estimate_deadline_over_thanksgiving():
    # Application Wednesday Nov 25, 2026; Thursday is a holiday: Fri 27, Mon 30, Tue Dec 1.
    assert R.le_deadline(date(2026, 11, 25)) == date(2026, 12, 1)


def test_mailbox_rule_and_earlier_proof_of_receipt():
    assert R.received_on(date(2026, 12, 1), "email") == date(2026, 12, 4)
    assert R.received_on(date(2026, 12, 1), "email", date(2026, 12, 1)) == date(2026, 12, 1)
    assert R.received_on(date(2026, 12, 1), "in_person") == date(2026, 12, 1)
    # Over the July 4th weekend: Thu 2, (Fri 3, Sat 4, Sun 5 skipped), Mon 6, Tue 7.
    assert R.received_on(date(2026, 7, 1), "mail") == date(2026, 7, 7)


def test_earliest_closing_is_the_latest_of_every_waiting_period():
    c = R.earliest_consummation(first_le_sent=date(2026, 12, 1), last_revised_le_received=None,
                                cd_received=date(2026, 12, 17), cd_waits_again=False, tx_notice=None, tx_applies=False)
    # Seven business days after Dec 1 is Dec 9; three after Dec 17 is Mon Dec 21 (Sunday skipped).
    assert c.earliest == date(2026, 12, 21) and len(c.reasons) == 2
    # Over Christmas: received Tue Dec 22 -> Wed 23, Thu 24, (Fri 25 holiday), Sat 26.
    c = R.earliest_consummation(first_le_sent=date(2026, 12, 1), last_revised_le_received=None,
                                cd_received=date(2026, 12, 22), cd_waits_again=False, tx_notice=None, tx_applies=False)
    assert c.earliest == date(2026, 12, 26)
    c = R.earliest_consummation(first_le_sent=date(2026, 12, 1), last_revised_le_received=None, cd_received=None,
                                cd_waits_again=False, tx_notice=None, tx_applies=True)
    assert c.earliest is None and len(c.blockers) == 2


def test_texas_twelve_day_notice_can_set_the_date():
    c = R.earliest_consummation(first_le_sent=date(2026, 12, 1), last_revised_le_received=None,
                                cd_received=date(2026, 12, 10), cd_waits_again=False, tx_notice=date(2026, 12, 4),
                                tx_applies=True)
    assert c.earliest == date(2026, 12, 16)  # Dec 4 + 12 days beats Dec 14 (three days after Dec 10)


def test_changes_that_start_a_new_three_day_wait():
    assert R.cd_needs_new_wait({"apr": "6.750"}, {"apr": "6.850"}) == []
    assert R.cd_needs_new_wait({"apr": "6.750"}, {"apr": "6.900"})[0].startswith("The APR rose 0.150")
    assert R.cd_needs_new_wait({"apr": "6.750"}, {"apr": "6.950", "apr_irregular": True}) == []
    assert len(R.cd_needs_new_wait({"product": "30 Year Fixed"}, {"product": "5/1 ARM", "prepayment_penalty": True})) == 2


def fees(*rows):
    return [{"name": n, "amount_cents": a * 100, "bucket": b, **({"tx_kind": k} if k else {})} for n, a, b, k in rows]


def test_tolerance_cure():
    le = fees(("Origination", 1000, "zero", None), ("Appraisal", 500, "zero", None), ("Title", 1200, "ten_percent", None),
              ("Recording", 200, "ten_percent", None), ("Prepaid interest", 300, "none", None))
    cd = fees(("Origination", 1000, "zero", None), ("Appraisal", 550, "zero", None), ("Title", 1300, "ten_percent", None),
              ("Recording", 250, "ten_percent", None), ("Prepaid interest", 900, "none", None))
    t = R.tolerance(le, cd)
    # Zero: +$50. Ten percent: $1,550 against $1,400 x 1.10 = $1,540, so $10 over.
    assert (t.zero_excess, t.ten_excess, t.cure) == (50_00, 10_00, 60_00) and len(t.lines) == 2


def test_texas_fee_cap_leaves_out_excluded_fees():
    total, cap, names = R.texas_fee_cap(200_000_00, fees(
        ("Origination", 3000, "zero", None), ("Appraisal", 600, "zero", "appraisal"),
        ("Lender's title policy", 1500, "ten_percent", "title_insurance"), ("Survey", 400, "ten_percent", "survey"),
        ("Recording", 150, "ten_percent", None), ("Document preparation", 1000, "zero", None)))
    assert (total, cap) == (4_150_00, 4_000_00) and names == ["Origination", "Recording", "Document preparation"]


# -- the pod ---------------------------------------------------------------------------------------
def consumer_application(session, registry, company, *, purpose="purchase", cash_out=None, when=T0):
    """A consumer file that becomes a TRID application at `when` (Mon Dec 7, 2026, 9am in Texas)."""
    license_consumer(session, registry, company)
    intake = registry.get("intake")
    loan = intake.start(session, company.id, section="consumer", actor="owner", now=when,
                        borrower={"full_name": "Sam Buyer", "email": "sam@example.com", "phone": "2145550101"})
    b = intake.parties(session, loan)[0]
    intake.update_party(session, loan, b, actor="owner", tax_id="123-45-6789", monthly_income=9_500, now=when)
    intake.add_property(session, loan, address="10 Home St", state="TX", occupancy="primary", units=1,
                        purchase_price=400_000 if purpose == "purchase" else None, as_is_value=400_000,
                        owned=purpose != "purchase", actor="owner", now=when)
    assert loan.trid_application_at is None  # five of six facts: not yet an application
    intake.set_request(session, loan, purpose=purpose, loan_type="conventional", requested_amount=300_000,
                       cash_out=cash_out, actor="owner", now=when)
    session.commit()
    bus.run_cycle(session, registry, now=when + timedelta(minutes=1))
    return loan


def test_application_opens_a_loan_estimate_task_with_the_deadline(session, registry, company):
    loan = consumer_application(session, registry, company)
    assert loan.trid_application_at == T0
    task = session.scalars(select(Task).where(Task.kind == "loan_estimate_due")).one()
    assert "Thu Dec 10" in task.title
    assert registry.get("disclosures").le_due(session, loan) == date(2026, 12, 10)


def test_lender_estimate_then_closing_disclosure_clears_the_clock(session, registry, company):
    loan = consumer_application(session, registry, company)
    d = registry.get("disclosures")
    le = d.record(session, loan, kind="le", issued_by="lender", lender_name="Home Lending", method="email",
                  sent_on=date(2026, 12, 9), actor="owner", figures={"apr": "6.812", "rate_pct": "6.5"},
                  fees=fees(("Origination", 1000, "zero", None), ("Title", 1200, "ten_percent", None)), now=T0)
    assert not le.late and le.received_on == date(2026, 12, 12)
    assert session.scalars(select(Task).where(Task.kind == "loan_estimate_due")).one().done_at is not None
    assert d.can_close_on(session, loan, date(2026, 12, 18)) == ["No Closing Disclosure has been received"]
    d.record(session, loan, kind="cd", issued_by="lender", lender_name="Home Lending", method="email",
             sent_on=date(2026, 12, 14), acknowledged_on=date(2026, 12, 14), receipt_evidence="e-sign 12/14 10:02",
             actor="owner", figures={"apr": "6.812", "product": "30 Year Fixed"},
             fees=fees(("Origination", 1000, "zero", None), ("Title", 1350, "ten_percent", None)), now=T0)
    # LE Dec 9 + 7 = Thu Dec 17; CD received Dec 14 + 3 = Thu Dec 17.
    assert d.clock(session, loan).earliest == date(2026, 12, 17)
    assert d.can_close_on(session, loan, date(2026, 12, 16))[0].startswith("The earliest closing date is Thu Dec 17, 2026")
    assert d.can_close_on(session, loan, date(2026, 12, 17)) == []
    ev = session.scalars(select(Event).where(Event.type == "disclosure.clock.cleared")).all()
    assert len(ev) == 1 and ev[0].payload["earliest"] == "2026-12-17"
    t = d.tolerance(session, loan)
    assert t.ten_excess == 30_00 and t.cure == 30_00  # $1,350 against $1,200 x 1.10 = $1,320


def test_late_estimate_is_marked_and_order_rules_hold(session, registry, company):
    loan = consumer_application(session, registry, company)
    d = registry.get("disclosures")
    with pytest.raises(ValueError):
        d.record(session, loan, kind="cd", issued_by="lender", lender_name="X", method="email",
                 sent_on=date(2026, 12, 9), actor="owner")
    le = d.record(session, loan, kind="le", issued_by="lender", lender_name="X", method="mail",
                  sent_on=date(2026, 12, 11), actor="owner")
    assert le.late
    d.record(session, loan, kind="cd", issued_by="lender", lender_name="X", method="in_person",
             sent_on=date(2026, 12, 18), actor="owner")
    with pytest.raises(ValueError):
        d.record(session, loan, kind="revised_le", issued_by="lender", lender_name="X", method="email",
                 sent_on=date(2026, 12, 19), actor="owner")
    with pytest.raises(ValueError):
        d.record_changed_circumstance(session, loan, reason="rate_lock", detail="locked", learned_on=date(2026, 12, 19),
                                      actor="owner")


def test_company_disclosures_need_an_approved_template(session, registry, company):
    loan = consumer_application(session, registry, company)
    d = registry.get("disclosures")
    with pytest.raises(ValueError):
        d.record(session, loan, kind="le", issued_by="company", method="email", sent_on=date(2026, 12, 8),
                 actor="owner", template_key="loan_estimate")
    registry.get("compliance").publish_wording(session, company.id, "loan_estimate", "H-24 form text",
                                               approved_by="Counsel Name")
    le = d.record(session, loan, kind="le", issued_by="company", method="email", sent_on=date(2026, 12, 8),
                  actor="owner", template_key="loan_estimate")
    assert le.template_version == 1


def test_changed_circumstance_resets_the_baseline_only_when_on_time(session, registry, company):
    loan = consumer_application(session, registry, company)
    d = registry.get("disclosures")
    d.record(session, loan, kind="le", issued_by="lender", lender_name="X", method="email", sent_on=date(2026, 12, 8),
             actor="owner", fees=fees(("Appraisal", 500, "zero", None)))
    cc = d.record_changed_circumstance(session, loan, reason="new_information", detail="Second appraisal needed",
                                       learned_on=date(2026, 12, 10), actor="owner")
    assert cc.redisclose_by == date(2026, 12, 15)
    assert d.can_close_on(session, loan, date(2027, 1, 30))[0].startswith("No Closing Disclosure")
    revised = d.record(session, loan, kind="revised_le", issued_by="lender", lender_name="X", method="email",
                       sent_on=date(2026, 12, 14), actor="owner", changed_circumstance_id=cc.id,
                       fees=fees(("Appraisal", 500, "zero", None), ("Second appraisal", 450, "zero", None)))
    assert revised.resets_baseline and d.baseline(session, loan).id == revised.id
    d.record(session, loan, kind="cd", issued_by="lender", lender_name="X", method="email", sent_on=date(2026, 12, 21),
             actor="owner", fees=fees(("Appraisal", 500, "zero", None), ("Second appraisal", 450, "zero", None)))
    assert d.tolerance(session, loan).cure == 0
    # Revised estimate received Dec 17 needs four days before closing (Dec 22); the CD received Dec 24 needs
    # three more business days: (Fri 25 holiday) Sat 26, (Sun 27) Mon 28, Tue 29.
    assert d.clock(session, loan).earliest == date(2026, 12, 29)


def test_revised_closing_disclosure_with_a_new_product_waits_again(session, registry, company):
    loan = consumer_application(session, registry, company)
    d = registry.get("disclosures")
    d.record(session, loan, kind="le", issued_by="lender", lender_name="X", method="in_person",
             sent_on=date(2026, 12, 8), actor="owner")
    d.record(session, loan, kind="cd", issued_by="lender", lender_name="X", method="in_person",
             sent_on=date(2026, 12, 14), actor="owner", figures={"apr": "6.8", "product": "30 Year Fixed"})
    assert d.clock(session, loan).earliest == date(2026, 12, 17)
    rcd = d.record(session, loan, kind="revised_cd", issued_by="lender", lender_name="X", method="in_person",
                   sent_on=date(2026, 12, 16), actor="owner", figures={"apr": "6.8", "product": "5/1 ARM"})
    assert rcd.new_wait_reasons and d.clock(session, loan).earliest == date(2026, 12, 19)
    events = session.scalars(select(Event).where(Event.type == "disclosure.clock.cleared")).all()
    assert [e.payload["earliest"] for e in events] == ["2026-12-17", "2026-12-19"]


def test_texas_home_equity_needs_the_notice_and_respects_the_caps(session, registry, company):
    loan = consumer_application(session, registry, company, purpose="cash_out", cash_out=50_000)
    d = registry.get("disclosures")
    assert d.texas_applies(session, loan)
    d.record(session, loan, kind="le", issued_by="lender", lender_name="X", method="in_person",
             sent_on=date(2026, 12, 8), actor="owner")
    d.record(session, loan, kind="cd", issued_by="lender", lender_name="X", method="in_person",
             sent_on=date(2026, 12, 14), actor="owner", figures={"loan_amount_cents": 300_000_00},
             fees=fees(("Origination", 6000, "zero", None), ("Appraisal", 600, "zero", "appraisal")))
    assert "Texas home equity 12-day notice" in d.can_close_on(session, loan, date(2027, 1, 5))[0]
    d.record_texas_notice(session, loan, given_on=date(2026, 12, 10), method="in_person", actor="owner")
    assert d.clock(session, loan).earliest == date(2026, 12, 22)
    assert d.texas_findings(session, loan) == []  # $6,000 of counted fees equals the 2% cap; 75% of value
    # Over 80% of value: $300,000 on a $350,000 home.
    registry.get("intake").properties(session, loan)[0].as_is_value_cents = 350_000_00
    assert any("over 80%" in f for f in d.texas_findings(session, loan))


def test_self_check_escalates_an_estimate_due_tomorrow(session, registry, company):
    loan = consumer_application(session, registry, company)
    d = registry.get("disclosures")
    assert not d._le_at_risk(session, T0)
    assert d._le_at_risk(session, T0 + timedelta(days=2))[0][0].id == loan.id  # Wed Dec 9: due Thu Dec 10
    sentinel.run_checks(session, registry, now=T0 + timedelta(days=2))
    session.commit()
    assert len(session.scalars(select(Task).where(Task.kind == "loan_estimate_due")).all()) == 1  # no duplicate


def test_price_change_after_the_estimate_opens_a_task(session, registry, company, monkeypatch):
    loan = consumer_application(session, registry, company)
    d = registry.get("disclosures")
    d.record(session, loan, kind="le", issued_by="lender", lender_name="X", method="email", sent_on=date(2026, 12, 8),
             actor="owner", figures={"rate_pct": "6.5"})
    result = type("R", (), {"outcome": "pass", "rate_pct": "6.875"})()
    monkeypatch.setattr(registry.get("pricing"), "current_results", lambda s, i: [result])
    d.on_priced(session, type("E", (), {"payload": {"loan_file_id": loan.id}})())
    t = session.scalars(select(Task).where(Task.kind == "price_changed_since_le")).one()
    assert "6.875% against 6.5%" in t.title


def test_an_open_changed_circumstance_shows_before_any_closing_disclosure(session, registry, company):
    loan = consumer_application(session, registry, company)
    d = registry.get("disclosures")
    d.record_changed_circumstance(session, loan, reason="new_information", detail="Second appraisal needed",
                                  learned_on=date(2026, 12, 10), actor="owner")
    problems = d.can_close_on(session, loan, date(2027, 1, 15))
    assert any("has not been re-disclosed" in p for p in problems) and len(problems) >= 2
