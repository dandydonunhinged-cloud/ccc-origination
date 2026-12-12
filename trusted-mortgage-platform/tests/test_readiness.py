import pytest
from cryptography.fernet import Fernet

from tmap.kernel import readiness
from tmap.kernel.models import get_setting

from .test_admin_screens import csrf, login

PAGE = "/admin/readiness"
GOOD = {
    "TMAP_ENV": "production",
    "DATABASE_URL": "postgresql+psycopg://app@db/tmap",
    "TMAP_SECRET_KEY": Fernet.generate_key().decode(),
    "TMAP_PUBLIC_URL": "https://loans.example.com",
    "TMAP_ALLOWED_HOSTS": "loans.example.com",
    "TMAP_STORAGE": "s3", "TMAP_S3_ENDPOINT": "https://s3.example.com", "TMAP_S3_BUCKET": "docs",
    "TMAP_S3_ACCESS_KEY_ID": "id", "TMAP_S3_SECRET_ACCESS_KEY": "secret-value-never-shown",
}


def statuses(env):
    return {i.key: i.status for i in readiness.environment_items(env)}


def test_a_complete_production_environment_has_no_blockers():
    s = statuses(GOOD)
    assert all(v != readiness.BLOCKER for v in s.values())
    readiness.startup_check(GOOD)  # does not raise
    # messaging is still the sandbox: a warning, not a blocker
    assert s["email"] == s["sms"] == readiness.WARNING


@pytest.mark.parametrize("change, key", [
    ({"DATABASE_URL": "sqlite:///./tmap.db"}, "database"),
    ({"TMAP_SECRET_KEY": ""}, "secret_key"),
    ({"TMAP_SECRET_KEY": "not-a-key"}, "secret_key"),
    ({"TMAP_SECRET_KEY_OLD": "bad"}, "secret_key_old"),
    ({"TMAP_INSECURE_COOKIES": "1"}, "cookies"),
    ({"TMAP_PORTAL_PRINT_LINKS": "1"}, "print_links"),
    ({"TMAP_AI_SANDBOX": "1"}, "ai_sandbox"),
    ({"TMAP_PUBLIC_URL": "http://loans.example.com"}, "public_url"),
    ({"TMAP_PUBLIC_URL": "https://localhost:8000"}, "public_url"),
    ({"TMAP_ALLOWED_HOSTS": "other.example.com"}, "allowed_hosts"),
    ({"TMAP_ALLOWED_HOSTS": ""}, "allowed_hosts"),
    ({"TMAP_S3_BUCKET": ""}, "storage"),
    ({"TMAP_STORAGE": "local"}, "storage"),
])
def test_each_unsafe_setting_is_a_blocker_and_stops_production_startup(change, key):
    env = {**GOOD, **change}
    assert statuses(env)[key] == readiness.BLOCKER
    with pytest.raises(RuntimeError) as err:
        readiness.startup_check(env)
    assert "not ready" in str(err.value)
    # names only: no setting value ever appears in the message
    for value in (GOOD["TMAP_SECRET_KEY"], GOOD["TMAP_S3_SECRET_ACCESS_KEY"], "not-a-key"):
        assert value not in str(err.value)


def test_local_storage_needs_an_explicit_choice():
    env = {**GOOD, "TMAP_STORAGE": "local", "TMAP_ALLOW_LOCAL_STORAGE": "1"}
    assert statuses(env)["storage"] == readiness.OK


def test_live_messaging_needs_the_switch_and_the_settings():
    env = {**GOOD, "TMAP_SMTP_HOST": "smtp.example.com", "TMAP_MAIL_FROM": "loans@example.com"}
    assert statuses(env)["email"] == readiness.WARNING
    env["TMAP_LIVE_MESSAGING"] = "1"
    assert statuses(env)["email"] == readiness.OK
    env.update(TMAP_TWILIO_ACCOUNT_SID="AC1", TMAP_TWILIO_AUTH_TOKEN="t", TMAP_SMS_FROM="+15125550100")
    assert statuses(env)["sms"] == readiness.OK


