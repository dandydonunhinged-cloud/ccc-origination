import logging

import pytest
from sqlalchemy import select

from tmap.kernel import crypto
from tmap.kernel.models import AuditLog, Company
from tmap.pods.access import pod as access_pod
from tmap.pods.intake.pod import LoanFile, Party, Property, date_of_birth, tax_id

from .test_admin_screens import PW, csrf, login, new_client
from .test_intake import lead_to_application

SSN, SSN_DASHED, DOB = "123456789", "123-45-6789", "1980-04-02"


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setitem(access_pod.SCRYPT, "n", 2**10)


@pytest.fixture
def owner(session, company, registry):
    user = registry.get("access").create_user(session, company.id, email="owner@example.com",
                                              full_name="The Owner", password=PW)
    session.commit()
    return user


@pytest.fixture
def processor(session, company, registry):
    user = registry.get("access").create_user(session, company.id, email="proc@example.com", full_name="P",
                                              password=PW, role="processor")
    session.commit()
    return user


@pytest.fixture
def viewer(session, company, registry):
    user = registry.get("access").create_user(session, company.id, email="viewer@example.com", full_name="V",
                                              password=PW, role="viewer")
    session.commit()
    return user


@pytest.fixture
def loan(session, company, registry):
    f = registry.get("intake").start(
        session, company.id, section="investor", actor="test",
        borrower={"full_name": "Pat Example", "email": "pat@example.com", "phone": "2145550100",
                  "credit_score_estimate": 720})
    session.commit()
    return f


@pytest.fixture
def client(factory, registry):
    return new_client(factory, registry)


@pytest.fixture
def signed_in(client, owner):
    login(client, owner)
    return client


def post(client, path, **fields):
    return client.post(path, data={"csrf_token": csrf(client), **fields})


def test_list_and_detail_render(signed_in, loan, session):
    r = signed_in.get("/admin/loans")
    assert r.status_code == 200
    assert "Pat Example" in r.text and f'href="/admin/loans/{loan.id}"' in r.text
    assert "investor" in r.text and "started" in r.text
    assert 'href="/admin/loans"' in signed_in.get("/admin").text  # in the navigation

    r = post(signed_in, f"/admin/loans/{loan.id}/property", address="1 Main St", city="Dallas", state="tx",
             property_type="sfr", occupancy="investment", as_is_value="$1,250.50", purchase_price="300000")
    assert r.status_code == 303 and r.headers["location"] == f"/admin/loans/{loan.id}?msg=property"
    r = signed_in.get(r.headers["location"])
    assert r.status_code == 200
    assert "Property added." in r.text
    assert "$1,250.50" in r.text and "$300,000.00" in r.text  # shown as dollars, never cents
    assert "125050" not in r.text
    assert "Pat Example" in r.text and "Deal totals" in r.text and "Still missing" in r.text
    assert "loan: purpose" in r.text  # from missing_facts()
    prop = session.scalars(select(Property)).one()
    assert (prop.state, prop.as_is_value_cents) == ("TX", 125050)


def test_not_signed_in_goes_to_sign_in(client, loan):
    for path in ("/admin/loans", f"/admin/loans/{loan.id}"):
        r = client.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/admin/sign-in"


def test_viewer_can_read_but_not_post(client, viewer, loan, session):
    login(client, viewer)
    page = client.get(f"/admin/loans/{loan.id}")
    assert page.status_code == 200 and "<form class=\"box\"" not in page.text and "Mark complete" not in page.text
    for action, data in (("party", {"role": "guarantor", "full_name": "X"}), ("property", {"address": "2 Elm"}),
                         ("request", {"purpose": "purchase", "loan_type": "dscr", "requested_amount": "1"}),
                         ("complete", {}), ("reopen", {})):
        r = post(client, f"/admin/loans/{loan.id}/{action}", **data)
        assert r.status_code == 403
    session.expire_all()
    assert session.scalars(select(Party)).all() == session.scalars(select(Party).where(Party.role == "borrower")).all()
    assert session.scalars(select(Property)).all() == []
    assert session.get(LoanFile, loan.id).purpose is None


