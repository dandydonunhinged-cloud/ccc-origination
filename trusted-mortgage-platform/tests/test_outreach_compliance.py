from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tmap.app import create_app
from tmap.kernel import bus, sentinel
from tmap.kernel.models import AuditLog, Event, Task, get_setting, set_setting
from tmap.pods.capture.pod import LeadIn
from tmap.pods.compliance.pod import Suppression
from tmap.pods.crm.pod import Lead
from tmap.pods.outreach.pod import Enrolment, Message, validate_template

from .conftest import T0  # Monday 7 Dec 2026, 15:00 UTC = 9:00 in Dallas, 8:00 in El Paso

HOUR = timedelta(hours=1)
LEAD = dict(full_name="Pat Example", email="pat@example.com", phone="214-555-0100", state="TX",
            segment="investor", consent_email=True, consent_sms=True)


def utc(day, hour):
    return datetime(2026, 12, day, hour, tzinfo=timezone.utc)


@pytest.fixture
def compliance(registry):
    return registry.get("compliance")


@pytest.fixture
def outreach(registry):
    return registry.get("outreach")


def capture(session, registry, company, now=T0, **over):
    registry.get("capture").submit(session, company.id, LeadIn(**{**LEAD, **over}), now=now)
    session.commit()
    return bus.run_cycle(session, registry, now)


def messages(session):
    return session.scalars(select(Message).order_by(Message.id)).all()


# -- compliance ------------------------------------------------------------
@pytest.mark.parametrize("state,when,expected", [
    ("TX", utc(7, 15), False),   # 9:00 Dallas but 8:00 El Paso
    ("TX", utc(7, 16), True),    # 10:00 Dallas, 9:00 El Paso
    ("TX", utc(8, 2), True),     # Monday 20:00 Dallas
    ("TX", utc(8, 3), False),    # Monday 21:00 Dallas
    ("TX", utc(13, 17), False),  # Sunday 11:00 Dallas: Texas opens at noon on Sunday
    ("TX", utc(13, 19), True),   # Sunday 13:00 Dallas, 12:00 El Paso
    ("OK", utc(7, 15), False),   # no zone table for the state: must be open everywhere, Honolulu is 5:00
    ("OK", utc(7, 19), True),    # 9:00 Honolulu, 14:00 New York
    (None, utc(8, 2), False),    # 21:00 New York
])
def test_text_contact_hours(session, company, compliance, state, when, expected):
    assert compliance.within_contact_hours(session, company.id, state, when) is expected


def test_may_contact_needs_consent_no_opt_out_and_the_right_hour(session, company, compliance):
    ask = lambda **kw: compliance.may_contact(session, company.id, **{  # noqa: E731
        "channel": "sms", "address": "+12145550100", "contact_id": 1, "consent": True, "state": "TX",
        "now": utc(7, 16), **kw})
    assert ask().allowed
    assert ask(consent=False).reason == "no sms consent on record"
    assert ask(address=None).reason == "no address"
    late = ask(now=utc(8, 3))
    assert not late.allowed and late.retry_later
    assert ask(channel="email", address="a@b.co", now=utc(8, 3)).allowed, "email has no hour limit"
    compliance.suppress(session, company.id, ["+12145550100"], reason="manual", source="owner", contact_id=1)
    assert ask().reason == "opted out"
    assert ask(channel="email", address="other@b.co").reason == "opted out", "the person, not just the address"


def test_opt_out_is_recorded_once_and_announced_once(session, company, compliance):
    assert compliance.suppress(session, company.id, ["a@b.co", "a@b.co", None], reason="manual", source="o") == ["a@b.co"]
    assert compliance.suppress(session, company.id, ["a@b.co"], reason="manual", source="o") == []
    assert len(session.scalars(select(Event).where(Event.type == "contact.suppressed")).all()) == 1


def test_wording_needs_a_named_approver_and_keeps_every_version(session, company, compliance):
    with pytest.raises(ValueError):
        compliance.publish_wording(session, company.id, "sms_consent", "text", approved_by=" ")
    compliance.publish_wording(session, company.id, "sms_consent", "first", approved_by="Counsel A")
    compliance.publish_wording(session, company.id, "sms_consent", "second", approved_by="Counsel A")
    latest = compliance.wording(session, company.id, "sms_consent")
    assert (latest.version, latest.text) == (2, "second")