def test_development_never_blocks_startup():
    readiness.startup_check({"DATABASE_URL": "sqlite:///x.db"})
    readiness.startup_check({})


def business(session, registry, company):
    return {i.key: i for i in readiness.business_items(session, registry, company.id)}


def test_a_fresh_company_shows_what_is_left(session, registry, company):
    items = business(session, registry, company)
    for key in ("postal_address", "bp_wording", "consent_email", "consent_sms", "lenders"):
        assert items[key].status == readiness.BLOCKER, key
        assert items[key].detail
    assert items["faults"].status in (readiness.OK, readiness.WARNING)


def test_publishing_wording_clears_its_item(session, registry, company):
    registry.get("compliance").publish_wording(session, company.id, "business_purpose_certification",
                                               "I certify the loan is for business purposes.", "Jane Counsel",
                                               )
    session.flush()
    assert business(session, registry, company)["bp_wording"].status == readiness.OK


def test_page_needs_sign_in(client):
    r = client.get(PAGE, follow_redirects=False)
    assert r.status_code in (302, 303) and "/admin/sign-in" in r.headers["location"]


def test_owner_sees_both_sections_and_no_setting_values(client, owner, monkeypatch):
    monkeypatch.setenv("TMAP_S3_SECRET_ACCESS_KEY", "do-not-show-this")
    login(client, owner)
    r = client.get(PAGE)
    assert r.status_code == 200
    for text in ("Go-live readiness", "must be fixed before going live", "Business", "Server settings",
                 "Company postal address", "Verified investor lenders", "Save company profile"):
        assert text in r.text
    assert "do-not-show-this" not in r.text
    assert 'href="/admin/readiness"' in client.get("/admin").text


def test_viewer_sees_business_items_only_and_cannot_save(client, viewer, session, company):
    login(client, viewer)
    r = client.get(PAGE)
    assert r.status_code == 200
    assert "Server settings" not in r.text and "Only an owner" in r.text
    r = client.post(PAGE + "/profile", data={"csrf_token": csrf(client), "company_name": "X"})
    assert r.status_code == 403
    assert get_setting(session, company.id, "company_name") != "X"


def test_owner_saves_the_profile_and_the_address_item_clears(client, owner, session, registry, company):
    login(client, owner)
    r = client.post(PAGE + "/profile", data={
        "csrf_token": csrf(client), "company_name": "Trusted Mortgage Advisors of Texas",
        "company_postal_address": "100  Congress Ave, Suite 200, Austin, TX 78701",
        "company_nmls_id": "", "timezone": "America/Chicago"}, follow_redirects=False)
    assert r.status_code == 303
    session.expire_all()
    assert get_setting(session, company.id, "company_postal_address") == "100 Congress Ave, Suite 200, Austin, TX 78701"
    assert get_setting(session, company.id, "timezone") == "America/Chicago"
    assert business(session, registry, company)["postal_address"].status == readiness.OK
    assert "Company profile saved." in client.get(r.headers["location"]).text


@pytest.mark.parametrize("fields, message", [
    ({"company_name": ""}, "legal name"),
    ({"company_postal_address": "Austin"}, "full postal address"),
    ({"company_nmls_id": "NMLS-1"}, "digits only"),
    ({"timezone": "Mars/Base"}, "not a time zone"),
])
def test_bad_profile_input_is_refused_and_nothing_saved(client, owner, session, company, fields, message):
    login(client, owner)
    data = {"csrf_token": csrf(client), "company_name": "Trusted", "company_postal_address": "",
            "company_nmls_id": "", "timezone": "", **fields}
    r = client.post(PAGE + "/profile", data=data)
    assert r.status_code == 400 and message in r.text
    session.expire_all()
    assert get_setting(session, company.id, "company_name") is None


def test_profile_post_without_csrf_is_refused(client, owner, session, company):
    login(client, owner)
    r = client.post(PAGE + "/profile", data={"company_name": "Trusted"})
    assert r.status_code == 403
