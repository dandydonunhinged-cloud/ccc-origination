import pytest
from sqlalchemy import select

from tmap.kernel.models import Company
from tmap.pods.underwriting.consumer import ConsumerProfile, ProgramLimit

from .test_admin_screens import csrf, login
from .test_underwriting_consumer import confirmed, consumer_file, prepare
from .test_underwriting_screens import client, env, make_user, owner, post, signed_in, viewer  # noqa: F401


def page_url(loan):
    return f"/admin/loans/{loan.id}/underwriting"


@pytest.fixture
def uw(registry):
    return registry.get("underwriting_consumer")


@pytest.fixture
def loan(session, registry, company, monkeypatch):
    """A consumer file whose debts are too high: it has findings in every group and a way to yes."""
    loan = consumer_file(session, registry, company)
    prepare(session, registry, company, loan, monkeypatch, credit=(700, 1_500_00, "2026-11-20"), liquid=60_000_00)
    session.commit()
    return loan


def no_forms(text):
    return "<form" not in text.replace('<form method="post" action="/admin/sign-out">', "")


def test_consumer_page_shows_decision_yes_section_findings_and_forms(signed_in, loan):
    r = signed_in.get(page_url(loan))
    assert r.status_code == 200
    assert "Ineligible" in r.text and "What would get this to yes" in r.text
    assert "To reach 50%: Lower monthly debt payments by $342.10" in r.text
    assert "Blockers</h3>" in r.text and "Total debt-to-income 53.73% is over the" in r.text
    # The yes findings are in their own section, not repeated among the findings.
    assert r.text.count("Lower monthly debt payments by $342.10") == 1
    assert r.text.index("What would get this to yes") < r.text.index("Blockers</h3>")
    assert "Playbook wording" in r.text and "Re-run underwriting" in r.text
    assert f'action="{page_url(loan)}/profile"' in r.text and 'name="derog_kind_0"' in r.text
    assert 'name="monthly_debts" value="550.00"' in r.text and 'name="county" value="Dallas"' in r.text
    assert "123-45-6789" not in r.text
    assert r.text.index("Blockers</h3>") < r.text.index("For information</h3>")


def test_consumer_package_page_renders(signed_in, loan):
    r = signed_in.get(page_url(loan) + "/package")
    assert r.status_code == 200 and "Lender package" in r.text and "Ineligible" in r.text
    assert no_forms(r.text)


def test_profile_save_reruns_underwriting(signed_in, session, uw, loan):
    first = uw.current_run(session, loan.id)
    r = post(signed_in, page_url(loan) + "/profile", monthly_debts="300", alimony_child_support="", second_lien="0",
             second_lien_payment="", mi_monthly="150", closing_costs="$12,000", gift_funds="", household_size="4",
             county="Dallas", square_feet="1800", first_time_buyer="yes", va_exempt="1",
             derog_kind_0="foreclosure", derog_date_0="2015-03-01", derog_ext_0="1")
    assert r.status_code == 303 and r.headers["location"].endswith("/underwriting?msg=profile")
    session.expire_all()
    prof = session.get(ConsumerProfile, loan.id)
    assert prof.monthly_debts_cents == 300_00 and prof.household_size == 4 and prof.va_exempt is True
    assert prof.first_time_buyer is True and prof.employment_verified is False
    assert prof.derogatory_events == [{"kind": "foreclosure", "completed_on": "2015-03-01", "extenuating": True}]
    assert prof.updated_by == "owner@example.com"
    run = uw.current_run(session, loan.id)
    assert run.id != first.id and run.reason == "profile changed"
    page = signed_in.get(page_url(loan) + "?msg=profile").text
    assert "Details saved" in page and 'name="monthly_debts" value="300.00"' in page
    assert 'value="2015-03-01"' in page and 'name="derog_ext_0" value="1" checked' in page


def test_bad_profile_input_shows_an_error_and_changes_nothing(signed_in, session, uw, loan):
    run = uw.current_run(session, loan.id)
    for fields, message in (({"monthly_debts": "lots"}, "Monthly debts is not a valid amount"),
                            ({"household_size": "0"}, "Household size must be a whole number from 1 to 30"),
                            ({"derog_kind_0": "foreclosure"}, "needs both a kind and a completion date"),
                            ({"derog_kind_1": "foreclosure", "derog_date_1": "March 2015"}, "must be a real date"),
                            ({"derog_kind_0": "mugging", "derog_date_0": "2015-03-01"}, "not one of the choices")):
        r = post(signed_in, page_url(loan) + "/profile", **fields)
        assert r.status_code == 400 and message in r.text, fields
        assert 'role="alert"' in r.text
    # What was typed stays in the form.
    r = post(signed_in, page_url(loan) + "/profile", monthly_debts="<b>x</b>")
    assert "<b>x</b>" not in r.text and "&lt;b&gt;x&lt;/b&gt;" in r.text
    session.expire_all()
    assert uw.current_run(session, loan.id).id == run.id
    assert session.get(ConsumerProfile, loan.id).monthly_debts_cents == 550_00


