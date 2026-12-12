from datetime import date

import pytest
from sqlalchemy import select

from tmap.kernel.models import AuditLog, get_setting, set_setting

from .conftest import T0
from .test_admin_screens import csrf, login, new_client

PAGE = "/admin/compliance/licences"
NUMBER = "SML-998877"


def post(client, path, **fields):
    return client.post(path, data={"csrf_token": csrf(client), **fields})


@pytest.fixture
def cp(registry):
    return registry.get("compliance")


@pytest.fixture
def staff(client, owner):
    login(client, owner)
    return client


def form(**over):
    return {"state": "TX", "kind": "company", "holder": "Trusted Mortgage Advisors of Texas", "number": NUMBER,
            "effective_on": "2026-01-01", "expires_on": "2027-12-31",
            "source": "NMLS Consumer Access, checked 2026-12-07", **over}


def stored(session, cp, company):
    session.expire_all()
    return cp.licences(session, company.id)


def test_page_renders_empty_with_form_and_link(staff):
    r = staff.get(PAGE)
    assert r.status_code == 200
    for text in ("Consumer lending by state", "Record a licence", 'action="/admin/compliance/licences"',
                 "Loan originator", "Nothing to show."):
        assert text in r.text
    assert PAGE in staff.get("/admin/compliance").text


def test_record_happy_path_shows_the_row_and_audits(staff, session, cp, company):
    r = post(staff, PAGE, **form())
    assert r.status_code == 303 and r.headers["location"] == PAGE + "?msg=recorded"
    page = staff.get(r.headers["location"]).text
    for text in ("Licence recorded.", NUMBER, "Trusted Mortgage Advisors of Texas", "2026-01-01", "2027-12-31",
                 "active", "NMLS Consumer Access", "owner@example.com", "Withdraw"):
        assert text in page
    [row] = stored(session, cp, company)
    assert row.state == "TX" and row.expires_on == date(2027, 12, 31)
    assert session.scalars(select(AuditLog).where(AuditLog.entity == "licence", AuditLog.action == "record")).one()


def test_no_expiry_and_lowercase_state_are_accepted(staff, session, cp, company):
    assert post(staff, PAGE, **form(state="tx", expires_on="")).status_code == 303
    [row] = stored(session, cp, company)
    assert row.state == "TX" and row.expires_on is None


@pytest.mark.parametrize("bad", [
    {"state": "Texas"}, {"state": ""}, {"kind": "broker"}, {"holder": " "}, {"number": ""}, {"effective_on": ""},
    {"effective_on": "2026-13-45"}, {"expires_on": "nonsense"}, {"expires_on": "2025-12-31"},
    {"source": "trust me"}, {"number": "x" * 41}, {"holder": "h" * 201}])
def test_each_validation_error_is_a_400_and_changes_nothing(staff, session, cp, company, bad):
    r = post(staff, PAGE, **form(**bad))
    assert r.status_code == 400 and 'role="alert"' in r.text
    assert stored(session, cp, company) == []


def test_statuses_and_withdraw_needs_a_reason(staff, session, cp, company):
    for over in ({}, {"kind": "originator", "effective_on": "2027-06-01", "expires_on": ""},
                 {"state": "OK", "effective_on": "2025-01-01", "expires_on": "2026-06-01"}):
        post(staff, PAGE, **form(**over))
    page = staff.get(PAGE).text
    assert "not yet in effect" in page and "expired" in page and "active" in page
    active = next(r for r in stored(session, cp, company) if r.state == "TX" and r.kind == "company")
    url = f"{PAGE}/{active.id}/withdraw"
    for reason in ("", "no", "   "):
        assert post(staff, url, reason=reason).status_code == 400
    session.expire_all()
    assert session.get(type(active), active.id).revoked_at is None
    r = post(staff, url, reason="Licence lapsed at renewal")
    assert r.status_code == 303 and r.headers["location"] == PAGE + "?msg=withdrawn"
    page = staff.get(r.headers["location"]).text
    assert "Licence withdrawn." in page and "withdrawn" in page and "Licence lapsed at renewal" in page
    session.expire_all()
    assert session.get(type(active), active.id).revoked_at is not None
    assert post(staff, url, reason="Again for good measure").status_code == 400  # already withdrawn
    assert post(staff, f"{PAGE}/999999/withdraw", reason="Does not exist").status_code == 404


