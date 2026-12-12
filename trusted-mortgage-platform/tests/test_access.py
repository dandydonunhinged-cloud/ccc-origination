from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tmap.app import create_app
from tmap.kernel import crypto, sentinel
from tmap.kernel.models import AuditLog, Event, Task
from tmap.pods.access import pod as access_pod
from tmap.pods.access.pod import (Credential, SignInAttempt, SignInError, StaffSession, hash_password,
                                  totp_code, totp_step, verify_password)
from tmap.pods.crm.pod import Lead

from .conftest import T0, license_consumer

PW = "correct horse battery"
LEAD = dict(full_name="Pat Example", email="pat@example.com", state="TX", segment="investor",
            credit_range="740+", consent_email=True)


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setitem(access_pod.SCRYPT, "n", 2**10)  # fast hashing in tests only


@pytest.fixture
def access(registry):
    return registry.get("access")


@pytest.fixture
def owner(session, company, access):
    user = access.create_user(session, company.id, email="Owner@Example.com", full_name="The Owner",
                              password=PW, nmls_id="225597")
    session.commit()
    return user


def enrol(session, access, user, now=T0):
    secret = access.begin_totp(session, user, "Test Co")["secret"]
    assert access.confirm_totp(session, user, totp_code(secret, totp_step(now)), now)
    session.commit()
    return secret


def test_password_hashing():
    stored = hash_password(PW)
    assert PW not in stored and verify_password(PW, stored)
    assert not verify_password(PW + "x", stored) and not verify_password(PW, "garbage")
    with pytest.raises(ValueError):
        hash_password("short")


def test_totp_matches_the_published_test_vector():
    # RFC 6238 appendix B, SHA-1, time 59s -> 94287082; six digits are the last six.
    assert totp_code("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", 1) == "287082"


def test_sign_in_without_second_factor_is_limited_to_setting_one_up(session, company, access, owner):
    raw, staff = access.sign_in(session, company.id, "owner@example.com", PW, now=T0)
    assert staff.must_enrol and access.authenticate(session, raw, T0)[0].id == owner.id
    enrol(session, access, owner)
    assert staff.must_enrol is False


def test_second_factor_is_required_once_set_and_a_code_cannot_be_reused(session, company, access, owner):
    secret = enrol(session, access, owner)
    later = T0 + timedelta(minutes=5)
    with pytest.raises(SignInError):
        access.sign_in(session, company.id, owner.email, PW, None, now=later)
    with pytest.raises(SignInError):
        access.sign_in(session, company.id, owner.email, PW, "000000", now=later)
    code = totp_code(secret, totp_step(later))
    _, staff = access.sign_in(session, company.id, owner.email, PW, code, now=later)
    assert staff.must_enrol is False
    with pytest.raises(SignInError):
        access.sign_in(session, company.id, owner.email, PW, code, now=later)
    assert "code_reused" in [a.reason for a in session.scalars(select(SignInAttempt))]


def test_second_factor_secret_is_stored_encrypted(session, access, owner):
    secret = enrol(session, access, owner)
    stored = session.get(Credential, owner.id).totp_secret_enc
    assert secret not in stored and crypto.decrypt(stored) == secret


def test_account_locks_after_repeated_failures_then_unlocks(session, company, access, owner):
    for _ in range(access_pod.MAX_FAILURES):
        with pytest.raises(SignInError):
            access.sign_in(session, company.id, owner.email, "wrong password!!", now=T0)
    with pytest.raises(SignInError):
        access.sign_in(session, company.id, owner.email, PW, now=T0 + timedelta(minutes=1))
    assert session.scalars(select(SignInAttempt).order_by(SignInAttempt.id.desc())).first().reason == "locked"
    access.sign_in(session, company.id, owner.email, PW, now=T0 + timedelta(minutes=16))


def test_unknown_account_and_wrong_password_look_the_same(session, company, access, owner):
    errors = []
    for email, pw in (("nobody@example.com", PW), (owner.email, "wrong password!!")):
        with pytest.raises(SignInError) as e:
            access.sign_in(session, company.id, email, pw, now=T0)
        errors.append(str(e.value))
    assert errors == ["", ""]


