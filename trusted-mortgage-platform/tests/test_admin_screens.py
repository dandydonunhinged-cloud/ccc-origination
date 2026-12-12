import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tmap.app import create_app
from tmap.kernel import crypto
from tmap.kernel.db import utcnow
from tmap.kernel.models import AuditLog, Task
from tmap.pods.access import pod as access_pod
from tmap.pods.access.pod import totp_code, totp_step
from tmap.pods.compliance.pod import Suppression
from tmap.pods.crm.pod import Lead
from tmap.pods.outreach.pod import Message
from tmap.pods.prospecting.pod import Prospect

from .conftest import license_consumer

PW = "correct horse battery"
LEAD = dict(full_name="Pat Example", email="pat@example.com", state="TX", segment="investor",
            credit_range="740+", consent_email=True)

ADMIN_PAGES = ["/admin", "/admin/leads", "/admin/leads/1", "/admin/tasks", "/admin/prospects",
               "/admin/prospects/1", "/admin/outreach", "/admin/compliance", "/admin/system",
               "/admin/second-factor"]


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setitem(access_pod.SCRYPT, "n", 2**10)


@pytest.fixture
def access(registry):
    return registry.get("access")


@pytest.fixture
def owner(session, company, access):
    user = access.create_user(session, company.id, email="owner@example.com", full_name="The Owner", password=PW)
    session.commit()
    return user


@pytest.fixture
def viewer(session, company, access):
    user = access.create_user(session, company.id, email="viewer@example.com", full_name="V", password=PW,
                              role="viewer")
    session.commit()
    return user


def new_client(factory, registry):
    return TestClient(create_app(factory, registry), base_url="https://testserver", follow_redirects=False)


@pytest.fixture
def client(factory, registry):
    return new_client(factory, registry)


def token(r) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', r.text).group(1)


def login(client, user, enrol=True):
    r = client.post("/admin/sign-in", data={"email": user.email, "password": PW})
    assert r.status_code == 303 and r.headers["location"] == "/admin/second-factor"
    page = client.get("/admin/second-factor")
    assert page.status_code == 200
    if enrol:
        secret = re.search(r"<code>([A-Z2-7]{32})</code>", page.text).group(1)
        r = client.post("/admin/second-factor", data={"csrf_token": token(page),
                                                      "code": totp_code(secret, totp_step(utcnow()))})
        assert r.status_code == 303 and r.headers["location"] == "/admin"
    return page


def csrf(client) -> str:
    return token(client.get("/admin"))


def post(client, path, **data):
    return client.post(path, data={"csrf_token": csrf(client), **data})


@pytest.fixture
def owner_client(client, owner):
    login(client, owner)
    return client


def make_lead(client, **over):
    assert client.post("/api/leads", json={**LEAD, **over}).status_code == 202


# -- sign-in -----------------------------------------------------------------
def test_sign_in_page_renders(client):
    r = client.get("/admin/sign-in")
    assert r.status_code == 200 and 'name="email"' in r.text and 'name="password"' in r.text \
        and 'name="code"' in r.text


def test_wrong_password_and_unknown_account_get_the_same_generic_401(client, owner):
    a = client.post("/admin/sign-in", data={"email": owner.email, "password": "wrong password!!"})
    b = client.post("/admin/sign-in", data={"email": "nobody@example.com", "password": "wrong password!!"})
    assert a.status_code == b.status_code == 401
    assert a.text == b.text and "Sign-in failed." in a.text
    assert "set-cookie" not in a.headers


def test_sign_in_forces_second_factor_then_opens_the_dashboard(client, owner):
    r = client.post("/admin/sign-in", data={"email": owner.email.upper(), "password": PW})
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=strict" in cookie
    for path in ("/admin", "/admin/leads", "/admin/system"):
        assert client.get(path).headers["location"] == "/admin/second-factor"
    page = client.get("/admin/second-factor")
    secret = re.search(r"<code>([A-Z2-7]{32})</code>", page.text).group(1)
    assert "otpauth://totp/" in page.text and secret in page.text
    assert client.get("/admin/second-factor").text.count(secret) == page.text.count(secret), "same secret on reload"
    bad = client.post("/admin/second-factor", data={"csrf_token": token(page), "code": "000000"})
    assert bad.status_code == 400
    ok = client.post("/admin/second-factor", data={"csrf_token": token(page),
                                                   "code": totp_code(secret, totp_step(utcnow()))})
    assert ok.headers["location"] == "/admin"
    dash = client.get("/admin")
    assert dash.status_code == 200 and "owner@example.com (owner)" in dash.text
    assert client.get("/admin/second-factor").headers["location"] == "/admin"