def test_marking_a_consumer_condition_uses_the_same_forms(signed_in, session, uw, loan):
    cond = next(c for c in uw.conditions(session, loan.id) if c.code == "appraisal")
    page = signed_in.get(page_url(loan)).text
    assert f"/underwriting/conditions/{cond.id}/mark" in page
    r = post(signed_in, f"{page_url(loan)}/conditions/{cond.id}/mark", status="satisfied", note="Appraised at $400,000")
    assert r.status_code == 303
    session.expire_all()
    assert next(c for c in uw.conditions(session, loan.id) if c.id == cond.id).status == "satisfied"
    r = post(signed_in, page_url(loan) + "/lender-conditions", code="appraisal", text="Full appraisal")
    assert r.status_code == 303


def test_limits_page_lists_and_records_for_the_owner(signed_in, session, uw, company, loan):
    page = signed_in.get("/admin/underwriting/limits")
    assert page.status_code == 200 and "FHFA 2026 conforming loan limits" in page.text
    assert "Dallas" in page.text and "$832,750.00" in page.text and "Record a limit" in page.text
    r = post(signed_in, "/admin/underwriting/limits", year="2026", program="fha", state="tx", county="Tarrant County",
             units="1", limit="$498,257", source="HUD <2026> mortgagee letter")
    assert r.status_code == 303 and r.headers["location"] == "/admin/underwriting/limits?msg=limit"
    session.expire_all()
    row = session.scalars(select(ProgramLimit).where(ProgramLimit.program == "fha")).one()
    assert (row.state, row.county, row.limit_cents, row.verified_by) == ("TX", "tarrant", 498_257_00, "owner@example.com")
    page = signed_in.get("/admin/underwriting/limits").text
    assert "Tarrant" in page and "HUD &lt;2026&gt; mortgagee letter" in page and "<2026>" not in page
    for fields, message in (({"year": "26"}, "Year must be a whole number"), ({"state": "Texas"}, "too long"),
                            ({"state": "1"}, "State must be two letters"), ({"limit": "0"}, "must be a positive amount"),
                            ({"limit": "x"}, "Limit is not a valid amount"), ({"source": ""}, "Source is required"),
                            ({"program": "va"}, "not one of the choices")):
        data = dict(year="2026", program="fha", state="TX", county="Collin", units="1", limit="400000", source="HUD")
        data.update(fields)
        r = post(signed_in, "/admin/underwriting/limits", **data)
        assert r.status_code == 400 and message in r.text, fields


def test_limits_need_the_owner_role(client, session, registry, company, viewer, loan):
    processor = make_user(session, company, registry, "proc@example.com", "processor")
    data = dict(year="2026", program="fha", state="TX", county="Collin", units="1", limit="400000", source="HUD")
    for user in (viewer, processor):
        login(client, user)
        assert client.get("/admin/underwriting/limits").status_code == 403
        assert post(client, "/admin/underwriting/limits", **data).status_code == 403
        client.post("/admin/sign-out", data={"csrf_token": csrf(client)})
    session.expire_all()
    assert session.scalars(select(ProgramLimit).where(ProgramLimit.program == "fha")).first() is None


def test_viewer_sees_the_consumer_page_without_forms(client, viewer, loan):
    login(client, viewer)
    r = client.get(page_url(loan))
    assert r.status_code == 200 and "What would get this to yes" in r.text
    assert no_forms(r.text) and "Loan limits" not in r.text
    assert post(client, page_url(loan) + "/profile", monthly_debts="1").status_code == 403


def test_csrf_is_required(signed_in, session, loan):
    for path in (page_url(loan) + "/profile", "/admin/underwriting/limits"):
        assert signed_in.post(path, data={"monthly_debts": "1"}).status_code == 403
        assert signed_in.post(path, data={"csrf_token": "wrong"}).status_code == 403
    session.expire_all()
    assert session.get(ConsumerProfile, loan.id).monthly_debts_cents == 550_00


def test_signed_out_user_is_redirected(client, loan):
    for path in (page_url(loan), "/admin/underwriting/limits"):
        r = client.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/admin/sign-in"
    r = client.post(page_url(loan) + "/profile", data={})
    assert r.status_code == 303 and r.headers["location"] == "/admin/sign-in"


def test_other_companys_consumer_file_is_not_found(signed_in, session, registry):
    other = Company(slug="other", name="Other")
    session.add(other)
    session.commit()
    foreign = registry.get("intake").start(session, other.id, section="consumer", actor="t",
                                           borrower={"full_name": "Eve Other", "email": "eve@example.com"})
    session.commit()
    assert signed_in.get(page_url(foreign)).status_code == 404
    assert post(signed_in, page_url(foreign) + "/profile", county="x").status_code == 404