def test_session_expires_and_sign_out_revokes(session, company, access, owner):
    raw, staff = access.sign_in(session, company.id, owner.email, PW, now=T0)
    session.commit()
    assert access.authenticate(session, raw, T0 + timedelta(hours=11))
    assert access.authenticate(session, raw, T0 + timedelta(hours=12)) is None
    assert access.authenticate(session, "not-a-token", T0) is None
    raw2, staff2 = access.sign_in(session, company.id, owner.email, PW, now=T0)
    access.sign_out(session, staff2, T0)
    assert access.authenticate(session, raw2, T0) is None
    assert raw not in staff.token_hash, "only a hash of the token is stored"


def test_self_checks_revoke_expired_sessions_and_flag_missing_second_factor(session, company, access,
                                                                            registry, owner):
    access.sign_in(session, company.id, owner.email, PW, now=T0)
    session.commit()
    out = sentinel.run_checks(session, registry, T0 + timedelta(days=1))
    assert out["auto_corrected"] == 1 and out["escalated"] == 1
    assert session.scalars(select(StaffSession)).one().revoked_at is not None
    assert "second factor" in session.scalars(select(Task).where(Task.kind == "fault")).one().title
    enrol(session, access, owner, T0 + timedelta(days=1))
    assert sentinel.run_checks(session, registry, T0 + timedelta(days=1, minutes=5))["escalated"] == 0


def test_weekly_review_reports_failed_sign_ins(session, company, access, owner):
    with pytest.raises(SignInError):
        access.sign_in(session, company.id, owner.email, "wrong password!!", now=T0)
    session.commit()
    assert access.optimize(session, T0 + timedelta(days=1)) == [
        {"kind": "failed_sign_ins_by_reason", "window_days": 7, "rows": [["bad_password", 1]]}]


# -- over HTTP -------------------------------------------------------------
@pytest.fixture
def client(factory, registry):
    return TestClient(create_app(factory, registry), base_url="https://testserver")


def sign_in_fully(client, session, access, owner):
    """Sign in, set up the second factor over the API, return the anti-forgery header."""
    r = client.post("/api/auth/sign-in", json={"email": owner.email, "password": PW})
    assert r.status_code == 200 and r.json()["must_enrol"] is True
    headers = {"x-csrf-token": r.json()["csrf_token"]}
    secret = client.post("/api/auth/second-factor/begin", headers=headers).json()["secret"]
    from tmap.kernel.db import utcnow
    code = totp_code(secret, totp_step(utcnow()))
    assert client.post("/api/auth/second-factor/confirm", json={"code": code}, headers=headers).status_code == 200
    return headers


def test_admin_api_refuses_anyone_not_signed_in(client):
    for path in ("/api/admin/leads", "/api/admin/tasks", "/api/admin/faults", "/api/admin/reviews",
                 "/api/admin/markets", "/api/auth/me"):
        assert client.get(path).status_code == 401, path
    assert client.post("/api/auth/sign-in", json={"email": "x@example.com", "password": "nope"}).status_code == 401


def test_session_cookie_is_locked_down(client, owner):
    r = client.post("/api/auth/sign-in", json={"email": owner.email, "password": PW})
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=strict" in cookie


def test_admin_is_closed_until_second_factor_is_set_up(client, owner):
    client.post("/api/auth/sign-in", json={"email": owner.email, "password": PW})
    assert client.get("/api/admin/leads").status_code == 403
    assert client.get("/api/auth/me").json()["must_enrol"] is True


def test_owner_signs_in_works_a_lead_and_closes_its_task(client, session, access, owner):
    client.post("/api/leads", json=LEAD)
    headers = sign_in_fully(client, session, access, owner)
    lead = client.get("/api/admin/leads").json()[0]
    assert (lead["name"], lead["route"], lead["stage"], lead["score"]) == ("Pat Example", "pipeline", "new", 50)

    assert client.post(f"/api/admin/leads/{lead['id']}/stage", json={"stage": "contacted"}).status_code == 403, \
        "a change without the anti-forgery token is refused"
    assert client.post(f"/api/admin/leads/{lead['id']}/stage", json={"stage": "application"},
                       headers=headers).status_code == 409
    assert client.post(f"/api/admin/leads/{lead['id']}/stage", json={"stage": "contacted"},
                       headers=headers).json() == {"id": lead["id"], "stage": "contacted"}

    task = client.get("/api/admin/tasks").json()[0]
    assert task["kind"] == "first_contact"
    assert client.post(f"/api/admin/tasks/{task['id']}/done", headers=headers).status_code == 200
    assert client.get("/api/admin/tasks").json() == []

    session.expire_all()
    assert session.scalars(select(Lead)).one().stage == "contacted"
    actions = {(a.entity, a.action, a.actor) for a in session.scalars(select(AuditLog))}
    assert {("lead", "stage", owner.email), ("task", "done", owner.email),
            ("user", "second_factor_on", owner.email), ("user", "create", "system")} <= actions


