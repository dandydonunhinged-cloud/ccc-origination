import base64
import hashlib
import hmac
import smtplib
from datetime import timedelta
from urllib.parse import urlencode

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from scripts import send_test_message
from tmap import bootstrap
from tmap.app import create_app
from tmap.kernel import bus
from tmap.kernel.messaging import (LiveConnector, SendError, SmtpConfig, SmtpMailer, TwilioSms, connector_from_env,
                                   smtp_from_env, twilio_from_env, verify_twilio_signature)
from tmap.pods.compliance.pod import Suppression
from tmap.pods.outreach.pod import Message, OutreachPod, SandboxConnector, Template
from tmap.pods.portal.pod import PortalPod, SandboxMailer

from .conftest import T0
from .test_outreach_compliance import capture

CONFIG = SmtpConfig("smtp.example.com", 587, "apikey", "s3cret-pass", "Trusted <hello@example.com>")
ENV = {"TMAP_LIVE_MESSAGING": "1", "TMAP_SMTP_HOST": "smtp.example.com", "TMAP_SMTP_USER": "u",
       "TMAP_SMTP_PASSWORD": "p", "TMAP_MAIL_FROM": "hello@example.com",
       "TMAP_TWILIO_ACCOUNT_SID": "ACtest", "TMAP_TWILIO_AUTH_TOKEN": "tok", "TMAP_SMS_FROM": "+12145550199"}


class FakeSMTP:
    instances: list = []
    tls = True

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.timeout, self.calls, self.sent = host, port, timeout, [], []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def ehlo(self):
        self.calls.append("ehlo")

    def starttls(self, context=None):
        if not FakeSMTP.tls:
            raise smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server.")
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append("login")

    def send_message(self, msg):
        self.calls.append("send")
        self.sent.append(msg)


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSMTP.instances, FakeSMTP.tls = [], True
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


def test_smtp_starts_tls_before_login_and_sets_headers(fake_smtp):
    mid = SmtpMailer(CONFIG).send("pat@example.com", "Hi", "Body", headers={"X-Thing": "1", "From": "evil@x.com"},
                                  unsubscribe_url="https://tmat.example/api/unsubscribe/tok")
    smtp = fake_smtp.instances[0]
    assert smtp.calls == ["ehlo", "starttls", "ehlo", "login", "send"] and smtp.timeout == 15
    msg = smtp.sent[0]
    assert msg["From"] == CONFIG.sender and msg["To"] == "pat@example.com" and msg["Message-ID"] == mid
    assert mid.endswith("@example.com>") and msg["X-Thing"] == "1"
    assert msg["List-Unsubscribe"] == "<https://tmat.example/api/unsubscribe/tok>"
    assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


def test_smtp_refuses_without_tls_and_never_logs_in(fake_smtp):
    fake_smtp.tls = False
    with pytest.raises(SendError, match="STARTTLS") as exc:
        SmtpMailer(CONFIG).send("pat@example.com", "Hi", "Body")
    assert "s3cret-pass" not in str(exc.value)
    assert "login" not in fake_smtp.instances[0].calls and not fake_smtp.instances[0].sent


def test_smtp_port_465_uses_ssl_without_starttls(fake_smtp):
    SmtpMailer(SmtpConfig("h", 465, "u", "p", "a@example.com")).send("b@example.com", "s", "b")
    assert fake_smtp.instances[0].calls == ["login", "send"]


def test_smtp_failure_is_a_send_error_without_secrets(fake_smtp, monkeypatch):
    monkeypatch.setattr(FakeSMTP, "login", lambda self, u, p: (_ for _ in ()).throw(
        smtplib.SMTPAuthenticationError(535, b"bad s3cret-pass")))
    with pytest.raises(SendError) as exc:
        SmtpMailer(CONFIG).send("pat@example.com", "Hi", "Body")
    assert "s3cret-pass" not in str(exc.value) and "s3cret-pass" not in repr(CONFIG)


def twilio(handler, **kw):
    return TwilioSms("ACtest", "tok", from_number="+12145550199",
                     client=httpx.Client(transport=httpx.MockTransport(handler)), **kw)


def test_twilio_posts_form_with_basic_auth_and_returns_sid():
    seen = {}

    def handler(request):
        seen["url"], seen["auth"], seen["form"] = str(request.url), request.headers["authorization"], request.content
        return httpx.Response(201, json={"sid": "SM123"})

    assert twilio(handler).send("+12145550100", "Hello") == "SM123"
    assert seen["url"] == "https://api.twilio.com/2010-04-01/Accounts/ACtest/Messages.json"
    assert seen["auth"] == "Basic " + base64.b64encode(b"ACtest:tok").decode()
    assert seen["form"] == b"To=%2B12145550100&Body=Hello&From=%2B12145550199"