@pytest.mark.parametrize("path", ADMIN_PAGES)
def test_unauthenticated_pages_redirect_to_sign_in(client, path):
    r = client.get(path)
    assert r.status_code == 303 and r.headers["location"] == "/admin/sign-in"


def test_unauthenticated_posts_redirect_too(client):
    for path in ("/admin/sign-out", "/admin/tasks/1/done", "/admin/compliance/markets"):
        assert client.post(path, data={}).headers["location"] == "/admin/sign-in"


def test_cross_origin_sign_in_is_refused(client, owner):
    for headers in ({"Origin": "https://evil.example"}, {"Referer": "https://evil.example/x"}, {"Origin": "null"}):
        r = client.post("/admin/sign-in", data={"email": owner.email, "password": PW}, headers=headers)
        assert r.status_code == 403 and "set-cookie" not in r.headers
    same = client.post("/admin/sign-in", data={"email": owner.email, "password": PW},
                       headers={"Origin": "https://testserver"})
    assert same.status_code == 303


def test_sign_out_ends_the_session(owner_client):
    r = post(owner_client, "/admin/sign-out")
    assert r.headers["location"] == "/admin/sign-in"
    assert owner_client.get("/admin").headers["location"] == "/admin/sign-in"


# -- pages are private and non-indexable ---------------------------------------
def test_every_page_is_no_store_and_noindex(owner_client, factory, registry):
    make_lead(owner_client)
    for path in ["/admin", "/admin/leads", "/admin/leads/1", "/admin/tasks", "/admin/prospects",
                 "/admin/outreach", "/admin/compliance", "/admin/system", "/admin/leads/999"]:
        r = owner_client.get(path)
        assert r.headers["cache-control"] == "no-store", path
        assert '<meta name="robots" content="noindex, nofollow">' in r.text, path
        assert "<script" not in r.text and "http://" not in r.text.replace("http://www.w3.org", "")
    anon = new_client(factory, registry)
    for path in ("/admin", "/admin/sign-in"):
        assert anon.get(path).headers["cache-control"] == "no-store"
    assert 'content="noindex, nofollow"' in anon.get("/admin/sign-in").text
    assert owner_client.get("/admin/leads/999").status_code == 404


# -- anti-forgery --------------------------------------------------------------
def test_posts_need_the_csrf_token(owner_client, session):
    make_lead(owner_client)
    lead_id = session.scalars(select(Lead)).one().id
    path = f"/admin/leads/{lead_id}/stage"
    assert owner_client.post(path, data={"stage": "contacted"}).status_code == 403
    assert owner_client.post(path, data={"stage": "contacted", "csrf_token": "wrong"}).status_code == 403
    session.expire_all()
    assert session.scalars(select(Lead)).one().stage == "new"
    assert owner_client.post(path, data={"stage": "contacted", "csrf_token": csrf(owner_client)}).status_code == 303
    session.expire_all()
    assert session.scalars(select(Lead)).one().stage == "contacted"


# -- leads ---------------------------------------------------------------------
def test_lead_page_changes_stage_and_shows_the_audit_entry(owner_client, session):
    make_lead(owner_client)
    lead = session.scalars(select(Lead)).one()
    page = owner_client.get(f"/admin/leads/{lead.id}")
    assert page.status_code == 200 and "Pat Example" in page.text and "pat@example.com" in page.text
    assert "market is switched on" in page.text and "Call new lead" in page.text
    for allowed in ("contacted", "lost", "referred"):
        assert f'name="stage" value="{allowed}"' in page.text
    assert 'value="qualified"' not in page.text and 'value="application"' not in page.text
    assert post(owner_client, f"/admin/leads/{lead.id}/stage", stage="application").status_code == 409
    r = post(owner_client, f"/admin/leads/{lead.id}/stage", stage="contacted")
    assert r.headers["location"] == f"/admin/leads/{lead.id}?msg=stage"
    after = owner_client.get(r.headers["location"])
    assert "Stage changed." in after.text and "owner@example.com" in after.text and "contacted" in after.text
    assert 'name="stage" value="qualified"' in after.text
    assert any(a.entity == "lead" and a.action == "stage" for a in session.scalars(select(AuditLog)))
    session.expire_all()
    assert session.scalars(select(Lead)).one().stage == "contacted"


def test_leads_list_filters(owner_client):
    make_lead(owner_client)
    make_lead(owner_client, email="oh@example.com", full_name="Ohio Person", state="OH")
    page = owner_client.get("/admin/leads")
    assert "Pat Example" in page.text and "Ohio Person" in page.text
    assert "Ohio Person" not in owner_client.get("/admin/leads?route=pipeline").text
    only = owner_client.get("/admin/leads?route=hold")
    assert "Ohio Person" in only.text and "Pat Example" not in only.text
    assert "Pat Example" not in owner_client.get("/admin/leads?stage=lost").text