def test_owner_switches_on_a_market_and_new_leads_follow_it(client, session, access, owner, company):
    headers = sign_in_fully(client, session, access, owner)
    assert client.get("/api/admin/markets").json()["markets"] == [
        {"state": "TX", "segment": "investor"}, {"state": "TX", "segment": "commercial"}]
    assert client.put("/api/admin/markets", json={"markets": [{"state": "Texas", "segment": "consumer"}]},
                      headers=headers).status_code == 422
    new = [{"state": "TX", "segment": "investor"}, {"state": "tx", "segment": "consumer"}]
    refused = client.put("/api/admin/markets", json={"markets": new}, headers=headers)
    assert refused.status_code in (400, 422) and "licence" in refused.text  # not licensed yet
    license_consumer(session, access.registry, company)
    session.commit()
    assert client.put("/api/admin/markets", json={"markets": new}, headers=headers).json()["markets"][1] == {
        "state": "TX", "segment": "consumer"}
    client.post("/api/leads", json={**LEAD, "segment": "consumer"})
    assert client.get("/api/admin/leads").json()[0]["route"] == "pipeline"
    assert session.scalars(select(Event).where(Event.type == "company.settings.changed")).one()


def test_roles_limit_what_staff_can_do(client, session, company, access, owner):
    viewer = access.create_user(session, company.id, email="viewer@example.com", full_name="V",
                                password=PW, role="viewer")
    session.commit()
    headers = sign_in_fully(client, session, access, viewer)
    assert client.get("/api/admin/leads").status_code == 200
    assert client.get("/api/admin/faults").status_code == 403
    assert client.put("/api/admin/markets", json={"markets": []}, headers=headers).status_code == 403
    client.post("/api/leads", json=LEAD)
    lead_id = client.get("/api/admin/leads").json()[0]["id"]
    assert client.post(f"/api/admin/leads/{lead_id}/stage", json={"stage": "contacted"},
                       headers=headers).status_code == 403


def test_sign_out_ends_the_session(client, session, access, owner):
    headers = sign_in_fully(client, session, access, owner)
    assert client.post("/api/auth/sign-out", headers=headers).status_code == 200
    assert client.get("/api/auth/me").status_code == 401


def test_guessing_the_second_factor_code_locks_the_account_and_ends_the_session(session, company, access,
                                                                               owner):
    raw, staff = access.sign_in(session, company.id, owner.email, PW, now=T0)
    access.begin_totp(session, owner, "Test Co")
    for _ in range(access_pod.MAX_FAILURES):
        assert not access.confirm_totp(session, owner, "000000", T0)
    session.commit()
    assert access.authenticate(session, raw, T0) is None, "the session is ended"
    with pytest.raises(SignInError):
        access.sign_in(session, company.id, owner.email, PW, now=T0 + timedelta(minutes=1))
    access.sign_in(session, company.id, owner.email, PW, now=T0 + timedelta(minutes=16))


def test_allowed_hosts_let_sign_in_work_behind_a_proxy(monkeypatch):
    from starlette.requests import Request as _Request

    from tmap.pods.access.screens import same_origin

    def req(host, origin):
        return _Request({"type": "http", "headers": [(b"host", host.encode()), (b"origin", origin.encode())]})

    assert not same_origin(req("internal:8000", "https://app.example.com"))
    monkeypatch.setenv("TMAP_ALLOWED_HOSTS", "app.example.com")
    assert same_origin(req("internal:8000", "https://app.example.com"))
    assert not same_origin(req("internal:8000", "https://evil.example"))
