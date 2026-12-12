from datetime import timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import bus, crypto
from tmap.kernel.models import Company
from tmap.pods.access import pod as access_pod
from tmap.pods.underwriting.playbook_text import TEXT
from tmap.pods.underwriting.pod import Condition, Target

from .conftest import T0
from .test_admin_screens import PW, csrf, login, new_client
from .test_pricing import lender_program, reference_file


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setenv("TMAP_STORAGE_DIR", str(tmp_path / "store"))
    monkeypatch.setitem(access_pod.SCRYPT, "n", 2**10)


def make_user(session, company, registry, email, role="owner"):
    user = registry.get("access").create_user(session, company.id, email=email, full_name=email, password=PW, role=role)
    session.commit()
    return user


@pytest.fixture
def owner(session, company, registry):
    return make_user(session, company, registry, "owner@example.com")


@pytest.fixture
def viewer(session, company, registry):
    return make_user(session, company, registry, "viewer@example.com", "viewer")


@pytest.fixture
def client(factory, registry):
    return new_client(factory, registry)


@pytest.fixture
def signed_in(client, owner):
    login(client, owner)
    return client


@pytest.fixture
def loan(session, registry, company):
    lender_program(session, registry, company)
    loan = reference_file(session, registry, company)
    registry.get("intake").complete(session, loan, actor="owner")
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=1))
    return loan


@pytest.fixture
def uw(registry):
    return registry.get("underwriting_investor")


def post(client, path, **fields):
    return client.post(path, data={"csrf_token": csrf(client), **fields})


def page_url(loan):
    return f"/admin/loans/{loan.id}/underwriting"


def conditions_file(session, registry, company, uw):
    """A file whose only open item is a guarantor-share finding a person can resolve."""
    lender_program(session, registry, company)
    loan = reference_file(session, registry, company)
    intake = registry.get("intake")
    intake.complete(session, loan, actor="owner")
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=1))
    intake.reopen(session, loan, actor="owner")
    borrower = next(p for p in intake.parties(session, loan) if p.role == "borrower")
    intake.update_party(session, loan, borrower, actor="owner", experience={"flips_36mo": 2})
    intake.add_party(session, loan, role="entity", full_name="Example Holdings LLC", actor="owner",
                     tax_id="12-3456789", entity_type="llc", entity_state="TX")
    intake.add_party(session, loan, role="guarantor", full_name="Pat Example", actor="owner",
                     ownership_pct=40, credit_score_estimate=720)
    intake.complete(session, loan, actor="owner")
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=10))
    for r in registry.get("documents").requirements(session, loan.id):
        r.status = "accepted"
    uw.underwrite(session, loan, reason="test", now=T0 + timedelta(minutes=11))
    session.commit()
    return loan


def test_page_shows_decision_and_sourced_findings(signed_in, session, loan):
    r = signed_in.get(page_url(loan))
    assert r.status_code == 200
    assert "Needs information" in r.text and "guideline needs is missing or unknown" in r.text
    assert "74.07%" in r.text and "Acme / Blanket rehab, guideline v1 verified" in r.text
    assert "Source:" in r.text and "Re-run underwriting" in r.text and "Playbook wording" in r.text
    assert "Blanket rehab" in r.text and "Underwrite against this" in r.text
    assert page_url(loan) in signed_in.get(f"/admin/loans/{loan.id}").text  # linked from the loan page
    # Severity order: needs information comes before information.
    assert r.text.index("Needs information</h3>") < r.text.index("For information</h3>")


