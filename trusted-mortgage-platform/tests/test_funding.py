from datetime import date, timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import bus, crypto, sentinel
from tmap.kernel.models import Event, Task

from .conftest import T0
from .test_closing import close_ready, ctc_file

ROUTING, ACCOUNT = "111000025", "123456789"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setenv("TMAP_STORAGE_DIR", str(tmp_path / "store"))


def closed_loan(session, registry, company):
    """The three-property investor deal, cleared to close on day 2 and closed on day 5 (Sat 2026-12-12)."""
    loan = ctc_file(session, registry, company)
    cl = registry.get("closing")
    now = T0 + timedelta(days=3)
    close_ready(session, registry, loan, now)
    cl.schedule(session, loan, day=date(2026, 12, 12), location="title_office", actor="owner", now=now)
    cl.close(session, loan, closed_on=date(2026, 12, 12), actor="owner", now=T0 + timedelta(days=5))
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(days=5))
    return loan


def investor(session, registry, company, channels=("correspondent",)):
    return registry.get("lenders").add_lender(session, company.id, slug="buyer-bank", name="Buyer Bank",
                                              channels=list(channels), states=["TX"], actor="owner")


def line(session, registry, company, limit="5000000"):
    return registry.get("funding").add_line(session, company.id, name="First Warehouse", limit=limit,
                                            advance_rate_pct="98", rate_pct="7.2", dwell_limit_days=30, actor="owner")


def test_a_closed_loan_opens_funding_with_its_approved_terms(session, registry, company):
    loan = closed_loan(session, registry, company)
    f = registry.get("funding").get(session, loan.id)
    assert f.status == "awaiting" and f.amount_cents == 400_000_00 and f.rate_pct == "10.875"
    assert f.closed_on == f.disburse_on_or_after == date(2026, 12, 12)
    assert f.channel in ("brokered", "own_name")


def test_brokered_funding_needs_the_lenders_confirmation(session, registry, company):
    loan = closed_loan(session, registry, company)
    fp = registry.get("funding")
    fp.set_channel(session, loan, channel="brokered", actor="owner")
    with pytest.raises(ValueError, match="confirmation"):
        fp.fund(session, loan, funded_on=date(2026, 12, 14), actor="owner")
    with pytest.raises(ValueError, match="before it closes"):
        fp.fund(session, loan, funded_on=date(2026, 12, 11), actor="owner", confirmation="F-1")
    fp.fund(session, loan, funded_on=date(2026, 12, 14), actor="owner", confirmation="F-1",
            now=T0 + timedelta(days=7))
    session.commit()
    ev = session.scalars(select(Event).where(Event.type == "loan.funded")).one()
    assert ev.payload["channel"] == "brokered" and ev.payload["amount_cents"] == 400_000_00
    with pytest.raises(ValueError, match="already funded"):
        fp.fund(session, loan, funded_on=date(2026, 12, 14), actor="owner", confirmation="F-1")


def test_nothing_funds_before_the_right_to_cancel_ends(session, registry, company):
    loan = closed_loan(session, registry, company)
    fp = registry.get("funding")
    f = fp.get(session, loan.id)
    # As a consumer refinance closed Friday 2027-01-08 would arrive from closing.
    f.closed_on, f.disburse_on_or_after = date(2027, 1, 8), date(2027, 1, 13)
    fp.set_channel(session, loan, channel="brokered", actor="owner")
    with pytest.raises(ValueError, match="right to cancel has not ended.*2027-01-13"):
        fp.fund(session, loan, funded_on=date(2027, 1, 12), actor="owner", confirmation="F-9")
    fp.rescind(session, loan, actor="processor", note="Signed notice of cancellation delivered to title 2027-01-11")
    assert f.status == "rescinded"
    assert session.scalars(select(Task).where(Task.kind == "rescission")).one()


def test_rescission_is_refused_when_there_is_no_right_to_cancel(session, registry, company):
    loan = closed_loan(session, registry, company)
    with pytest.raises(ValueError, match="no right to cancel"):
        registry.get("funding").rescind(session, loan, actor="owner", note="x")