def test_switching_a_market_off_moves_early_leads_to_hold_and_escalates_the_rest(session, registry, company,
                                                                                compliance):
    capture(session, registry, company)
    capture(session, registry, company, email="far@example.com", phone=None)
    far = session.scalars(select(Lead).order_by(Lead.id.desc())).first()
    far.stage = "application"
    registry.get("access").set_markets(session, type("U", (), {"company_id": company.id, "email": "owner"})(), [])
    session.commit()
    bus.run_cycle(session, registry, T0 + HOUR)
    early = session.scalars(select(Lead).order_by(Lead.id)).first()
    assert (early.route, far.route) == ("hold", "pipeline")
    assert session.scalars(select(AuditLog).where(AuditLog.action == "route")).one().actor == "compliance"
    assert not compliance.may_take(session, company.id, "TX", "investor")
    out = sentinel.run_checks(session, registry, T0 + HOUR)
    assert out["escalated"] == 1, "a lead already in application needs a person"


def test_weekly_review_asks_for_counsel_until_a_review_is_recorded(session, company, compliance):
    proposals = lambda now: [f for f in compliance.optimize(session, now) if f["kind"] == "proposal"]  # noqa: E731
    assert len(proposals(T0)) == 1
    compliance.record_rules_review(session, company.id, "Counsel A", now=T0)
    assert proposals(T0 + timedelta(days=30)) == []
    assert len(proposals(T0 + timedelta(days=91))) == 1


# -- outreach --------------------------------------------------------------
def test_new_pipeline_lead_gets_step_one(session, registry, company):
    stats = capture(session, registry, company)
    assert stats["ticks"]["outreach"] == {"queued": 1, "sent": 1, "held": 0, "cancelled": 0}
    m = messages(session)[0]
    assert (m.channel, m.to_address, m.status, m.sandbox, m.provider_id) == (
        "email", "pat@example.com", "sent", True, f"sandbox-{m.id}")
    assert m.body.startswith("Hi Pat,") and "Trusted Mortgage Advisors of Texas" in m.body
    assert f"/u/{m.unsubscribe_token}" in m.body and "{" not in m.body
    assert m.headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


def test_step_one_goes_out_in_the_same_request_on_a_running_clock(factory, registry, session):
    from tmap.kernel.db import freeze_clock

    freeze_clock(None)  # real time: each record is stamped a little later than the last
    TestClient(create_app(factory, registry)).post("/api/leads", json=LEAD)
    assert [m.status for m in messages(session)] == ["sent"]


def test_leads_outside_the_pipeline_get_no_sequence(session, registry, company):
    capture(session, registry, company, segment="consumer")
    capture(session, registry, company, email="ok@example.com", state="OK")
    assert messages(session) == [] and session.scalars(select(Enrolment)).all() == []


def test_sequence_runs_on_schedule_and_texts_wait_for_contact_hours(session, registry, company):
    capture(session, registry, company)
    assert bus.run_cycle(session, registry, T0 + 23 * HOUR)["ticks"] == {}
    day1 = T0 + timedelta(days=1)  # Tuesday 8:00 in El Paso: too early for a text
    assert bus.run_cycle(session, registry, day1)["ticks"]["outreach"]["held"] == 1
    assert bus.run_cycle(session, registry, day1 + timedelta(minutes=20))["ticks"] == {}
    assert bus.run_cycle(session, registry, day1 + timedelta(minutes=61))["ticks"]["outreach"]["sent"] == 1
    sms = messages(session)[1]
    assert (sms.channel, sms.to_address, sms.status) == ("sms", "+12145550100", "sent")
    assert "Reply STOP" in sms.body
    bus.run_cycle(session, registry, day1 + timedelta(days=3))
    assert [m.template_key for m in messages(session)] == ["lead_welcome", "lead_checkin_sms", "lead_followup"]
    assert session.scalars(select(Enrolment)).one().status == "done"


def test_text_step_is_cancelled_without_consent_and_skipped_without_a_phone(session, registry, company):
    capture(session, registry, company, consent_sms=False)
    capture(session, registry, company, email="nophone@example.com", phone=None)
    bus.run_cycle(session, registry, T0 + timedelta(days=1, hours=2))
    sms = [m for m in messages(session) if m.channel == "sms"]
    assert [(m.status, m.status_reason) for m in sms] == [("cancelled", "no sms consent on record")]
    assert {e.step_index for e in session.scalars(select(Enrolment))} == {2}


