from datetime import date

import pytest
from sqlalchemy import select

from tmap.kernel import crypto
from tmap.kernel.models import AuditLog
from tmap.pods.access import pod as access_pod
from tmap.pods.intake.pod import BP_DRAFT_WORDING

from .conftest import T0
from .test_admin_screens import new_client
from .test_disclosures import consumer_application
from .test_portal import PAT, completed, token_in
from .test_portal_screens import bt

OTHER = "other@example.com"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setenv("TMAP_STORAGE_DIR", str(tmp_path / "store"))
    monkeypatch.setitem(access_pod.SCRYPT, "n", 2**10)


def sign_in(client, registry, factory, email=PAT):
    portal = registry.get("portal")
    assert client.post("/portal/sign-in", data={"email": email}).status_code == 200
    with factory() as s:
        portal.deliver(s)
        s.commit()
    r = client.post(f"/portal/link/{token_in(portal.mailer.sent[-1])}")
    assert r.status_code == 303
    return client


@pytest.fixture
def loan(session, registry, company):
    """A file whose staff reopened it (certification can only change on an open file) and whose signer
    has not certified yet: the borrower already has portal access from when it was first completed."""
    loan = completed(session, registry, company)
    registry.get("intake").reopen(session, loan, actor="owner")
    loan.bp_certified_by = loan.bp_method = loan.bp_signed_on = loan.bp_wording_version = None
    loan.bp_recorded_by = None
    session.commit()
    return loan


@pytest.fixture
def borrower(factory, registry, loan):
    return sign_in(new_client(factory, registry), registry, factory)


def certify(client, loan, name="Pat Example", agree="yes", token=None):
    data = {"csrf_token": bt(client, loan) if token is None else token, "full_name": name}
    if agree:
        data["agree"] = agree
    return client.post(f"/portal/loans/{loan.id}/certify", data=data)


def certified(session, loan):
    session.expire_all()
    return loan.bp_certified_by


def test_uncertified_investor_file_shows_the_draft_wording_and_form(borrower, loan):
    page = borrower.get(f"/portal/loans/{loan.id}").text
    assert BP_DRAFT_WORDING in page and "I have read and agree" in page and 'name="full_name"' in page
    assert f'action="/portal/loans/{loan.id}/certify"' in page and "Certified on" not in page


def test_published_wording_is_shown_instead_of_the_draft(borrower, session, registry, company, loan):
    registry.get("compliance").publish_wording(session, company.id, "business_purpose_certification",
                                               "Approved wording: this loan is for business only.", "Counsel")
    session.commit()
    page = borrower.get(f"/portal/loans/{loan.id}").text
    assert "Approved wording: this loan is for business only." in page and BP_DRAFT_WORDING not in page


def test_certifying_records_it_with_the_portal_method_and_audits(borrower, session, loan):
    r = certify(borrower, loan, name="  pat   EXAMPLE ")
    assert r.status_code == 303 and r.headers["location"] == f"/portal/loans/{loan.id}?msg=certified"
    assert certified(session, loan) == "Pat Example"
    assert loan.bp_method == "portal" and loan.bp_signed_on == T0.date()
    assert loan.bp_recorded_by == f"borrower:{PAT}"
    assert session.scalars(select(AuditLog).where(AuditLog.action == "business_purpose_certified",
                                                  AuditLog.actor == f"borrower:{PAT}")).one()
    page = borrower.get(r.headers["location"]).text
    assert "Your certification was recorded." in page and "Certified on 2026-12-07" in page
    assert BP_DRAFT_WORDING not in page and 'name="full_name"' not in page


def test_a_name_that_does_not_match_is_refused(borrower, session, loan):
    for name in ("Someone Else", "", "Pat", "Pat Examples"):
        r = certify(borrower, loan, name=name)
        assert r.status_code == 400 and 'role="alert"' in r.text and "exactly as it appears" in r.text
    assert certified(session, loan) is None


def test_the_box_must_be_ticked(borrower, session, loan):
    r = certify(borrower, loan, agree="")
    assert r.status_code == 400 and "Tick the box" in r.text
    assert certified(session, loan) is None


def test_csrf_is_required(borrower, session, loan):
    for token in ("", "wrong"):
        assert certify(borrower, loan, token=token).status_code == 403
    assert certified(session, loan) is None


def test_signed_out_is_sent_to_the_portal(factory, registry, loan, session):
    anon = new_client(factory, registry)
    r = anon.post(f"/portal/loans/{loan.id}/certify", data={"full_name": "Pat Example", "agree": "yes"})
    assert r.status_code == 303 and r.headers["location"] == "/portal"
    assert certified(session, loan) is None


def test_an_already_certified_file_shows_the_date_and_cannot_be_certified_again(borrower, session, registry, loan):
    registry.get("intake").certify_business_purpose(session, loan, certified_by="Pat Example", method="signed_form",
                                                    signed_on=date(2026, 12, 3), actor="staff", now=T0)
    session.commit()
    page = borrower.get(f"/portal/loans/{loan.id}").text
    assert "Certified on 2026-12-03" in page and "I have read and agree" not in page
    r = certify(borrower, loan)
    assert r.status_code == 400 and "already been certified" in r.text
    assert loan.bp_method == "signed_form"


def test_a_consumer_file_never_shows_it(factory, registry, session, company):
    loan = consumer_application(session, registry, company)
    registry.get("intake").parties(session, loan)[0].email = PAT
    registry.get("portal").grant(session, loan, PAT, actor="staff", invite=False)
    session.commit()
    client = sign_in(new_client(factory, registry), registry, factory)
    page = client.get(f"/portal/loans/{loan.id}").text
    assert "certification" not in page.lower() and "I have read and agree" not in page
    r = client.post(f"/portal/loans/{loan.id}/certify", data={"csrf_token": bt(client, loan),
                                                              "full_name": "Sam Buyer", "agree": "yes"})
    assert r.status_code == 404
    session.expire_all()
    assert loan.bp_certified_by is None


def test_another_borrowers_file_is_not_reachable(factory, registry, session, company, loan):
    from .test_pricing import reference_file
    # A second borrower with a file of their own, and a grant that does not cover the first file.
    second = reference_file(session, registry, company)
    party = next(p for p in registry.get("intake").parties(session, second) if p.role == "borrower")
    party.email, party.full_name = OTHER, "Olive Other"
    second.bp_certified_by = None
    session.commit()
    registry.get("portal").grant(session, second, OTHER, actor="staff", invite=False)
    session.commit()
    client = sign_in(new_client(factory, registry), registry, factory, email=OTHER)
    assert client.get(f"/portal/loans/{loan.id}").status_code == 404
    r = client.post(f"/portal/loans/{loan.id}/certify", data={"csrf_token": bt(client, second),
                                                              "full_name": "Pat Example", "agree": "yes"})
    assert r.status_code == 404
    session.expire_all()
    assert loan.bp_certified_by is None
    # The second borrower cannot sign with the first borrower's name on their own file either.
    r = client.post(f"/portal/loans/{second.id}/certify", data={"csrf_token": bt(client, second),
                                                                "full_name": "Pat Example", "agree": "yes"})
    assert r.status_code == 400 and second.bp_certified_by is None