def test_twilio_messaging_service_replaces_from():
    sms = TwilioSms("ACtest", "tok", messaging_service_sid="MG1", client=httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(201, json={"sid": "SM1", "body": r.content.decode()}))))
    assert sms.send("+12145550100", "x") == "SM1"
    with pytest.raises(ValueError):
        TwilioSms("ACtest", "tok")


def test_twilio_refuses_bad_numbers_and_reports_errors_without_secrets():
    called = []
    sms = twilio(lambda r: called.append(1) or httpx.Response(201, json={"sid": "x"}))
    for bad in ("214-555-0100", "2145550100", "", "+0123"):
        with pytest.raises(SendError, match="E.164"):
            sms.send(bad, "x")
    assert not called
    err = twilio(lambda r: httpx.Response(400, json={"code": 21211, "message": "Invalid 'To' Phone Number"}))
    with pytest.raises(SendError, match="21211") as exc:
        err.send("+12145550100", "x")
    assert "tok" not in str(exc.value)

    def boom(request):
        raise httpx.ConnectError("no route", request=request)
    with pytest.raises(SendError, match="ConnectError"):
        twilio(boom).send("+12145550100", "x")


def test_from_env_needs_the_switch_and_every_variable():
    assert smtp_from_env({k: v for k, v in ENV.items() if k != "TMAP_LIVE_MESSAGING"}) is None
    assert twilio_from_env({k: v for k, v in ENV.items() if k != "TMAP_LIVE_MESSAGING"}) is None
    assert smtp_from_env({**ENV, "TMAP_LIVE_MESSAGING": "0"}) is None
    for name in ("TMAP_SMTP_HOST", "TMAP_SMTP_USER", "TMAP_SMTP_PASSWORD", "TMAP_MAIL_FROM"):
        assert smtp_from_env({k: v for k, v in ENV.items() if k != name}) is None
    for name in ("TMAP_TWILIO_ACCOUNT_SID", "TMAP_TWILIO_AUTH_TOKEN", "TMAP_SMS_FROM"):
        assert twilio_from_env({k: v for k, v in ENV.items() if k != name}) is None
    assert twilio_from_env({**ENV, "TMAP_SMS_FROM": "2145550199"}) is None
    assert smtp_from_env(ENV).config.port == 587 and twilio_from_env(ENV) is not None
    assert connector_from_env({}) is None and connector_from_env(ENV).live is True


def test_default_construction_is_sandbox(registry, monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)
    reg = bootstrap.build_registry()
    assert isinstance(reg.get("outreach").connector, SandboxConnector) and not reg.get("outreach").connector.live
    assert isinstance(reg.get("portal").mailer, SandboxMailer)
    assert isinstance(registry.get("partners").mailer, SandboxMailer)
    live = bootstrap.build_registry(ENV)
    assert isinstance(live.get("outreach").connector, LiveConnector)
    assert isinstance(live.get("portal").mailer, SmtpMailer) and isinstance(live.get("partners").mailer, SmtpMailer)
    assert isinstance(live.get("outreach"), OutreachPod) and isinstance(live.get("portal"), PortalPod)


# -- live connector inside the outreach pod -------------------------------------------------
class Recorder:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def send(self, *a, **kw):
        self.calls.append((a, kw))
        if self.fail:
            raise SendError("provider down")
        return "<id@example.com>" if len(a) == 3 else "SM9"


def approve_all(session, company, outreach, base=True):
    for key in ("lead_welcome", "lead_checkin_sms", "lead_followup"):
        t = outreach.template(session, company.id, key)
        outreach.save_template(session, company.id, key, t.channel, t.subject, t.body, "Counsel", "tester")
    from tmap.kernel.models import set_setting
    set_setting(session, company.id, "company_postal_address", "1 Main St, Dallas TX", actor="tester")
    if base:
        set_setting(session, company.id, "public_base_url", "https://tmat.example", actor="tester")
    session.commit()


def test_live_connector_routes_by_channel_and_failure_leaves_message_queued(session, registry, company):
    outreach = registry.get("outreach")
    mailer, sms = Recorder(fail=True), Recorder()
    outreach.connector = LiveConnector(mailer, sms)
    approve_all(session, company, outreach)
    capture(session, registry, company)
    m = session.scalars(select(Message)).one()
    assert m.channel == "email" and m.sandbox is False
    assert (m.status, m.status_reason) == ("queued", "send failed: SendError('provider down')")
    assert m.send_after == T0 + timedelta(minutes=30) and m.provider_id is None
    assert m.headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    mailer.fail = False  # provider recovers: the same message goes out on the next pass
    bus.run_cycle(session, registry, T0 + timedelta(minutes=31))
    session.expire_all()
    m = session.scalars(select(Message)).one()
    assert (m.status, m.provider_id) == ("sent", "<id@example.com>")
    args, kw = mailer.calls[-1]
    assert args[0] == "pat@example.com" and kw["headers"]["List-Unsubscribe"].startswith("<")
    bus.run_cycle(session, registry, T0 + timedelta(days=1, hours=1))
    bus.run_cycle(session, registry, T0 + timedelta(days=2))
    session.expire_all()
    text = session.scalars(select(Message).where(Message.channel == "sms")).one()
    assert (text.status, text.provider_id) == ("sent", "SM9") and sms.calls[0][0] == ("+12145550100", text.body)