def test_unsubscribe_link_stops_every_channel_within_one_cycle(factory, registry, session, company):
    client = TestClient(create_app(factory, registry))
    client.post("/api/leads", json=LEAD)
    token = messages(session)[0].unsubscribe_token
    assert "<form" in client.get(f"/u/{token}").text
    assert session.scalars(select(Suppression)).all() == [], "opening the page opts nobody out"
    assert client.post(f"/api/unsubscribe/{token}").status_code == 200
    assert client.post("/api/unsubscribe/not-a-token").text == client.post(f"/api/unsubscribe/{token}").text
    session.expire_all()
    assert {s.address for s in session.scalars(select(Suppression))} == {"pat@example.com", "+12145550100"}
    e = session.scalars(select(Enrolment)).one()
    assert (e.status, e.stop_reason) == ("stopped", "opted out")
    bus.run_cycle(session, registry, T0 + timedelta(days=10))
    assert len(messages(session)) == 1, "nothing further is sent on any channel"
    # A later form submission from the same person does not restart contact.
    capture(session, registry, company, now=T0 + timedelta(days=11))
    assert [m.status_reason for m in messages(session)[1:]] == ["opted out"]


def test_stop_reply_opts_out_and_any_other_reply_opens_a_task(session, registry, company, outreach):
    capture(session, registry, company)
    capture(session, registry, company, email="two@example.com", phone="972-555-0111")
    assert outreach.record_reply(session, company.id, "+19725550111", " stop. ") == "opted_out"
    assert outreach.record_reply(session, company.id, "pat@example.com", "Yes, call me at 3") == "task_opened"
    assert outreach.record_reply(session, company.id, "stranger@example.com", "hi") == "unknown_sender"
    session.commit()
    bus.run_cycle(session, registry, T0 + HOUR)
    assert {s.address for s in session.scalars(select(Suppression))} == {"two@example.com", "+19725550111"}
    assert sorted(e.stop_reason for e in session.scalars(select(Enrolment))) == ["opted out", "replied"]
    task = session.scalars(select(Task).where(Task.kind == "reply")).one()
    assert task.title == "Reply from Pat Example: Yes, call me at 3"
    assert session.scalars(select(Event).where(Event.type == "outreach.replied")).one()
    bus.run_cycle(session, registry, T0 + timedelta(days=10))
    assert len(messages(session)) == 2


def test_sequence_stands_down_when_a_person_takes_the_lead(session, registry, company):
    capture(session, registry, company)
    registry.get("crm").set_stage(session, session.scalars(select(Lead)).one(), "contacted", actor="owner")
    session.commit()
    bus.run_cycle(session, registry, T0 + timedelta(days=5))
    assert session.scalars(select(Enrolment)).one().stop_reason == "lead moved to contacted"
    assert len(messages(session)) == 1


def test_hard_bounce_closes_one_address_and_a_complaint_closes_the_person(session, registry, company, outreach):
    capture(session, registry, company)
    capture(session, registry, company, email="two@example.com", phone="972-555-0111")
    first, second = messages(session)
    outreach.record_bounce(session, first.id, "hard")
    outreach.record_bounce(session, second.id, "complaint")
    session.commit()
    bus.run_cycle(session, registry, T0 + HOUR)
    assert {s.address: s.reason for s in session.scalars(select(Suppression))} == {
        "pat@example.com": "hard_bounce", "two@example.com": "complaint", "+19725550111": "complaint"}
    with pytest.raises(ValueError):
        outreach.record_bounce(session, first.id, "soft")


def test_templates_must_carry_their_legal_parts():
    validate_template("email", "s", "x {unsubscribe_url} {postal_address}")
    validate_template("sms", None, "Reply STOP to opt out")
    for args in (("email", "s", "no link {postal_address}"), ("email", "s", "{unsubscribe_url} no address"),
                 ("email", None, "{unsubscribe_url} {postal_address}"), ("sms", None, "hello"), ("fax", None, "x")):
        with pytest.raises(ValueError):
            validate_template(*args)


def test_live_sending_refuses_unapproved_wording_and_a_missing_postal_address(session, registry, company,
                                                                              outreach):
    sent = []

    class Live:
        live = True

        def send(self, message):
            sent.append(message.to_address)
            return "live-1"

    outreach.connector = Live()
    capture(session, registry, company)
    assert messages(session)[0].status_reason == "template has no named approver" and sent == []
    t = outreach.template(session, company.id, "lead_welcome")
    outreach.save_template(session, company.id, t.key, t.channel, t.subject, t.body, approved_by="Counsel A",
                           actor="owner")
    capture(session, registry, company, email="two@example.com", phone=None)
    assert messages(session)[1].status_reason == "company postal address is not set" and sent == []
    assert messages(session)[1].status == "queued"  # held, not lost: the owner can still fix it
    set_setting(session, company.id, "company_postal_address", "1 Main St, Dallas, TX 75201", actor="owner")
    capture(session, registry, company, email="three@example.com", phone=None)
    assert messages(session)[2].status_reason == "the public web address (https) is not set" and sent == []
    set_setting(session, company.id, "public_base_url", "https://loans.example.com", actor="owner")
    bus.run_cycle(session, registry, T0 + timedelta(minutes=31))
    assert sorted(sent) == ["three@example.com", "two@example.com"]
    two = messages(session)[1]
    assert "1 Main St, Dallas" in two.body and "https://loans.example.com/u/" in two.body
    assert "example.invalid" not in two.body + str(two.headers)
    assert messages(session)[2].sandbox is False