def test_processor_can_change(client, processor, loan, session):
    login(client, processor)
    r = post(client, f"/admin/loans/{loan.id}/request", purpose="purchase", loan_type="dscr",
             requested_amount="250,000", term_months="360")
    assert r.status_code == 303
    session.expire_all()
    f = session.get(LoanFile, loan.id)
    assert (f.loan_type, f.requested_amount_cents, f.term_months) == ("dscr", 25000000, 360)
    assert "$250,000.00" in client.get(f"/admin/loans/{loan.id}").text


def test_bad_amount_is_a_400_message_not_a_500(signed_in, loan, session):
    r = post(signed_in, f"/admin/loans/{loan.id}/property", address="1 Main St", as_is_value="lots")
    assert r.status_code == 400
    assert "As-is value is not a valid amount" in r.text and 'role="alert"' in r.text
    r = post(signed_in, f"/admin/loans/{loan.id}/request", purpose="purchase", loan_type="dscr",
             requested_amount="-5")
    assert r.status_code == 400 and "Requested amount" in r.text
    r = post(signed_in, f"/admin/loans/{loan.id}/request", purpose="purchase", loan_type="conventional",
             requested_amount="100000")
    assert r.status_code == 400 and "loan type" in r.text.lower()
    r = post(signed_in, f"/admin/loans/{loan.id}/property", address="1 Main St", as_is_value="9" * 20)
    assert r.status_code == 400
    session.expire_all()
    assert session.scalars(select(Property)).all() == []
    assert session.get(LoanFile, loan.id).loan_type is None


def test_guarantor_identifiers_never_appear(signed_in, loan, session, caplog):
    caplog.set_level(logging.DEBUG)
    r = post(signed_in, f"/admin/loans/{loan.id}/party", role="guarantor", full_name="Gina Guarantor",
             email="gina@example.com", ownership_pct="100", tax_id=SSN_DASHED, date_of_birth=DOB,
             credit_score_estimate="700")
    assert r.status_code == 303
    assert r.headers["location"] == f"/admin/loans/{loan.id}?msg=party"
    assert SSN not in r.headers["location"] and DOB not in r.headers["location"]
    pages = [signed_in.get(r.headers["location"]), signed_in.get(f"/admin/loans/{loan.id}"),
             signed_in.get("/admin/loans")]
    detail = pages[0].text
    assert "Gina Guarantor" in detail and "SSN/EIN ending 6789" in detail
    for page in pages:
        for secret in (SSN, SSN_DASHED, "123-45", "45-6789", DOB, "1980", "04-02"):
            assert secret not in page.text
        assert "tax_id_enc" not in page.text
    # Stored encrypted, recoverable only through the pod.
    session.expire_all()
    gina = session.scalars(select(Party).where(Party.full_name == "Gina Guarantor")).one()
    assert gina.tax_id_last4 == "6789" and SSN not in gina.tax_id_enc
    assert tax_id(gina) == SSN and date_of_birth(gina).isoformat() == DOB
    assert not any(SSN in rec.getMessage() or DOB in rec.getMessage() for rec in caplog.records)
    audits = [str(a.after) + str(a.before) for a in session.scalars(select(AuditLog))]
    assert not any(SSN in a or DOB in a for a in audits)