def test_summary_flips_open_when_both_licences_are_recorded(staff, session, company):
    set_setting(session, company.id, "enabled_markets", [{"state": "TX", "segment": "consumer"}], actor="t")
    session.commit()
    page = staff.get(PAGE).text
    assert "Consumer lending in TX:" in page and "closed" in page and "no active company licence or loan originator" in page
    post(staff, PAGE, **form())
    page = staff.get(PAGE).text
    assert "closed" in page and "no active loan originator licence on file for TX" in page
    post(staff, PAGE, **form(kind="originator", holder="Test Originator", number="NMLS-1"))
    page = staff.get(PAGE).text
    assert "<strong>open</strong>" in page and "closed" not in page.split("Licences</h2>")[0].split("by state")[1]


def test_markets_form_shows_the_gap_next_to_a_consumer_market(staff, session, company):
    set_setting(session, company.id, "enabled_markets", [{"state": "TX", "segment": "consumer"},
                                                         {"state": "TX", "segment": "investor"}], actor="t")
    session.commit()
    page = staff.get("/admin/compliance").text
    assert "Consumer markets only open while both" in page
    assert "closed: no active company licence or loan originator licence on file for TX" in page
    post(staff, PAGE, **form())
    post(staff, PAGE, **form(kind="originator", holder="Test Originator", number="NMLS-1"))
    assert "licensed, open" in staff.get("/admin/compliance").text
    assert get_setting(session, company.id, "enabled_markets")


def test_viewer_can_read_but_not_change(client, viewer, session, cp, company):
    cp.record_licence(session, company.id, state="TX", kind="company", holder="H", number=NUMBER,
                      effective_on=date(2026, 1, 1), expires_on=None, source="NMLS Consumer Access", actor="o", now=T0)
    session.commit()
    login(client, viewer)
    r = client.get(PAGE)
    assert r.status_code == 200 and NUMBER in r.text
    assert "Record a licence" not in r.text and "Withdraw" not in r.text
    lic_id = stored(session, cp, company)[0].id
    assert post(client, PAGE, **form(state="OK")).status_code == 403
    assert post(client, f"{PAGE}/{lic_id}/withdraw", reason="Viewer trying it").status_code == 403
    assert len(stored(session, cp, company)) == 1 and stored(session, cp, company)[0].revoked_at is None


def test_csrf_is_required(staff, session, cp, company):
    assert staff.post(PAGE, data=form()).status_code == 403
    assert staff.post(PAGE, data={"csrf_token": "wrong", **form()}).status_code == 403
    post(staff, PAGE, **form())
    lic_id = stored(session, cp, company)[0].id
    for token in ({}, {"csrf_token": "wrong"}):
        assert staff.post(f"{PAGE}/{lic_id}/withdraw", data={"reason": "No token given", **token}).status_code == 403
    assert len(stored(session, cp, company)) == 1 and stored(session, cp, company)[0].revoked_at is None


def test_signed_out_is_sent_to_sign_in(factory, registry):
    anon = new_client(factory, registry)
    assert anon.get(PAGE).headers["location"] == "/admin/sign-in"
    assert anon.post(PAGE, data={}).headers["location"] == "/admin/sign-in"


def test_numbers_are_on_no_public_page(staff, session, cp, company, factory, registry):
    post(staff, PAGE, **form())
    anon = new_client(factory, registry)
    for path in ("/", "/portal", "/admin/sign-in", "/robots.txt", "/sitemap.xml", "/privacy", "/terms", "/about"):
        r = anon.get(path)
        assert NUMBER not in r.text, path
    assert NUMBER in staff.get(PAGE).text
