from datetime import date, timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import bus, crypto, sentinel
from tmap.kernel.models import Event, Task

from .conftest import T0
from .test_submission import ready_file


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setenv("TMAP_STORAGE_DIR", str(tmp_path / "store"))


def ctc_file(session, registry, company):
    loan = ready_file(session, registry, company)
    subp, uw = registry.get("submission"), registry.get("underwriting_investor")
    s = subp.submit(session, loan, actor="owner", channel="lender_portal", now=T0 + timedelta(hours=1))
    subp.respond(session, s, kind="approved", actor="owner", now=T0 + timedelta(days=1),
                 terms={"rate_pct": "10.875", "amount_cents": 400_000_00, "term_months": 12, "expires": "2027-01-31"})
    for c in uw.conditions(session, loan.id):
        if c.status in ("open", "satisfied"):
            uw.mark(session, c, status="cleared", actor="owner", note="cleared", now=T0 + timedelta(days=2))
    subp.clear_to_close(session, s, actor="owner", now=T0 + timedelta(days=2))
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(days=2))
    return loan


def close_ready(session, registry, loan, now):
    """Marks every item done except the wire, which is verified as it must be."""
    cl = registry.get("closing")
    for i in cl.open_items(session, loan.id):
        if i.code != "wire_verified":
            cl.mark(session, i, status="done", actor="processor", now=now)
    cl.record_wire(session, loan, routing="111000025", account="123456789", verified_by="processor",
                   how="Called Ana at the title office on the number from the title company's website", actor="processor",
                   now=now)


def test_clear_to_close_builds_the_checklist(session, registry, company):
    loan = ctc_file(session, registry, company)
    cl = registry.get("closing")
    c = cl.get(session, loan.id)
    assert c.status == "preparing" and c.lender_id is not None
    codes = {i.code for i in cl.items(session, loan.id)}
    assert codes == {"title_commitment_cleared", "insurance_binder", "settlement_statement", "closing_package",
                     "payoffs_current", "wire_verified"}  # two owned properties carry liens being paid off
    # A fact learned later adds the item it calls for, and only that.
    cl.update(session, loan, actor="processor", flood_zone=True, cash_to_close="25,000.00",
              settlement_agent={"company": "Lone Star Title", "file_no": "LST-77", "ssn": "not kept"})
    assert "flood_insurance" in {i.code for i in cl.items(session, loan.id)}
    assert c.cash_to_close_cents == 25_000_00 and "ssn" not in c.settlement_agent
    cl.update(session, loan, actor="processor", settlement_agent={"contact": "Ana Ruiz"})
    assert c.settlement_agent == {"company": "Lone Star Title", "file_no": "LST-77", "contact": "Ana Ruiz"}
    with pytest.raises(ValueError, match="unknown field"):
        cl.update(session, loan, actor="processor", wire_account="123")


def test_a_loan_cannot_close_with_an_open_item(session, registry, company):
    loan = ctc_file(session, registry, company)
    cl = registry.get("closing")
    day = date(2026, 12, 18)
    with pytest.raises(ValueError, match="schedule the closing first"):
        cl.close(session, loan, closed_on=day, actor="owner")
    with pytest.raises(ValueError, match="location"):
        cl.schedule(session, loan, day=day, location="parking_lot", actor="owner")
    cl.schedule(session, loan, day=day, location="title_office", actor="owner", now=T0 + timedelta(days=3))
    with pytest.raises(ValueError, match="Open closing items: .*Title commitment"):
        cl.close(session, loan, closed_on=day, actor="owner")
    title = next(i for i in cl.items(session, loan.id) if i.code == "title_commitment_cleared")
    with pytest.raises(ValueError, match="why"):
        cl.mark(session, title, status="waived", actor="owner")
    wire = next(i for i in cl.items(session, loan.id) if i.code == "wire_verified")
    with pytest.raises(ValueError, match="wire verification itself"):
        cl.mark(session, wire, status="done", actor="owner")
    close_ready(session, registry, loan, T0 + timedelta(days=4))
    c = cl.close(session, loan, closed_on=day, actor="owner", now=T0 + timedelta(days=11))
    assert c.status == "closed" and c.rescission_ends is None
    ev = session.scalars(select(Event).where(Event.type == "loan.closed")).one()
    assert ev.payload["disburse_on_or_after"] == "2026-12-18" and ev.payload["lender_id"] == c.lender_id
    with pytest.raises(ValueError, match="closed"):
        cl.schedule(session, loan, day=day, location="title_office", actor="owner")


def test_wire_details_are_never_stored_and_changes_reopen_verification(session, registry, company):
    loan = ctc_file(session, registry, company)
    cl = registry.get("closing")
    with pytest.raises(ValueError, match="routing"):
        cl.record_wire(session, loan, routing="12345", account="123456789", verified_by="p", how="x" * 20, actor="p")
    with pytest.raises(ValueError, match="how it was verified"):
        cl.record_wire(session, loan, routing="111000025", account="123456789", verified_by="p", how="email", actor="p")
    cl.record_wire(session, loan, routing="111000025", account="123456789", verified_by="processor",
                   how="Called the title office at the number on its website", actor="processor")
    c = cl.get(session, loan.id)
    assert c.wire_last4 == "6789" and "123456789" not in (c.wire_fingerprint or "")
    assert cl.check_wire(session, loan, routing="111000025", account="123456789")
    assert not cl.check_wire(session, loan, routing="111000025", account="987654321")  # the classic fraud swap
    wire = next(i for i in cl.items(session, loan.id) if i.code == "wire_verified")
    assert wire.status == "done"
    cl.report_wire_change(session, loan, actor="processor", note="Email from 'title' with new bank details")
    assert wire.status == "open" and c.wire_fingerprint is None
    task = session.scalars(select(Task).where(Task.kind == "wire_change")).one()
    assert "known number" in task.title