def test_bad_identifier_errors_do_not_echo_input(signed_in, loan, session):
    r = post(signed_in, f"/admin/loans/{loan.id}/party", role="guarantor", full_name="G", tax_id="123-45-67")
    assert r.status_code == 400 and "nine digits" in r.text and "123-45-67" not in r.text
    r = post(signed_in, f"/admin/loans/{loan.id}/party", role="guarantor", full_name="G", date_of_birth="1980-13-45")
    assert r.status_code == 400 and "1980-13-45" not in r.text
    # Too young: the pod refuses with its own message; the date never comes back.
    r = post(signed_in, f"/admin/loans/{loan.id}/party", role="guarantor", full_name="G", tax_id=SSN,
             date_of_birth="2026-01-01")
    assert r.status_code == 400 and "out of range" in r.text
    assert "2026-01-01" not in r.text and SSN not in r.text
    # Something that is not an amount but looks like an SSN is not repeated either.
    r = post(signed_in, f"/admin/loans/{loan.id}/property", address="1 Main", as_is_value=SSN_DASHED)
    assert r.status_code == 400 and SSN_DASHED not in r.text and SSN not in r.text
    session.expire_all()
    assert len(session.scalars(select(Party)).all()) == 1


def test_completing_an_incomplete_file_shows_what_is_missing(signed_in, loan, session):
    r = post(signed_in, f"/admin/loans/{loan.id}/complete")
    assert r.status_code == 400
    assert "the application is missing" in r.text
    assert "loan: purpose" in r.text and "loan: loan type" in r.text and "properties: none" in r.text
    session.expire_all()
    assert session.get(LoanFile, loan.id).status == "started"


def test_complete_and_reopen_a_finished_file(signed_in, loan, session):
    base = f"/admin/loans/{loan.id}"
    assert post(signed_in, f"{base}/request", purpose="purchase", loan_type="bridge",
                requested_amount="500000").status_code == 303
    assert post(signed_in, f"{base}/property", address="1 Main St", state="TX", property_type="sfr",
                occupancy="investment", as_is_value="400000", purchase_price="390000").status_code == 303
    assert post(signed_in, f"{base}/complete").status_code == 400  # not yet certified for business purpose
    assert post(signed_in, f"{base}/business-purpose", certified_by="Nobody", method="e_sign",
                signed_on="2026-12-07").status_code == 400
    borrower = session.scalars(select(Party).where(Party.loan_file_id == loan.id, Party.role == "borrower")).first()
    assert post(signed_in, f"{base}/business-purpose", certified_by=borrower.full_name, method="e_sign",
                signed_on="2026-12-07").headers["location"].endswith("msg=certified")
    assert "wording version 0" in signed_in.get(base).text
    r = post(signed_in, f"{base}/complete")
    assert r.status_code == 303 and r.headers["location"] == f"{base}?msg=complete"
    page = signed_in.get(f"{base}")
    assert "completed" in page.text and "Reopen" in page.text and "Mark complete" not in page.text
    assert "Nothing is missing." in page.text
    assert post(signed_in, f"{base}/property", address="2 Elm").status_code == 400  # file is not open
    assert post(signed_in, f"{base}/reopen").status_code == 303
    assert "Mark complete" in signed_in.get(base).text


def test_missing_or_wrong_csrf_is_refused(signed_in, loan, session):
    path = f"/admin/loans/{loan.id}/property"
    assert signed_in.post(path, data={"address": "1 Main St"}).status_code == 403
    assert signed_in.post(path, data={"csrf_token": "nope", "address": "1 Main St"}).status_code == 403
    assert signed_in.post(f"/admin/loans/{loan.id}/complete", data={}).status_code == 403
    session.expire_all()
    assert session.scalars(select(Property)).all() == []
    assert session.get(LoanFile, loan.id).status == "started"
    # Every form on the page carries the token.
    page = signed_in.get(f"/admin/loans/{loan.id}").text
    assert page.count('name="csrf_token"') >= 5


def test_another_companys_file_is_not_found(signed_in, registry, session, factory):
    other = Company(slug="other", name="Other Co")
    session.add(other)
    session.commit()
    theirs = registry.get("intake").start(session, other.id, section="investor", actor="test",
                                          borrower={"full_name": "Zed Stranger"})
    session.commit()
    listing = signed_in.get("/admin/loans")
    assert "Zed Stranger" not in listing.text
    assert signed_in.get(f"/admin/loans/{theirs.id}").status_code == 404
    for action in ("party", "property", "request", "complete", "reopen"):
        r = post(signed_in, f"/admin/loans/{theirs.id}/{action}", role="guarantor", full_name="X", address="y")
        assert r.status_code == 404
    assert signed_in.get("/admin/loans/999").status_code == 404
    assert signed_in.get("/admin/loans/abc").status_code == 404
    session.expire_all()
    assert session.scalars(select(Property)).all() == []
    assert len(session.scalars(select(Party).where(Party.loan_file_id == theirs.id)).all()) == 1