def test_a_message_held_for_a_missing_setting_is_dropped_after_three_days(session, registry, company, outreach):
    class Live:
        live = True

        def send(self, message):
            raise AssertionError("must not send")

    outreach.connector = Live()
    t = outreach.template(session, company.id, "lead_welcome")
    outreach.save_template(session, company.id, t.key, t.channel, t.subject, t.body, approved_by="Counsel A",
                           actor="owner")
    capture(session, registry, company, email="late@example.com", phone=None)
    assert messages(session)[0].status == "queued"
    bus.run_cycle(session, registry, T0 + timedelta(days=3, hours=1))
    m = messages(session)[0]
    assert m.status == "cancelled" and m.status_reason.startswith("held over 3 days")


def test_a_failing_connector_is_retried_not_lost(session, registry, company, outreach):
    class Flaky:
        live = False
        calls = 0

        def send(self, message):
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise ConnectionError("provider down")
            return "ok"

    outreach.connector = Flaky()
    assert capture(session, registry, company)["ticks"]["outreach"]["held"] == 1
    assert bus.run_cycle(session, registry, T0 + timedelta(minutes=31))["ticks"]["outreach"]["sent"] == 1


# -- self-checks across the two pods --------------------------------------
def test_queued_message_to_an_opted_out_address_is_found_and_cancelled(session, registry, company, outreach):
    capture(session, registry, company)
    day1 = T0 + timedelta(days=1)
    bus.run_cycle(session, registry, day1)  # text queued, held for contact hours
    session.add(Suppression(company_id=company.id, address="+12145550100", contact_id=None, reason="manual",
                            source="import", created_at=day1))  # recorded without the event
    session.commit()
    out = sentinel.run_checks(session, registry, day1)
    assert out["auto_corrected"] == 1 and out["escalated"] == 0
    assert messages(session)[1].status == "cancelled"


def test_message_sent_after_an_opt_out_is_escalated(session, registry, company):
    capture(session, registry, company)
    session.add(Suppression(company_id=company.id, address="pat@example.com", contact_id=None,
                            reason="manual", source="import", created_at=T0 - HOUR))
    session.commit()
    assert sentinel.run_checks(session, registry, T0)["escalated"] == 1
    assert "after the recipient opted out" in session.scalars(select(Task).where(Task.kind == "fault")).one().title


def test_stuck_messages_are_sent_by_the_self_check(session, registry, company, outreach):
    capture(session, registry, company)
    m = messages(session)[0]
    m.status, m.sent_at = "queued", None  # as if the worker died before sending
    session.commit()
    early = sentinel.run_checks(session, registry, T0 + HOUR)
    assert (early["auto_corrected"], early["escalated"]) == (0, 0), "not stuck yet"
    out = sentinel.run_checks(session, registry, T0 + timedelta(hours=37))
    assert out["auto_corrected"] == 1 and messages(session)[0].status == "sent"


def test_sequence_over_the_complaint_limit_is_paused(session, registry, company, outreach):
    for i in range(20):
        capture(session, registry, company, email=f"p{i}@example.com", phone=None)
    for m in messages(session)[:2]:
        outreach.record_bounce(session, m.id, "hard")
    session.commit()
    out = sentinel.run_checks(session, registry, T0 + HOUR)
    assert out["auto_corrected"] == 1
    assert get_setting(session, company.id, "outreach_paused_sequences") == ["new_lead"]
    assert session.scalars(select(Task).where(Task.kind == "sequence_paused")).one()
    capture(session, registry, company, email="later@example.com", phone=None, now=T0 + 2 * HOUR)
    assert len(messages(session)) == 20, "a paused sequence sends nothing"


def test_weekly_review_reports_templates_and_what_blocks_live_sending(session, registry, company, outreach):
    capture(session, registry, company)
    findings = outreach.optimize(session, T0 + HOUR)
    assert findings[0] == {"kind": "messages_by_template", "window_days": 7,
                           "rows": [["lead_welcome", 1, "sent", 1]]}
    details = [f["detail"] for f in findings if f["kind"] == "proposal"]
    assert any("no named approver" in d for d in details) and any("postal address" in d for d in details)