def test_own_name_funding_needs_a_commitment_a_line_and_the_verified_wire(session, registry, company):
    loan = closed_loan(session, registry, company)
    fp = registry.get("funding")
    fp.set_channel(session, loan, channel="own_name", actor="owner")
    small = line(session, registry, company, limit="300000")
    problems = fp.funding_problems(session, loan, on=date(2026, 12, 14), line_id=small.id)
    assert any("investor commitment" in p for p in problems)
    assert any("Enter the wire details" in p for p in problems)
    broker_only = registry.get("lenders").add_lender(session, company.id, slug="broker-only", name="Broker Only",
                                                     channels=["broker"], states=["TX"], actor="owner")
    with pytest.raises(ValueError, match="not set up to buy"):
        fp.add_commitment(session, loan, investor_id=broker_only.id, number="C-1", kind="best_efforts",
                          amount="400000", rate_pct="10.875", price_pct="101.5", expires_on=date(2027, 1, 15),
                          actor="owner", now=T0)
    inv = investor(session, registry, company)
    fp.add_commitment(session, loan, investor_id=inv.id, number="C-1", kind="best_efforts", amount="400000",
                      rate_pct="10.875", price_pct="101.5", expires_on=date(2027, 1, 15), actor="owner", now=T0)
    problems = fp.funding_problems(session, loan, on=date(2026, 12, 14), line_id=small.id,
                                   routing=ROUTING, account="999999999")
    assert any("left on First Warehouse" in p for p in problems)       # $392,000 advance, $300,000 line
    assert any(p.startswith("DO NOT SEND") for p in problems)
    big = line(session, registry, company)
    assert fp.funding_problems(session, loan, on=date(2026, 12, 14), line_id=big.id,
                               routing=ROUTING, account=ACCOUNT) == []
    fp.fund(session, loan, funded_on=date(2026, 12, 14), actor="owner", line_id=big.id, routing=ROUTING,
            account=ACCOUNT)
    adv = fp.advance_for(session, loan.id)
    assert adv.amount_cents == 392_000_00 and adv.equity_cents == 8_000_00
    assert fp.available(session, big) == 5_000_000_00 - 392_000_00


def sold_setup(session, registry, company):
    loan = closed_loan(session, registry, company)
    fp = registry.get("funding")
    fp.set_channel(session, loan, channel="own_name", actor="owner")
    inv = investor(session, registry, company)
    fp.add_commitment(session, loan, investor_id=inv.id, number="C-7", kind="mandatory", amount="400000",
                      rate_pct="10.875", price_pct="101.5", expires_on=date(2027, 1, 15), actor="owner", now=T0)
    wl = line(session, registry, company)
    fp.fund(session, loan, funded_on=date(2026, 12, 14), actor="owner", line_id=wl.id, routing=ROUTING,
            account=ACCOUNT)
    return loan, fp, inv, wl


def test_a_matching_purchase_advice_settles_and_pays_off_the_line(session, registry, company):
    loan, fp, inv, wl = sold_setup(session, registry, company)
    # 400,000 x 101.5% = 406,000; less 1,250 fees, plus 1,450.00 accrued interest = 406,200.
    pa = fp.record_purchase_advice(session, loan, upb="400000", price_pct="101.5", rate_pct="10.875", fees="1250",
                                   interest="1450", proceeds="406200", received_on=date(2026, 12, 29), actor="owner")
    assert pa.status == "matched" and pa.differences == []
    with pytest.raises(ValueError, match="not the"):
        fp.settle_sale(session, loan, settled_on=date(2026, 12, 30), received_cents="406000", actor="owner")
    fp.settle_sale(session, loan, settled_on=date(2026, 12, 30), received_cents="406200", actor="owner")
    session.commit()
    adv = fp.advance_for(session, loan.id)
    # 392,000 at 7.2% for 16 days, actual/360 = 1,254.40
    assert adv.interest_cents == 1_254_40 and adv.payoff_cents == 393_254_40
    assert fp.available(session, wl) == wl.limit_cents
    ev = session.scalars(select(Event).where(Event.type == "loan.sold")).one().payload
    assert ev["net_to_company_cents"] == 406_200_00 - 393_254_40
    # Premium 6,000 less fees 1,250 less line interest 1,254.40 = 3,495.60
    assert ev["gain_on_sale_cents"] == 3_495_60
    assert fp.get(session, loan.id).status == "sold"
    assert fp.commitments(session, loan.id)[0].status == "filled"