def test_names_are_escaped(signed_in, loan):
    r = post(signed_in, f"/admin/loans/{loan.id}/party", role="guarantor", full_name="<script>alert(1)</script>")
    assert r.status_code == 303
    page = signed_in.get(f"/admin/loans/{loan.id}").text
    assert "<script>" not in page and "&lt;script&gt;" in page


def other_file(session, registry, name="Other Borrower"):
    f = registry.get("intake").start(session, session.scalars(select(LoanFile)).first().company_id,
                                     section="investor", actor="test", borrower={"full_name": name})
    session.commit()
    return f


def test_crm_borrower_is_completed_by_editing(signed_in, session, registry, company):
    lead_to_application(session, registry, company, segment="consumer")
    loan = session.scalars(select(LoanFile)).one()
    borrower = session.scalars(select(Party)).one()
    base = f"/admin/loans/{loan.id}"
    page = signed_in.get(base).text
    assert "Pat Example: credit score estimate" in page and "Pat Example: ssn" in page
    assert f"{base}/party/{borrower.id}/edit" in page
    assert 'value="Pat Example"' in page and 'value="pat@example.com"' in page  # prefilled
    r = post(signed_in, f"{base}/party/{borrower.id}/edit", full_name="", email="", credit_score_estimate="720",
             tax_id=SSN_DASHED, date_of_birth=DOB, monthly_income="$6,500.50", employer="Acme")
    assert r.status_code == 303 and r.headers["location"] == f"{base}?msg=party_edit"
    assert SSN not in r.headers["location"] and DOB not in r.headers["location"]
    page = signed_in.get(r.headers["location"]).text
    assert "Party updated." in page
    for gone in ("credit score estimate", "ssn", "date of birth", "monthly income"):
        assert f"Pat Example: {gone}" not in page
    assert "SSN/EIN ending 6789" in page and "$6,500.50" in page
    # The identifier boxes stay empty and nothing identifying is drawn anywhere.
    for secret in (SSN, SSN_DASHED, "123-45", "45-6789", DOB, "1980-04"):
        assert secret not in page
    assert 'name="tax_id" inputmode="numeric" maxlength="11" autocomplete="off" value=""' in page
    # Blank boxes did not wipe the name or email.
    session.expire_all()
    p = session.get(Party, borrower.id)
    assert (p.full_name, p.email, p.credit_score_estimate, p.employment) == ("Pat Example", "pat@example.com", 720,
                                                                           {"employer": "Acme"})
    assert tax_id(p) == SSN and date_of_birth(p).isoformat() == DOB
    # A second edit that leaves the identifiers blank keeps them.
    assert post(signed_in, f"{base}/party/{borrower.id}/edit", phone="2145550111").status_code == 303
    session.expire_all()
    assert tax_id(session.get(Party, borrower.id)) == SSN
    assert session.get(Party, borrower.id).phone == "2145550111"


def test_ssn_typed_on_edit_never_appears(signed_in, loan, session, caplog):
    caplog.set_level(logging.DEBUG)
    borrower = session.scalars(select(Party)).one()
    path = f"/admin/loans/{loan.id}/party/{borrower.id}/edit"
    r = post(signed_in, path, tax_id=SSN_DASHED, credit_score_estimate="9999")  # refused for the score
    assert r.status_code == 400 and SSN not in r.text and SSN_DASHED not in r.text
    r = post(signed_in, path, tax_id="12-34", date_of_birth=DOB)
    assert r.status_code == 400 and "12-34" not in r.text and DOB not in r.text
    r = post(signed_in, path, tax_id=SSN_DASHED)
    assert r.status_code == 303
    page = signed_in.get(r.headers["location"])
    assert SSN not in page.text and SSN_DASHED not in page.text and "ending 6789" in page.text
    assert not any(SSN in rec.getMessage() for rec in caplog.records)
    session.expire_all()
    assert all(SSN not in str(a.after) for a in session.scalars(select(AuditLog)))