def test_names_from_the_public_are_escaped(owner_client):
    evil = "<script>alert(1)</script>"
    make_lead(owner_client, full_name=evil)
    for path in ("/admin/leads", "/admin/leads/1", "/admin/tasks", "/admin"):
        text = owner_client.get(path).text
        assert evil not in text and "<script" not in text, path
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in owner_client.get("/admin/leads").text


# -- tasks ---------------------------------------------------------------------
def test_task_can_be_marked_done(owner_client, session):
    make_lead(owner_client)
    task = session.scalars(select(Task)).one()
    page = owner_client.get("/admin/tasks")
    assert "Call new lead" in page.text and f"/admin/tasks/{task.id}/done" in page.text
    assert post(owner_client, f"/admin/tasks/{task.id}/done").headers["location"] == "/admin/tasks?msg=task"
    session.expire_all()
    assert session.get(Task, task.id).done_at is not None
    assert "Call new lead" not in owner_client.get("/admin/tasks").text
    assert post(owner_client, "/admin/tasks/9999/done").status_code == 404


def test_overdue_tasks_are_highlighted_on_the_dashboard(owner_client, session, company):
    session.add(Task(company_id=company.id, pod="x", kind="k", title="Late one", due_at=utcnow().replace(year=2020)))
    session.commit()
    assert 'class="tile warn"' in owner_client.get("/admin").text
    assert 'class="overdue"' in owner_client.get("/admin/tasks").text


def test_dashboard_counts(owner_client):
    make_lead(owner_client)
    text = owner_client.get("/admin").text
    assert "<b>1</b><a href=\"/admin/leads\">New leads today" in text
    for label in ("Open tasks", "Overdue tasks", "Messages sent", "New prospects", "Open faults"):
        assert label in text


# -- prospects -----------------------------------------------------------------
def test_pasted_csv_creates_prospects(owner_client, session):
    csv_text = "Name,Email,Phone\r\nAnn A,ann@example.com,214-555-0101\r\nBob B,bob@example.com,\r\n"
    r = post(owner_client, "/admin/prospects/import", name="Dallas <b>owners</b>", segment="investor", csv=csv_text)
    assert r.status_code == 303 and r.headers["location"].endswith("?msg=import")
    assert sorted(p.email for p in session.scalars(select(Prospect))) == ["ann@example.com", "bob@example.com"]
    page = owner_client.get(r.headers["location"])
    assert "Ann A" in page.text and "Import finished." in page.text and "<b>owners</b>" not in page.text
    listing = owner_client.get("/admin/prospects")
    assert "2 of 2" in listing.text and "ready" in listing.text
    assert post(owner_client, "/admin/prospects/import", name="x", segment="bogus", csv="a").status_code == 422
    big = owner_client.post("/admin/prospects/import",
                            data={"csrf_token": csrf(owner_client), "name": "x", "segment": "investor",
                                  "csv": "Name\n" + "a" * 3_000_000})
    assert big.status_code == 413


# -- compliance ----------------------------------------------------------------
def test_suppression_from_the_screen_stops_outreach(owner_client, session):
    r = post(owner_client, "/admin/compliance/suppress", address="  Pat@Example.COM ")
    assert r.headers["location"] == "/admin/compliance?msg=suppress"
    row = session.scalars(select(Suppression)).one()
    assert (row.address, row.source, row.reason) == ("pat@example.com", "owner@example.com", "manual")
    assert "pat@example.com" in owner_client.get("/admin/compliance").text
    make_lead(owner_client)
    msg = session.scalars(select(Message)).one()
    assert (msg.status, msg.status_reason) == ("cancelled", "opted out")


def test_suppression_normalises_phones_and_rejects_junk(owner_client, session):
    post(owner_client, "/admin/compliance/suppress", address="(214) 555-0100")
    assert session.scalars(select(Suppression)).one().address == "+12145550100"
    assert post(owner_client, "/admin/compliance/suppress", address="not an address").status_code == 422
    assert post(owner_client, "/admin/compliance/suppress", address="123").status_code == 422