def test_choose_lender_works(signed_in, session, registry, uw, loan):
    result = registry.get("pricing").current_results(session, loan.id)[0]
    page = signed_in.get(page_url(loan)).text
    assert "best current price" in page and "Underwrite against this" in page  # in use, but no one chose it
    r = post(signed_in, page_url(loan) + "/choose", lender_id=result.lender_id, program_id=result.program_id)
    assert r.status_code == 303 and r.headers["location"].endswith("/underwriting?msg=chosen")
    session.expire_all()
    assert session.get(Target, loan.id).chosen_by == "owner@example.com"  # same inputs, so no new run
    page = signed_in.get(page_url(loan)).text
    assert "chosen by owner@example.com" in page and "Underwrite against this" not in page
    # A program that is not among the current prices is refused.
    r = post(signed_in, page_url(loan) + "/choose", lender_id=result.lender_id, program_id=99999)
    assert r.status_code == 400 and "list of current prices" in r.text


def test_resolve_needs_a_note_and_changes_the_decision(signed_in, session, registry, company, uw):
    loan = conditions_file(session, registry, company, uw)
    run = uw.current_run(session, loan.id)
    assert run.decision == "conditions"
    page = signed_in.get(page_url(loan)).text
    assert "Conditions</strong>" not in page and ">Conditions<" in page and "Resolve" in page
    finding = next(f for f in uw.findings(session, run.id) if f.key == "guarantors")
    url = f"{page_url(loan)}/findings/{finding.id}/resolve"
    r = post(signed_in, url, note="  ")
    assert r.status_code == 400 and "Note is required." in r.text
    session.expire_all()
    assert uw.current_run(session, loan.id).decision == "conditions"
    r = post(signed_in, url, note="Lender accepts a 40% guarantor on this file")
    assert r.status_code == 303 and r.headers["location"].endswith("?msg=resolved")
    session.expire_all()
    assert uw.current_run(session, loan.id).decision == "ready"
    page = signed_in.get(page_url(loan)).text
    assert "Ready" in page and "Resolved by owner@example.com" in page


def test_mark_condition_needs_a_note(signed_in, session, uw, loan):
    appraisal = next(c for c in uw.conditions(session, loan.id) if c.code == "appraisal")
    url = f"{page_url(loan)}/conditions/{appraisal.id}/mark"
    r = post(signed_in, url, status="satisfied", note="")
    assert r.status_code == 400 and "Note is required." in r.text
    r = post(signed_in, url, status="bogus", note="x")
    assert r.status_code == 400
    session.expire_all()
    assert session.get(Condition, appraisal.id).status == "open"
    r = post(signed_in, url, status="satisfied", note="Appraisal received at $600,000")
    assert r.status_code == 303
    session.expire_all()
    assert session.get(Condition, appraisal.id).status == "satisfied"
    assert "Appraisal received at $600,000" in signed_in.get(page_url(loan)).text


def test_lender_condition_shows_as_missed_when_not_predicted(signed_in, session, uw, loan):
    page = signed_in.get(page_url(loan)).text
    assert 'name="code"' in page and TEXT["survey"]["title"] in page
    r = post(signed_in, page_url(loan) + "/lender-conditions", code="survey", text="T-47 survey affidavit")
    assert r.status_code == 303
    r = post(signed_in, page_url(loan) + "/lender-conditions", code="appraisal", text="Full appraisal on all three")
    assert r.status_code == 303
    page = signed_in.get(page_url(loan)).text
    assert "Missed: the lender asked and we did not predict it" in page
    assert "Predicted; the lender asked for it" in page
    r = post(signed_in, page_url(loan) + "/lender-conditions", code="survey", text="")
    assert r.status_code == 400


def test_rerun_forces_a_new_run(signed_in, session, uw, loan):
    first = uw.current_run(session, loan.id).id
    assert post(signed_in, page_url(loan) + "/rerun").status_code == 303
    session.expire_all()
    run = uw.current_run(session, loan.id)
    assert run.id != first and run.reason == "re-run by staff"


def test_package_page_renders_without_actions(signed_in, loan):
    r = signed_in.get(page_url(loan) + "/package")
    assert r.status_code == 200
    assert "Lender package" in r.text and "74.07%" in r.text and "Needs information" in r.text
    assert "<form" not in r.text.replace('<form method="post" action="/admin/sign-out">', "")
    assert "Resolve" not in r.text and "Re-run" not in r.text