def test_live_connector_keeps_refusals_and_unconfigured_channel_stays_queued(session, registry, company):
    outreach = registry.get("outreach")
    outreach.connector = LiveConnector(None, None)
    capture(session, registry, company)  # templates are unapproved
    m = session.scalars(select(Message)).one()
    assert m.status == "cancelled" and m.status_reason == "template has no named approver"
    approve_all(session, company, outreach)
    capture(session, registry, company, email="two@example.com", phone="972-555-0111")
    m = session.scalars(select(Message).where(Message.to_address == "two@example.com")).one()
    assert m.status == "queued" and "email sending is not configured" in m.status_reason
    assert session.scalars(select(Template).where(Template.approved_by.is_not(None))).first()


# -- inbound webhook ------------------------------------------------------------------------
PUBLIC = "https://tmat.example"


def sign(token, url, params):
    data = url + "".join(k + params[k] for k in sorted(params))
    return base64.b64encode(hmac.new(token.encode(), data.encode(), hashlib.sha1).digest()).decode()


@pytest.fixture
def hook(factory, registry, monkeypatch):
    monkeypatch.setenv("TMAP_TWILIO_AUTH_TOKEN", "tok")
    monkeypatch.setenv("TMAP_PUBLIC_URL", PUBLIC)
    return TestClient(create_app(factory, registry))


def post(client, params, signature):
    headers = {"X-Twilio-Signature": signature, "Content-Type": "application/x-www-form-urlencoded"}
    return client.post("/hooks/twilio/sms", content=urlencode(params), headers=headers)


def test_signed_stop_opts_the_contact_out(hook, session, registry, company):
    capture(session, registry, company)
    params = {"From": "+12145550100", "To": "+12145550199", "Body": "STOP", "MessageSid": "SM1"}
    r = post(hook, params, sign("tok", PUBLIC + "/hooks/twilio/sms", params))
    assert r.status_code == 200 and "<Response" in r.text
    session.expire_all()
    assert {s.address for s in session.scalars(select(Suppression))} == {"pat@example.com", "+12145550100"}


def test_signed_reply_opens_a_task(hook, session, registry, company):
    capture(session, registry, company)
    params = {"From": "+12145550100", "Body": "Call me at 3"}
    assert post(hook, params, sign("tok", PUBLIC + "/hooks/twilio/sms", params)).status_code == 200
    from tmap.kernel.models import Task
    session.expire_all()
    assert session.scalars(select(Task).where(Task.kind == "reply")).one().title.endswith("Call me at 3")


def test_webhook_rejects_bad_signature_and_unconfigured(hook, session, registry, company, monkeypatch):
    capture(session, registry, company)
    params = {"From": "+12145550100", "Body": "STOP"}
    good = sign("tok", PUBLIC + "/hooks/twilio/sms", params)
    assert post(hook, params, "bogus").status_code == 403
    assert post(hook, params, sign("other", PUBLIC + "/hooks/twilio/sms", params)).status_code == 403
    assert post(hook, params, sign("tok", "https://evil.example/hooks/twilio/sms", params)).status_code == 403
    assert post(hook, {**params, "Body": "hello"}, good).status_code == 403  # body changed after signing
    assert post(hook, params, "").status_code == 403
    session.expire_all()
    assert session.scalars(select(Suppression)).first() is None
    monkeypatch.delenv("TMAP_TWILIO_AUTH_TOKEN")
    assert post(hook, params, good).status_code == 403
    monkeypatch.setenv("TMAP_TWILIO_AUTH_TOKEN", "tok")
    monkeypatch.delenv("TMAP_PUBLIC_URL")
    assert post(hook, params, good).status_code == 403


def test_signature_helper_handles_repeated_fields():
    url, token = "https://x.example/h", "t"
    data = url + "a1" + "a2" + "b3"
    sig = base64.b64encode(hmac.new(b"t", data.encode(), hashlib.sha1).digest()).decode()
    assert verify_twilio_signature(token, url, {"b": ["3"], "a": ["2", "1"]}, sig)


# -- test-send script -----------------------------------------------------------------------
def test_send_test_message_script(fake_smtp, capsys):
    assert send_test_message.main(["--email", "me@example.com"], env={}) == 1
    assert "not configured" in capsys.readouterr().out
    assert send_test_message.main(["--email", "me@example.com"], env=ENV) == 0
    assert capsys.readouterr().out.startswith("sent: <")
    fake_smtp.tls = False
    assert send_test_message.main(["--email", "me@example.com"], env=ENV) == 1
    out = capsys.readouterr().out
    assert out.startswith("FAILED") and "p" != out.strip()
    assert send_test_message.main([], env=ENV) == 2
