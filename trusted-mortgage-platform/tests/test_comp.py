from datetime import date, timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import bus, sentinel
from tmap.kernel.models import Event, Task

from .conftest import T0
from .test_funding import closed_loan, sold_setup


def brokered(session, registry, company, *, confirmation="F-1"):
    loan = closed_loan(session, registry, company)
    fp = registry.get("funding")
    fp.set_channel(session, loan, channel="brokered", actor="owner")
    fp.fund(session, loan, funded_on=date(2026, 12, 14), actor="owner", confirmation=confirmation)
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(days=7))
    return loan


def test_funding_opens_an_account_with_the_lenders_schedule(session, registry, company):
    loan = brokered(session, registry, company)
    acct = registry.get("comp").get(session, loan.id)
    # 100 bps of $400,000 is $4,000, capped by the verified schedule at $3,000.
    assert acct.status == "open" and acct.expected_cents == 3_000_00
    assert "100 bps" in acct.expected_basis


def test_payment_within_a_dollar_reconciles(session, registry, company):
    loan = brokered(session, registry, company)
    cp = registry.get("comp")
    acct = cp.get(session, loan.id)
    with pytest.raises(ValueError, match="reference"):
        cp.record_payment(session, acct, amount="2999.50", received_on=date(2026, 12, 20), reference=" ", actor="owner")
    with pytest.raises(ValueError, match="reversal"):
        cp.record_payment(session, acct, amount="0", received_on=date(2026, 12, 20), reference="W1", actor="owner")
    cp.record_payment(session, acct, amount="2999.50", received_on=date(2026, 12, 20), reference="WIRE 881",
                      actor="owner")
    assert acct.status == "reconciled"
    ev = session.scalars(select(Event).where(Event.type == "comp.reconciled")).one().payload
    assert ev["received_cents"] == 2_999_50 and ev["difference_cents"] == 50


def test_a_short_payment_is_held_until_a_person_accepts_it(session, registry, company):
    loan = brokered(session, registry, company)
    cp = registry.get("comp")
    acct = cp.get(session, loan.id)
    cp.record_payment(session, acct, amount="2500", received_on=date(2026, 12, 20), reference="CHK 1001", actor="owner")
    assert acct.status == "difference"
    assert session.scalars(select(Task).where(Task.kind == "comp_difference")).one().done_at is None
    with pytest.raises(ValueError, match="say why"):
        cp.accept_difference(session, acct, actor="owner", reason="fine", on=date(2026, 12, 21))
    e = cp.accept_difference(session, acct, actor="owner", reason="Lender deducted a $500 appraisal re-inspection fee",
                             on=date(2026, 12, 21))
    assert e.amount_cents == 500_00 and acct.status == "reconciled"
    assert session.scalars(select(Task).where(Task.kind == "comp_difference")).one().done_at is not None
    # The ledger keeps both: $2,500 received plus $500 accepted equals the $3,000 expected.
    assert cp.received(session, loan.id) == 2_500_00
    assert [x.kind for x in cp.entries(session, loan.id)] == ["payment", "accepted_difference"]


def test_a_reversal_reopens_a_reconciled_account(session, registry, company):
    loan = brokered(session, registry, company)
    cp = registry.get("comp")
    acct = cp.get(session, loan.id)
    pay = cp.record_payment(session, acct, amount="3000", received_on=date(2026, 12, 20), reference="ACH 7",
                            actor="owner")
    assert acct.status == "reconciled"
    with pytest.raises(ValueError, match="say why"):
        cp.reverse(session, pay, actor="owner", reason="", on=date(2026, 12, 22))
    cp.reverse(session, pay, actor="owner", reason="ACH returned by the bank", on=date(2026, 12, 22))
    assert acct.status == "difference" and cp.received(session, loan.id) == 0
    with pytest.raises(ValueError, match="already reversed"):
        cp.reverse(session, pay, actor="owner", reason="again please", on=date(2026, 12, 22))


def test_no_verified_schedule_asks_for_the_expected_amount(session, registry, company):
    loan = closed_loan(session, registry, company)
    from tmap.pods.lenders.pod import Compensation
    for c in session.scalars(select(Compensation)):
        c.status = "unverified"
    fp = registry.get("funding")
    fp.set_channel(session, loan, channel="table_funded", actor="owner")
    fp.fund(session, loan, funded_on=date(2026, 12, 14), actor="owner", routing="111000025", account="123456789")
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(days=7))
    cp = registry.get("comp")
    acct = cp.get(session, loan.id)
    assert acct.status == "needs_expected"
    assert session.scalars(select(Task).where(Task.kind == "comp_expected")).one()
    with pytest.raises(ValueError, match="where the figure comes from"):
        cp.set_expected(session, acct, amount="4000", basis="trust me", actor="owner")
    cp.set_expected(session, acct, amount="4000", basis="Table-funding agreement dated 2026-11-01, 1%", actor="owner")
    assert acct.status == "open" and acct.expected_cents == 4_000_00


def test_an_own_name_sale_books_the_gain(session, registry, company):
    loan, fp, inv, wl = sold_setup(session, registry, company)
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(days=8))
    cp = registry.get("comp")
    assert cp.get(session, loan.id).status == "awaiting_sale"
    with pytest.raises(ValueError, match="paid by its sale"):
        cp.record_payment(session, cp.get(session, loan.id), amount="1", received_on=date(2026, 12, 20),
                          reference="x", actor="owner")
    fp.record_purchase_advice(session, loan, upb="400000", price_pct="101.5", rate_pct="10.875", fees="1250",
                              interest="1450", proceeds="406200", received_on=date(2026, 12, 29), actor="owner")
    fp.settle_sale(session, loan, settled_on=date(2026, 12, 30), received_cents="406200", actor="owner")
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(days=23))
    acct = cp.get(session, loan.id)
    assert acct.status == "reconciled" and acct.expected_cents == 3_495_60
    assert [e.kind for e in cp.entries(session, loan.id)] == ["sale_settlement"]


def test_unpaid_loans_are_followed_up_and_reported(session, registry, company):
    loan = brokered(session, registry, company)
    later = T0 + timedelta(days=40)
    sentinel.run_checks(session, registry, now=later)
    sentinel.run_checks(session, registry, now=later)
    assert len(session.scalars(select(Task).where(Task.kind == "comp_unpaid")).all()) == 1
    cp = registry.get("comp")
    [rep] = cp.optimize(session, T0 + timedelta(days=10))
    assert rep["groups"][0]["channel"] == "brokered" and rep["groups"][0]["expected_cents"] == 3_000_00
    cp.record_payment(session, cp.get(session, loan.id), amount="3000", received_on=later.date(), reference="W9",
                      actor="owner")
    assert all(t.done_at for t in session.scalars(select(Task).where(Task.kind == "comp_unpaid")))
