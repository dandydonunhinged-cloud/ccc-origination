from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from tmap.kernel import bus, sentinel
from tmap.kernel.models import Event, Task

from .conftest import T0
from .test_comp import brokered


def funded(session, registry, company):
    loan = brokered(session, registry, company)
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(days=7))
    return loan, registry.get("postclose")


def at(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 15, tzinfo=timezone.utc)


def test_a_funded_loan_is_kept_with_its_dates_and_triggers(session, registry, company):
    loan, pc = funded(session, registry, company)
    rec = pc.get(session, loan.id)
    assert rec.rate_pct == "10.875" and rec.term_months == 12
    assert rec.first_payment_on == date(2027, 2, 1) and rec.maturity_on == date(2028, 1, 1)
    kinds = {t.kind: (t.event_on, t.fire_on) for t in pc.triggers(session, loan.id)}
    assert kinds["maturity"] == (date(2028, 1, 1), date(2027, 10, 3))   # 90 days ahead
    assert kinds["anniversary"] == (date(2027, 12, 14), date(2027, 12, 14))


def test_a_trigger_brings_the_borrower_back_as_a_past_client_call(session, registry, company):
    from tmap.pods.crm.pod import Lead
    from tmap.pods.outreach.pod import Enrolment
    loan, pc = funded(session, registry, company)
    enrolled = len(session.scalars(select(Enrolment)).all())
    assert pc.fire_due(session, date(2027, 10, 2)) == 0
    assert pc.fire_due(session, date(2027, 10, 3)) == 1
    session.commit()
    bus.run_cycle(session, registry, now=at(date(2027, 10, 3)))
    ev = session.scalars(select(Event).where(Event.type == "client.opportunity")).one().payload
    assert ev["kind"] == "maturity" and "matures 2028-01-01" in ev["reason"]
    lead = session.scalars(select(Lead).where(Lead.source == "past_client")).one()
    borrower = pc._borrower(session, pc.get(session, loan.id))
    assert registry.get("crm").contact_card(session, lead.contact_id)["email"] == borrower["email"]
    assert lead.origin_key.startswith("postclose:")
    task = session.scalars(select(Task).where(Task.kind == "past_client")).one()
    assert "matures 2028-01-01" in task.title
    # No automated sequence for a past client.
    assert len(session.scalars(select(Enrolment)).all()) == enrolled
    # A repeated delivery creates nothing new.
    pc.fire_due(session, date(2027, 10, 4))
    bus.run_cycle(session, registry, now=at(date(2027, 10, 4)))
    assert len(session.scalars(select(Lead).where(Lead.source == "past_client")).all()) == 1


def test_an_opted_out_borrower_is_never_brought_back(session, registry, company):
    loan, pc = funded(session, registry, company)
    card = pc._borrower(session, pc.get(session, loan.id))
    registry.get("compliance").suppress(session, company.id, [card["email"]], reason="unsubscribe",
                                        source="test")
    pc.fire_due(session, date(2027, 10, 3))
    t = next(t for t in pc.triggers(session, loan.id) if t.kind == "maturity")
    assert t.status == "suppressed"
    assert not session.scalars(select(Event).where(Event.type == "client.opportunity")).all()


def test_terms_replan_the_triggers_and_a_payoff_cancels_them(session, registry, company):
    loan, pc = funded(session, registry, company)
    rec = pc.get(session, loan.id)
    with pytest.raises(ValueError, match="before funding"):
        pc.update_terms(session, rec, actor="owner", balloon_on=date(2026, 1, 1))
    pc.update_terms(session, rec, actor="owner", balloon_on=date(2028, 1, 1), prepay_penalty_ends_on=date(2027, 6, 14),
                    servicer="Acme Servicing", servicer_loan_number="SV-1")
    by = {t.kind: t for t in pc.triggers(session, loan.id)}
    assert by["maturity"].status == "cancelled"                 # the balloon replaces it
    assert by["balloon"].fire_on == date(2027, 7, 5)            # 180 days ahead
    assert by["prepay_end"].fire_on == date(2027, 4, 15)        # 60 days ahead
    with pytest.raises(ValueError, match="say how"):
        pc.record_payoff(session, rec, paid_off_on=date(2027, 3, 1), reason=" ", actor="owner")
    with pytest.raises(ValueError):
        pc.record_payoff(session, rec, paid_off_on=rec.funded_on - timedelta(days=1), reason="Property sold",
                         actor="owner", now=datetime(2027, 3, 2, tzinfo=timezone.utc))
    with pytest.raises(ValueError):
        pc.record_payoff(session, rec, paid_off_on=date(2027, 3, 1), reason="Property sold", actor="owner")
    pc.record_payoff(session, rec, paid_off_on=date(2027, 3, 1), reason="Property sold", actor="owner",
                     now=datetime(2027, 3, 2, tzinfo=timezone.utc))
    assert all(t.status == "cancelled" for t in pc.triggers(session, loan.id))
    assert pc.fire_due(session, date(2028, 1, 1)) == 0


def test_rate_watch_finds_seasoned_loans_well_above_the_market(session, registry, company):
    loan, pc = funded(session, registry, company)
    rec = pc.get(session, loan.id)
    rec.section = "investor"
    # Not seasoned yet (funded 2026-12-14; six months is 2027-06-14).
    assert pc.rate_watch(session, company.id, section="investor", market_rate_pct="9.5", today=date(2027, 6, 1),
                         actor="owner") == []
    # Seasoned, but only 0.5 points above the market.
    assert pc.rate_watch(session, company.id, section="investor", market_rate_pct="10.375", today=date(2027, 7, 1),
                         actor="owner") == []
    [t] = pc.rate_watch(session, company.id, section="investor", market_rate_pct="9.875", today=date(2027, 7, 1),
                        actor="owner")
    assert t.kind == "rate_drop" and "gap 1.000" in t.note
    # Not again within 180 days.
    assert pc.rate_watch(session, company.id, section="investor", market_rate_pct="9.0", today=date(2027, 9, 1),
                         actor="owner") == []
    pc.fire_due(session, date(2027, 7, 1))
    ev = session.scalars(select(Event).where(Event.type == "client.opportunity")).one().payload
    assert "1.000 points under" in ev["reason"]


def test_self_checks_ask_for_the_servicer_and_fire_overdue_triggers(session, registry, company):
    loan, pc = funded(session, registry, company)
    later = at(date(2027, 1, 5))
    sentinel.run_checks(session, registry, now=later)
    sentinel.run_checks(session, registry, now=later)
    assert len(session.scalars(select(Task).where(Task.kind == "record_servicer")).all()) == 1
    pc.update_terms(session, pc.get(session, loan.id), actor="owner", servicer="Acme Servicing")
    assert all(t.done_at for t in session.scalars(select(Task).where(Task.kind == "record_servicer")))
    session.commit()
    sentinel.run_checks(session, registry, now=at(date(2027, 10, 10)))   # the maturity trigger was missed
    assert session.scalars(select(Event).where(Event.type == "client.opportunity")).one()
    up, raised = pc.optimize(session, at(date(2027, 10, 10)))
    assert raised["fired"] == 1
