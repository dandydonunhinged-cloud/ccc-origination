from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tmap.app import create_app
from tmap.kernel import bus, sentinel
from tmap.kernel.models import AuditLog, Event, Task, set_setting
from tmap.pods.capture.pod import LeadIn, LeadSubmission, normalize_phone
from tmap.pods.crm.pod import Contact, Lead, route_lead, score_lead

from .conftest import T0, license_consumer

GOOD = dict(full_name="  Pat   Example ", email="Pat@Example.com", phone="(214) 555-0100", state="tx",
            segment="investor", purpose="fix-flip", credit_range="700-739",
            message="Three properties, one to buy and two I already own, all need rehab.",
            consent_email=True)


@pytest.fixture
def client(factory, registry):
    return TestClient(create_app(factory, registry))


def capture(session, registry, company, now=T0, **over):
    sub = registry.get("capture").submit(session, company.id, LeadIn(**{**GOOD, **over}), now=now)
    session.commit()
    bus.dispatch(session, registry, now + timedelta(seconds=1))
    return sub


def test_posted_lead_becomes_contact_lead_and_task(client, session):
    assert client.post("/api/leads", json=GOOD).json() == {"status": "received"}
    contact = session.scalars(select(Contact)).one()
    assert (contact.full_name, contact.email, contact.phone, contact.state) == (
        "Pat Example", "pat@example.com", "+12145550100", "TX")
    assert contact.consent_email and not contact.consent_sms and contact.consent_at
    lead = session.scalars(select(Lead)).one()
    assert (lead.route, lead.stage, lead.score) == ("pipeline", "new", 20 + 25 + 10)
    task = session.scalars(select(Task)).one()
    assert task.kind == "first_contact" and task.due_at - lead.created_at == timedelta(minutes=15)
    assert [e.type for e in session.scalars(select(Event).order_by(Event.id))] == [
        "lead.captured", "lead.created", "outreach.sent"]


def test_bad_input_is_rejected(client, session):
    for bad in ({"email": "nope"}, {"state": "Texas"}, {"segment": "other"}, {"full_name": ""}):
        assert client.post("/api/leads", json={**GOOD, **bad}).status_code == 422
    assert session.scalars(select(LeadSubmission)).all() == []


def test_repeat_submission_inside_ten_minutes_creates_nothing_new(session, registry, company):
    capture(session, registry, company)
    again = capture(session, registry, company, now=T0 + timedelta(minutes=9))
    assert again.status == "duplicate"
    assert len(session.scalars(select(Lead)).all()) == 1
    capture(session, registry, company, now=T0 + timedelta(minutes=11))
    assert len(session.scalars(select(Lead)).all()) == 2
    assert len(session.scalars(select(Contact)).all()) == 1


def test_bot_submission_is_dropped_but_answered_the_same(client, session):
    assert client.post("/api/leads", json={**GOOD, "website": "http://spam"}).json() == {"status": "received"}
    assert session.scalars(select(LeadSubmission)).one().status == "rejected"
    assert session.scalars(select(Lead)).all() == []


def test_public_form_cannot_overwrite_an_existing_contact(session, registry, company):
    capture(session, registry, company)
    capture(session, registry, company, now=T0 + timedelta(hours=1), full_name="Someone Else",
            phone="9725550199", state="OK")
    contact = session.scalars(select(Contact)).one()
    assert (contact.full_name, contact.phone, contact.state) == ("Pat Example", "+12145550100", "TX")


@pytest.mark.parametrize("state,segment,route,task_kind", [
    ("TX", "investor", "pipeline", "first_contact"),
    ("TX", "commercial", "pipeline", "first_contact"),
    ("TX", "consumer", "refer_out", "refer_out"),
    ("OK", "investor", "hold", None),
    (None, "investor", "hold", None),
    ("OK", "consumer", "refer_out", "refer_out"),
])
def test_routing_follows_the_markets_switched_on(session, registry, company, state, segment, route, task_kind):
    capture(session, registry, company, state=state, segment=segment)
    assert session.scalars(select(Lead)).one().route == route
    assert [t.kind for t in session.scalars(select(Task))] == ([task_kind] if task_kind else [])