def test_remove_party_and_property(signed_in, loan, session):
    base = f"/admin/loans/{loan.id}"
    post(signed_in, f"{base}/party", role="guarantor", full_name="Gina Guarantor")
    post(signed_in, f"{base}/property", address="1 Main St")
    gina_id = session.scalars(select(Party).where(Party.full_name == "Gina Guarantor")).one().id
    prop_id = session.scalars(select(Property)).one().id
    page = signed_in.get(base).text
    assert f"{base}/party/{gina_id}/remove" in page and f"{base}/property/{prop_id}/remove" in page
    r = post(signed_in, f"{base}/party/{gina_id}/remove")
    assert r.status_code == 303 and r.headers["location"] == f"{base}?msg=party_removed"
    r = post(signed_in, f"{base}/property/{prop_id}/remove")
    assert r.status_code == 303
    session.expire_all()
    assert session.get(Party, gina_id) is None and session.get(Property, prop_id) is None
    assert "Gina Guarantor" not in signed_in.get(base).text


def test_rows_of_another_file_are_not_found(signed_in, loan, session, registry):
    theirs = other_file(session, registry)
    registry.get("intake").add_property(session, theirs, actor="t", address="9 Elsewhere Rd")
    session.commit()
    their_party = session.scalars(select(Party).where(Party.loan_file_id == theirs.id)).one()
    their_prop = session.scalars(select(Property).where(Property.loan_file_id == theirs.id)).one()
    mine = f"/admin/loans/{loan.id}"
    for path, data in ((f"{mine}/party/{their_party.id}/remove", {}),
                       (f"{mine}/party/{their_party.id}/edit", {"credit_score_estimate": "700"}),
                       (f"{mine}/property/{their_prop.id}/remove", {}),
                       (f"{mine}/party/9999/remove", {}), (f"{mine}/party/x/edit", {})):
        assert post(signed_in, path, **data).status_code == 404
    session.expire_all()
    assert session.get(Party, their_party.id) is not None and session.get(Property, their_prop.id) is not None
    assert session.get(Party, their_party.id).credit_score_estimate is None


def test_other_companys_party_routes_are_not_found(signed_in, session, registry):
    other = Company(slug="other2", name="Other Two")
    session.add(other)
    session.commit()
    theirs = registry.get("intake").start(session, other.id, section="investor", actor="t",
                                          borrower={"full_name": "Zed"})
    session.commit()
    party = session.scalars(select(Party).where(Party.loan_file_id == theirs.id)).one()
    base = f"/admin/loans/{theirs.id}"
    assert post(signed_in, f"{base}/party/{party.id}/remove").status_code == 404
    assert post(signed_in, f"{base}/party/{party.id}/edit", email="a@b.co").status_code == 404
    session.expire_all()
    assert session.get(Party, party.id) is not None


def test_viewer_cannot_edit_or_remove(client, viewer, loan, session):
    login(client, viewer)
    borrower = session.scalars(select(Party)).one()
    base = f"/admin/loans/{loan.id}"
    page = client.get(base).text
    assert "/edit" not in page and "/remove" not in page
    assert post(client, f"{base}/party/{borrower.id}/edit", credit_score_estimate="800").status_code == 403
    assert post(client, f"{base}/party/{borrower.id}/remove").status_code == 403
    assert client.post(f"{base}/party/{borrower.id}/remove", data={}).status_code == 403
    session.expire_all()
    assert session.get(Party, borrower.id).credit_score_estimate == 720