def test_incomplete_consumer_file_has_a_notice_and_no_actions(signed_in, session, registry, company):
    loan = registry.get("intake").start(session, company.id, section="consumer", actor="owner",
                                        borrower={"full_name": "Sam Home", "email": "sam@example.com"})
    session.commit()
    for path in (page_url(loan), page_url(loan) + "/package"):
        r = signed_in.get(path)
        assert r.status_code == 200 and "has not been completed yet" in r.text
        assert "<form" not in r.text.replace('<form method="post" action="/admin/sign-out">', "")
    assert post(signed_in, page_url(loan) + "/rerun").status_code == 200  # notice, nothing run
    assert registry.get("underwriting_investor").current_run(session, loan.id) is None


def test_other_companys_loan_is_not_found(signed_in, session, registry, company, loan, uw):
    other = Company(slug="other", name="Other")
    session.add(other)
    session.commit()
    foreign = registry.get("intake").start(session, other.id, section="investor", actor="t",
                                           borrower={"full_name": "Eve Other", "email": "eve@example.com",
                                                     "phone": "2145550101", "credit_score_estimate": 700})
    session.commit()
    assert signed_in.get(page_url(foreign)).status_code == 404
    assert signed_in.get(page_url(foreign) + "/package").status_code == 404
    for path, data in (("/rerun", {}), ("/choose", {"lender_id": "1", "program_id": "1"}),
                       ("/lender-conditions", {"code": "survey", "text": "x"})):
        assert post(signed_in, page_url(foreign) + path, **data).status_code == 404
    # My loan with another loan's condition id is not found either.
    mine = next(c for c in uw.conditions(session, loan.id))
    assert post(signed_in, page_url(foreign) + f"/conditions/{mine.id}/mark", status="waived",
                note="x").status_code == 404


def test_missing_csrf_is_refused(signed_in, session, uw, loan):
    appraisal = next(c for c in uw.conditions(session, loan.id) if c.code == "appraisal")
    for path, data in (("/rerun", {}), (f"/conditions/{appraisal.id}/mark", {"status": "waived", "note": "x"}),
                       ("/lender-conditions", {"code": "survey", "text": "x"})):
        r = signed_in.post(page_url(loan) + path, data=data)
        assert r.status_code == 403
        r = signed_in.post(page_url(loan) + path, data={"csrf_token": "wrong", **data})
        assert r.status_code == 403
    session.expire_all()
    assert session.get(Condition, appraisal.id).status == "open"
    assert uw.current_run(session, loan.id).reason == "loan.priced"


def test_read_only_role_cannot_change_anything(client, viewer, session, uw, loan):
    login(client, viewer)
    page = client.get(page_url(loan))
    assert page.status_code == 200 and "Needs information" in page.text
    assert "Re-run underwriting" not in page.text and "Resolve" not in page.text
    assert "Record lender condition" not in page.text and "Update</button>" not in page.text
    assert client.get(page_url(loan) + "/package").status_code == 200
    appraisal = next(c for c in uw.conditions(session, loan.id) if c.code == "appraisal")
    for path, data in (("/rerun", {}), (f"/conditions/{appraisal.id}/mark", {"status": "waived", "note": "x"}),
                       ("/lender-conditions", {"code": "survey", "text": "x"}),
                       ("/choose", {"lender_id": "1", "program_id": "1"})):
        assert post(client, page_url(loan) + path, **data).status_code == 403
    session.expire_all()
    assert session.get(Condition, appraisal.id).status == "open"
    assert uw.current_run(session, loan.id).reason == "loan.priced"


def test_anonymous_is_sent_to_sign_in(client, loan):
    r = client.get(page_url(loan))
    assert r.status_code == 303 and r.headers["location"] == "/admin/sign-in"