def test_switching_on_a_market_changes_routing_and_is_audited(session, registry, company):
    set_setting(session, company.id, "enabled_markets", [{"state": "TX", "segment": "consumer"}], actor="owner")
    session.commit()
    capture(session, registry, company, segment="consumer")
    # Switched on but not licensed: still referred out. The licence, not the switch, opens consumer lending.
    assert session.scalars(select(Lead)).one().route == "refer_out"
    license_consumer(session, registry, company)
    session.commit()
    capture(session, registry, company, segment="consumer", email="second@example.com")
    assert session.scalars(select(Lead).order_by(Lead.id.desc())).first().route == "pipeline"
    log = session.scalars(select(AuditLog).where(AuditLog.entity == "setting")).one()
    assert (log.actor, log.before, log.after) == ("owner", None, [{"state": "TX", "segment": "consumer"}])


def test_redelivered_event_does_not_duplicate_the_lead(session, registry, company):
    capture(session, registry, company)
    event = session.scalars(select(Event).where(Event.type == "lead.captured")).one()
    registry.get("crm").on_lead_captured(session, event)
    session.commit()
    assert len(session.scalars(select(Lead)).all()) == 1
    assert len(session.scalars(select(Task)).all()) == 1


def test_stage_moves_are_restricted_audited_and_published(session, registry, company):
    capture(session, registry, company)
    lead, crm = session.scalars(select(Lead)).one(), registry.get("crm")
    with pytest.raises(ValueError):
        crm.set_stage(session, lead, "application", actor="owner")
    crm.set_stage(session, lead, "contacted", actor="owner", now=T0 + timedelta(minutes=5))
    session.commit()
    assert lead.stage == "contacted"
    log = session.scalars(select(AuditLog).where(AuditLog.entity == "lead")).one()
    assert (log.before, log.after, log.actor) == ("new", "contacted", "owner")
    assert session.scalars(select(Event).where(Event.type == "lead.stage.changed")).one().payload == {
        "lead_id": lead.id, "from": "new", "to": "contacted"}


def test_missing_follow_up_task_is_found_and_recreated(session, registry, company):
    capture(session, registry, company)
    session.delete(session.scalars(select(Task)).one())
    session.commit()
    out = sentinel.run_checks(session, registry, T0 + timedelta(minutes=5))
    assert out["auto_corrected"] == 1 and out["escalated"] == 0
    assert session.scalars(select(Task)).one().kind == "first_contact"


def test_unpublished_submission_is_found_and_published(session, registry, company):
    sub = LeadSubmission(company_id=company.id, received_at=T0, status="accepted", email="a@b.co",
                         source="import", consent_text_version="v", data={**GOOD, "email": "a@b.co",
                                                                           "full_name": "A B", "state": "TX"})
    session.add(sub)
    session.commit()
    now = T0 + timedelta(minutes=5)
    assert sentinel.run_checks(session, registry, now)["auto_corrected"] == 1
    bus.dispatch(session, registry, now)
    assert sub.event_id is not None
    assert session.scalars(select(Lead)).one().submission_id == sub.id


def test_weekly_review_reports_conversion_and_sources(session, registry, company):
    capture(session, registry, company)
    runs = {r.pod: r.findings for r in sentinel.run_optimization(session, registry, T0 + timedelta(days=1))}
    assert {"kind": "conversion_by_score_band", "window_days": 28,
            "rows": [{"band_from": 40, "leads": 1, "qualified": 0}]} in runs["crm"]
    assert {"kind": "submissions_by_source", "rows": [["web", "accepted", 1]]} in runs["capture"]
    assert runs["crm"][0]["deliveries"]["done"]["count"] == 1


def test_helpers():
    assert normalize_phone("1-214-555-0100") == "+12145550100"
    assert normalize_phone("555-0100") is None and normalize_phone(None) is None
    assert score_lead({"segment": "consumer", "credit_range": "unknown", "message": "hi"}) == (0, {})
    assert route_lead([], "TX", "investor") == ("hold", "TX is not switched on for investor loans")