def test_a_mismatched_purchase_advice_is_held_for_a_person(session, registry, company):
    loan, fp, inv, wl = sold_setup(session, registry, company)
    pa = fp.record_purchase_advice(session, loan, upb="400000", price_pct="101.25", rate_pct="10.875", fees="1250",
                                   interest="1450", proceeds="405200", received_on=date(2026, 12, 29), actor="owner",
                                   now=T0 + timedelta(days=22))
    assert pa.status == "mismatch"
    assert any("Price 101.25" in d for d in pa.differences)
    assert any("Proceeds" in d for d in pa.differences)
    with pytest.raises(ValueError, match="matching or accepted"):
        fp.settle_sale(session, loan, settled_on=date(2026, 12, 30), received_cents="405200", actor="owner")
    session.commit()
    sentinel.run_checks(session, registry, now=T0 + timedelta(days=22))
    assert len(session.scalars(select(Task).where(Task.kind == "purchase_advice_mismatch")).all()) == 1
    with pytest.raises(ValueError, match="say why"):
        fp.accept_advice(session, pa, actor="owner", reason="ok")
    fp.accept_advice(session, pa, actor="owner", reason="Investor applied a documented 0.25 late-delivery adjustment")
    assert all(t.done_at for t in session.scalars(select(Task).where(Task.kind == "purchase_advice_mismatch")))
    fp.settle_sale(session, loan, settled_on=date(2026, 12, 30), received_cents="405200", actor="owner")
    assert fp.get(session, loan.id).status == "sold"


def test_self_checks_watch_dwell_and_expiring_commitments(session, registry, company):
    loan, fp, inv, wl = sold_setup(session, registry, company)
    session.commit()
    later = T0 + timedelta(days=38)          # 2027-01-14: 31 days on a 30-day line, commitment ends tomorrow
    sentinel.run_checks(session, registry, now=later)
    assert session.scalars(select(Task).where(Task.kind == "warehouse_dwell")).one()
    assert session.scalars(select(Task).where(Task.kind == "commitment_expiring")).one()
    sentinel.run_checks(session, registry, now=later)   # no duplicates
    assert len(session.scalars(select(Task).where(Task.kind.in_(("warehouse_dwell", "commitment_expiring")))).all()) == 2
    dwell, speed = fp.optimize(session, later)
    assert dwell["over_limit"] == 1 and dwell["lines"][0]["outstanding_cents"] == 392_000_00
    assert speed["funded"] == 0    # funded more than 28 days earlier
    assert fp.optimize(session, T0 + timedelta(days=10))[1]["avg_days_close_to_fund"] == 2.0


def test_a_second_commitment_needs_the_first_cancelled(session, registry, company):
    loan = closed_loan(session, registry, company)
    fp = registry.get("funding")
    inv = investor(session, registry, company)
    c = fp.add_commitment(session, loan, investor_id=inv.id, number="C-1", kind="mandatory", amount="400000",
                          rate_pct="10.875", price_pct="101", expires_on=date(2027, 1, 15), actor="owner", now=T0)
    with pytest.raises(ValueError, match="still open"):
        fp.add_commitment(session, loan, investor_id=inv.id, number="C-2", kind="best_efforts", amount="400000",
                          rate_pct="10.875", price_pct="101", expires_on=date(2027, 1, 15), actor="owner", now=T0)
    with pytest.raises(ValueError, match="pair-off"):
        fp.cancel_commitment(session, c, actor="owner", reason=" ")
    fp.cancel_commitment(session, c, actor="owner", reason="Borrower changed the rate")
    fp.add_commitment(session, loan, investor_id=inv.id, number="C-2", kind="best_efforts", amount="400000",
                      rate_pct="10.875", price_pct="101", expires_on=date(2027, 1, 15), actor="owner", now=T0)
    with pytest.raises(ValueError, match="already expired"):
        fp.add_commitment(session, loan, investor_id=inv.id, number="C-3", kind="best_efforts", amount="1",
                          rate_pct="1", price_pct="101", expires_on=T0.date(), actor="owner", now=T0)


def test_bad_numbers_are_refused_plainly(session, registry, company):
    fp = registry.get("funding")
    with pytest.raises(ValueError, match="price is not a number"):
        fp.add_line(session, company.id, name="L", limit="100", advance_rate_pct="abc", rate_pct="7",
                    dwell_limit_days=30, actor="owner")
    with pytest.raises(ValueError, match="whole number of days"):
        fp.add_line(session, company.id, name="L", limit="100", advance_rate_pct="98", rate_pct="7",
                    dwell_limit_days="ten", actor="owner")
    with pytest.raises(ValueError, match="interest rate is not a number"):
        fp.add_line(session, company.id, name="L", limit="100", advance_rate_pct="98", rate_pct="NaN",
                    dwell_limit_days=30, actor="owner")