def test_owner_changes_markets_and_wording_and_records_review(owner_client, session, access, company, registry):
    refused = post(owner_client, "/admin/compliance/markets", markets="tx investor\nOK, consumer\n")
    assert refused.status_code in (400, 422) and "licence" in refused.text
    license_consumer(session, registry, company, state="OK")
    session.commit()
    r = post(owner_client, "/admin/compliance/markets", markets="tx investor\nOK, consumer\n")
    assert r.headers["location"].endswith("msg=markets")
    session.expire_all()
    assert access.markets(session, company.id) == [{"state": "TX", "segment": "investor"},
                                                   {"state": "OK", "segment": "consumer"}]
    assert post(owner_client, "/admin/compliance/markets", markets="Texas investor").status_code == 422
    assert post(owner_client, "/admin/compliance/markets", markets="TX").status_code == 422
    make_lead(owner_client, state="OK", segment="consumer")
    assert session.scalars(select(Lead)).one().route == "pipeline"

    assert post(owner_client, "/admin/compliance/wording", key="sms_consent", text="We text you.",
                approved_by="").status_code == 422
    post(owner_client, "/admin/compliance/wording", key="sms_consent", text="We text you.", approved_by="Counsel A")
    post(owner_client, "/admin/compliance/wording", key="sms_consent", text="We text you less.", approved_by="Counsel A")
    page = owner_client.get("/admin/compliance")
    assert "We text you less." in page.text and "Counsel A" in page.text
    assert registry.get("compliance").wording(session, company.id, "sms_consent").version == 2

    assert "No review recorded yet." in page.text
    post(owner_client, "/admin/compliance/review")
    assert "Last recorded by owner@example.com" in owner_client.get("/admin/compliance").text


# -- roles ---------------------------------------------------------------------
def test_viewer_sees_no_write_buttons_and_is_refused_writes(factory, registry, viewer, session, access):
    owner = access.create_user(session, viewer.company_id, email="owner@example.com", full_name="O", password=PW)
    session.commit()
    boss = new_client(factory, registry)
    login(boss, owner)
    make_lead(boss)
    c = new_client(factory, registry)
    login(c, viewer)
    lead_id = session.scalars(select(Lead)).one().id
    task_id = session.scalars(select(Task)).one().id

    assert "(viewer)" in c.get("/admin").text and "Open faults" not in c.get("/admin").text
    lead_page = c.get(f"/admin/leads/{lead_id}")
    assert lead_page.status_code == 200 and "Move to" not in lead_page.text and "/stage" not in lead_page.text
    assert "/done" not in c.get("/admin/tasks").text
    prospects = c.get("/admin/prospects")
    assert prospects.status_code == 200 and "Import a list" not in prospects.text
    compliance = c.get("/admin/compliance")
    assert compliance.status_code == 200
    for hidden in ("Add to the list", "Save markets", "Publish new version", "Record that counsel"):
        assert hidden not in compliance.text
    assert "/admin/system" not in c.get("/admin").text and c.get("/admin/system").status_code == 403

    for path, data in [(f"/admin/leads/{lead_id}/stage", {"stage": "contacted"}),
                       (f"/admin/tasks/{task_id}/done", {}),
                       ("/admin/prospects/import", {"name": "x", "segment": "investor", "csv": "Name\nA"}),
                       ("/admin/compliance/suppress", {"address": "a@b.co"}),
                       ("/admin/compliance/markets", {"markets": ""}),
                       ("/admin/compliance/wording", {"key": "k", "text": "t", "approved_by": "me"}),
                       ("/admin/compliance/review", {})]:
        assert post(c, path, **data).status_code == 403, path
    session.expire_all()
    assert session.scalars(select(Lead)).one().stage == "new" and not session.scalars(select(Suppression)).all()


def test_processor_may_work_leads_but_not_owner_actions(factory, registry, session, company, access):
    user = access.create_user(session, company.id, email="proc@example.com", full_name="P", password=PW,
                              role="processor")
    session.commit()
    c = new_client(factory, registry)
    login(c, user)
    assert c.get("/admin/system").status_code == 200
    assert post(c, "/admin/compliance/suppress", address="a@b.co").status_code == 303
    assert post(c, "/admin/compliance/markets", markets="TX investor").status_code == 403
    assert post(c, "/admin/compliance/review").status_code == 403


def test_system_page_lists_faults_and_reviews(owner_client, session):
    from tmap.kernel.models import Fault, OptimizationRun
    session.add(Fault(pod="crm", check_name="leads_without_task", detail="<i>2 leads</i>"))
    session.add(OptimizationRun(pod="crm", findings=[{"kind": "x"}]))
    session.commit()
    text = owner_client.get("/admin/system").text
    assert "leads_without_task" in text and "&lt;i&gt;2 leads&lt;/i&gt;" in text and "Pending:" in text
    assert "crm" in text and "&quot;kind&quot;" in text


def test_sign_in_failure_is_recorded(client, owner, session):
    from tmap.pods.access.pod import SignInAttempt
    client.post("/admin/sign-in", data={"email": owner.email, "password": "wrong password!!"})
    session.expire_all()
    assert [a.reason for a in session.scalars(select(SignInAttempt))] == ["bad_password"]