def test_a_moved_disclosure_clock_takes_the_closing_off_the_calendar(session, registry, company, monkeypatch):
    loan = ctc_file(session, registry, company)
    cl = registry.get("closing")
    cl.schedule(session, loan, day=date(2026, 12, 18), location="title_office", actor="owner")
    # Pretend the loan now falls under a waiting period that ends after the scheduled day.
    monkeypatch.setattr(cl, "date_problems", lambda s, l, d, loc: ["The earliest closing date is Mon Dec 21, 2026"])
    registry.get("disclosures").emit(session, "disclosure.clock.cleared",
                                     {"loan_file_id": loan.id, "earliest": "2026-12-21"}, company.id)
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(days=5))
    assert cl.get(session, loan.id).status == "preparing"
    t = session.scalars(select(Task).where(Task.kind == "reschedule_closing")).one()
    assert "Dec 21" in t.title


def consumer_closing(session, registry, company, monkeypatch, *, purpose):
    from types import SimpleNamespace

    from .test_underwriting_consumer import consumer_file
    loan = consumer_file(session, registry, company)
    loan.purpose = purpose
    cl = registry.get("closing")
    cl.on_ctc(session, SimpleNamespace(payload={"loan_file_id": loan.id, "lender_id": None}, company_id=company.id))
    return loan, cl


def test_consumer_closing_waits_for_the_disclosure_clock(session, registry, company, monkeypatch):
    loan, cl = consumer_closing(session, registry, company, monkeypatch, purpose="purchase")
    assert {"cd_matches_statement"} <= {i.code for i in cl.items(session, loan.id)}
    with pytest.raises(ValueError, match="Cannot close that day"):  # no Closing Disclosure yet
        cl.schedule(session, loan, day=date(2026, 12, 18), location="title_office", actor="owner")


def test_refinance_of_a_home_waits_out_the_right_to_cancel(session, registry, company, monkeypatch):
    loan, cl = consumer_closing(session, registry, company, monkeypatch, purpose="refinance")
    monkeypatch.setattr(registry.get("disclosures"), "can_close_on", lambda s, l, d: [])
    monkeypatch.setattr(registry.get("disclosures"), "texas_applies", lambda s, l: False)
    assert cl.rescission_applies(session, loan)
    cl.schedule(session, loan, day=date(2027, 1, 8), location="mobile", actor="owner")
    close_ready(session, registry, loan, T0)
    cl.close(session, loan, closed_on=date(2027, 1, 8), actor="owner")
    # Friday close: Saturday, Monday, Tuesday are the three days (Sunday never counts).
    assert cl.get(session, loan.id).rescission_ends == date(2027, 1, 12)
    ev = session.scalars(select(Event).where(Event.type == "loan.closed")).one()
    assert ev.payload["disburse_on_or_after"] == "2027-01-13"


def test_texas_home_equity_closes_only_at_an_office(session, registry, company, monkeypatch):
    loan, cl = consumer_closing(session, registry, company, monkeypatch, purpose="cash_out")
    monkeypatch.setattr(registry.get("disclosures"), "can_close_on", lambda s, l, d: [])
    monkeypatch.setattr(registry.get("disclosures"), "texas_applies", lambda s, l: True)
    cl.build(session, loan)
    assert "texas_fmv_acknowledgment" in {i.code for i in cl.items(session, loan.id)}
    with pytest.raises(ValueError, match="office of a title company"):
        cl.schedule(session, loan, day=date(2027, 1, 8), location="remote", actor="owner")
    assert cl.schedule(session, loan, day=date(2027, 1, 8), location="attorney_office", actor="owner").status == "scheduled"


def test_self_checks_open_tasks_for_urgent_items_and_missing_recordings(session, registry, company):
    loan = ctc_file(session, registry, company)
    cl = registry.get("closing")
    now = T0 + timedelta(days=3)
    cl.schedule(session, loan, day=(now + timedelta(days=2)).date(), location="title_office", actor="owner", now=now)
    session.commit()
    sentinel.run_checks(session, registry, now=now)
    titles = [t.title for t in session.scalars(select(Task).where(Task.kind.like("closing_item:%")))]
    assert len(titles) == 6 and any("Title commitment" in t for t in titles)
    sentinel.run_checks(session, registry, now=now)  # no duplicates
    assert session.scalars(select(Task).where(Task.kind.like("closing_item:%"))).all().__len__() == 6
    close_ready(session, registry, loan, now)
    # Marking an item done closes its task.
    assert all(t.done_at for t in session.scalars(select(Task).where(Task.kind == "closing_item:insurance_binder")))
    cl.close(session, loan, closed_on=(now + timedelta(days=2)).date(), actor="owner", now=now + timedelta(days=2))
    later = now + timedelta(days=40)
    session.commit()
    sentinel.run_checks(session, registry, now=later)
    assert session.scalars(select(Task).where(Task.kind == "recording_follow_up")).one()
    assert cl.optimize(session, later)[0]["unrecorded"] == 1
    with pytest.raises(ValueError, match="instrument number"):
        cl.record_recording(session, loan, recorded_on=later.date(), instrument_number=" ", actor="processor")
    cl.record_recording(session, loan, recorded_on=(later - timedelta(days=1)).date(), instrument_number="2027-000123",
                        actor="processor")
    [rep] = cl.optimize(session, now + timedelta(days=10))
    # Cleared to close on day 2 of the test, closed on day 5.
    assert rep["closed"] == 1 and rep["avg_days_ctc_to_close"] == 3.0 and rep["unrecorded"] == 0
