import re
from datetime import timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import bus, crypto, storage
from tmap.kernel.db import utcnow
from tmap.kernel.models import Company
from tmap.pods.access import pod as access_pod
from tmap.pods.documents.pod import Document, Fact, Requirement

from .test_admin_screens import PW, csrf, login, new_client
from .test_documents import BANK, STATEMENT, completed_file, docs_pod, make_pdf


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
def processor(session, company, registry):
    return make_user(session, company, registry, "proc@example.com", "processor")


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
    docs_pod(registry, {"bank_statement": BANK})
    return completed_file(session, registry, company)


def req_of(session, registry, loan, code="bank_statement"):
    return next(r for r in registry.get("documents").requirements(session, loan.id) if r.code == code)


def post(client, path, **fields):
    return client.post(path, data={"csrf_token": csrf(client), **fields})


def upload(client, loan, req, data=STATEMENT, name="statement.pdf", token=None):
    return client.post(f"/admin/loans/{loan.id}/requirements/{req.id}/upload",
                       data={"csrf_token": csrf(client) if token is None else token},
                       files={"file": (name, data, "application/octet-stream")})


def uploaded_and_read(client, session, registry, loan):
    req = req_of(session, registry, loan)
    assert upload(client, loan, req).status_code == 303
    bus.run_cycle(session, registry)  # the worker reads it
    session.expire_all()
    return req, session.scalars(select(Document)).one()


def test_page_lists_the_checklist_after_completion(signed_in, session, registry, loan):
    r = signed_in.get(f"/admin/loans/{loan.id}/documents")
    assert r.status_code == 200
    assert "Government photo ID" in r.text and "Bank statements, two most recent months" in r.text
    assert "Required" in r.text and "needed" in r.text and "Add an item" in r.text
    assert f'/admin/loans/{loan.id}/documents' in signed_in.get(f"/admin/loans/{loan.id}").text  # linked


def test_upload_appears_and_is_read(signed_in, session, registry, loan):
    req, doc = uploaded_and_read(signed_in, session, registry, loan)
    assert doc.status == "read" and doc.filename == "statement.pdf" and req.status == "received"
    page = signed_in.get(f"/admin/loans/{loan.id}/documents").text
    assert "statement.pdf" in page and "Uploaded" in page
    # Money is shown as dollars, never as stored cents; the quote and the name are shown too.
    assert "$95,000.00" in page and "9500000" not in page
    assert "Ending balance $95,000.00" in page and "ending balance" in page


def test_wrong_type_and_empty_uploads_are_refused_with_a_message(signed_in, session, registry, loan):
    req = req_of(session, registry, loan)
    r = upload(signed_in, loan, req, data=b"MZ\x90\x00 an executable", name="statement.pdf")
    assert r.status_code == 400 and "Only PDF, JPEG, PNG and Excel files are accepted." in r.text
    r = upload(signed_in, loan, req, data=b"", name="x.pdf")
    assert r.status_code == 400 and "Choose a file" in r.text
    r = upload(signed_in, loan, req, data=b"%PDF-1.4 /JavaScript (x)", name="x.pdf")
    assert r.status_code == 400 and "scripts or attachments" in r.text
    assert session.scalars(select(Document)).all() == []
    # The same file twice is refused too.
    assert upload(signed_in, loan, req).status_code == 303
    r = upload(signed_in, loan, req)
    assert r.status_code == 400 and "already on the loan" in r.text


def test_oversize_upload_is_refused_before_it_is_read_to_the_end(signed_in, session, registry, loan, monkeypatch):
    monkeypatch.setattr(storage, "MAX_BYTES", 5_000)
    req = req_of(session, registry, loan)
    just_over = b"%PDF-" + b"0" * 5_000
    r = upload(signed_in, loan, req, data=just_over)
    assert r.status_code == 413 and "Files must be" in r.text
    r = upload(signed_in, loan, req, data=b"%PDF-" + b"0" * 200_000)  # far past the limit
    assert r.status_code == 413 and "Files must be" in r.text
    assert session.scalars(select(Document)).all() == []


def test_confirm_correct_and_reject_facts(signed_in, session, registry, loan):
    _, doc = uploaded_and_read(signed_in, session, registry, loan)
    facts = {f.name: f for f in registry.get("documents").facts(session, doc.id)}
    page = signed_in.get(f"/admin/loans/{loan.id}/documents").text
    assert page.count("Not on document") >= 5 and "Correct value" in page

    r = post(signed_in, f"/admin/loans/{loan.id}/facts/{facts['institution'].id}/confirm")
    assert r.status_code == 303 and r.headers["location"].endswith("/documents?msg=confirmed")
    r = post(signed_in, f"/admin/loans/{loan.id}/facts/{facts['ending_balance'].id}/correct", value="$90,000")
    assert r.status_code == 303
    r = post(signed_in, f"/admin/loans/{loan.id}/facts/{facts['account_last4'].id}/reject")
    assert r.status_code == 303
    r = post(signed_in, f"/admin/loans/{loan.id}/facts/{facts['account_holder'].id}/confirm")
    assert r.status_code == 303
    # A correction needs a value; a bad value is a message, not an error page.
    r = post(signed_in, f"/admin/loans/{loan.id}/facts/{facts['statement_end_date'].id}/correct", value="")
    assert r.status_code == 400 and "Value is required" in r.text
    r = post(signed_in, f"/admin/loans/{loan.id}/facts/{facts['statement_end_date'].id}/correct", value="soon")
    assert r.status_code == 400 and "not a valid date" in r.text
    session.expire_all()
    assert facts["ending_balance"].status == "corrected" and facts["ending_balance"].value == "9000000"
    assert facts["account_last4"].status == "rejected" and facts["institution"].status == "confirmed"
    assert doc.status == "read"
    r = post(signed_in, f"/admin/loans/{loan.id}/facts/{facts['statement_end_date'].id}/confirm")
    assert r.status_code == 303
    session.expire_all()
    assert doc.status == "accepted"
    assert "corrected: $90,000.00" in signed_in.get(f"/admin/loans/{loan.id}/documents").text
    # Already decided.
    r = post(signed_in, f"/admin/loans/{loan.id}/facts/{facts['institution'].id}/confirm")
    assert r.status_code == 400


def test_flags_and_review_note_are_shown_and_empty_facts_need_a_value(signed_in, session, registry, loan):
    other = {**BANK, "account_holder": {"value": "Someone Else", "quote": "Account holder: Someone Else"}}
    docs_pod(registry, {"bank_statement": other})
    _, doc = uploaded_and_read(signed_in, session, registry, loan)
    page = signed_in.get(f"/admin/loans/{loan.id}/documents").text
    assert "Warnings" in page and "does not match anyone on the file" in page

    # A scan: nothing read, so each fact needs a value typed in.
    scan = make_pdf(["x"])
    req = req_of(session, registry, loan, "photo_id")
    assert upload(signed_in, loan, req, data=scan, name="id.pdf").status_code == 303
    bus.run_cycle(session, registry)
    session.expire_all()
    scan_doc = session.scalars(select(Document).where(Document.code == "photo_id")).one()
    assert scan_doc.status == "needs_review"
    page = signed_in.get(f"/admin/loans/{loan.id}/documents").text
    assert "No text layer" in page and "nothing read" in page and "Confirm this value" in page
    facts = {f.name: f for f in registry.get("documents").facts(session, scan_doc.id)}
    r = post(signed_in, f"/admin/loans/{loan.id}/facts/{facts['full_name'].id}/confirm")
    assert r.status_code == 400 and "enter the value" in r.text
    r = post(signed_in, f"/admin/loans/{loan.id}/facts/{facts['full_name'].id}/confirm", value="Pat Example")
    assert r.status_code == 303
    r = post(signed_in, f"/admin/loans/{loan.id}/facts/{facts['expiration_date'].id}/confirm", value="2030-01-31")
    assert r.status_code == 303
    session.expire_all()
    assert scan_doc.status == "accepted" and req_of(session, registry, loan, "photo_id").status == "accepted"


def test_waive_needs_a_reason_add_item_and_reject_document(signed_in, session, registry, loan):
    req = req_of(session, registry, loan, "photo_id")
    path = f"/admin/loans/{loan.id}/requirements/{req.id}/waive"
    r = post(signed_in, path, reason="  ")
    assert r.status_code == 400 and "Reason is required" in r.text
    session.expire_all()
    assert req.status == "needed"
    r = post(signed_in, path, reason="Seen in person")
    assert r.status_code == 303 and r.headers["location"].endswith("msg=waived")
    session.expire_all()
    assert req.status == "waived" and req.note == "Seen in person"
    assert upload(signed_in, loan, req).status_code == 400  # nothing is collected for a waived item

    r = post(signed_in, f"/admin/loans/{loan.id}/requirements", code="nope")
    assert r.status_code == 400 and "Choose a document type" in r.text
    r = post(signed_in, f"/admin/loans/{loan.id}/requirements", code="passport", note="Foreign national")
    assert r.status_code == 303
    page = signed_in.get(f"/admin/loans/{loan.id}/documents").text
    assert "Passport and visa" in page and "Foreign national" in page

    _, doc = uploaded_and_read(signed_in, session, registry, loan)
    reject = f"/admin/loans/{loan.id}/documents/{doc.id}/reject"
    assert post(signed_in, reject, reason="").status_code == 400
    assert post(signed_in, reject, reason="Page 2 is missing").status_code == 303
    session.expire_all()
    assert doc.status == "rejected" and doc.review_note == "Page 2 is missing"
    assert "Page 2 is missing" in signed_in.get(f"/admin/loans/{loan.id}/documents").text
    # No decisions on a rejected document's facts.
    fact = session.scalars(select(Fact).where(Fact.document_id == doc.id)).first()
    r = post(signed_in, f"/admin/loans/{loan.id}/facts/{fact.id}/confirm")
    assert r.status_code == 400 and "no longer waiting" in r.text


def test_download_returns_the_original_bytes_with_safety_headers(signed_in, session, registry, loan):
    _, doc = uploaded_and_read(signed_in, session, registry, loan)
    r = post(signed_in, f"/admin/loans/{loan.id}/documents/{doc.id}/download")
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/documents/open/")
    got = signed_in.get(r.headers["location"])
    assert got.status_code == 200 and got.content == STATEMENT
    assert got.headers["content-type"] == "application/pdf"
    assert got.headers["content-disposition"] == 'attachment; filename="statement.pdf"'
    assert got.headers["x-content-type-options"] == "nosniff" and got.headers["cache-control"] == "no-store"


def test_expired_forged_and_foreign_tokens_are_refused(client, owner, processor, session, registry, company, loan):
    login(client, owner)
    _, doc = uploaded_and_read(client, session, registry, loan)
    url = "/admin/documents/open/"
    expired = storage.sign_link(doc.id, owner.id, now=utcnow() - timedelta(hours=1))
    r = client.get(url + expired)
    assert r.status_code == 403 and r.content == b"" and r.headers["cache-control"] == "no-store"
    forged = storage.sign_link(doc.id, owner.id)
    for bad in (forged[:-3] + ("AAA" if not forged.endswith("AAA") else "BBB"), "garbage", "a.b"):
        assert client.get(url + bad).status_code == 403
    # A link issued to someone else is no use to the signed-in user.
    assert client.get(url + storage.sign_link(doc.id, processor.id)).status_code == 403
    assert client.get(url + storage.sign_link(doc.id, owner.id)).status_code == 200


def test_other_companys_files_are_not_found(client, owner, session, registry, company, loan):
    login(client, owner)
    other = session.scalars(select(Company).where(Company.id != company.id)).first()
    other = other or Company(slug="other", name="Other")
    session.add(other)
    session.commit()
    intake = registry.get("intake")
    foreign = intake.start(session, other.id, section="investor", actor="t",
                           borrower={"full_name": "Eve Other", "email": "eve@example.com", "phone": "2145550101",
                                     "credit_score_estimate": 700})
    pod = registry.get("documents")
    freq = pod.add_requirement(session, foreign, code="photo_id", actor="t")
    fdoc = pod.upload(session, foreign, STATEMENT, filename="theirs.pdf", actor="t", requirement=freq)
    pod.read(session, fdoc)  # the sandbox reader answers; leaves facts to decide
    session.commit()
    ffact = session.scalars(select(Fact).where(Fact.document_id == fdoc.id)).first()
    ffact_id = ffact.id if ffact else 1

    assert client.get(f"/admin/loans/{foreign.id}/documents").status_code == 404
    assert client.get("/admin/documents/open/" + storage.sign_link(fdoc.id, owner.id)).status_code == 404
    # Mixing ids: my loan with their rows is "not found" too, and nothing changes.
    mine = f"/admin/loans/{loan.id}"
    for path, data in ((f"{mine}/documents/{fdoc.id}/reject", {"reason": "x"}),
                       (f"{mine}/documents/{fdoc.id}/download", {}),
                       (f"{mine}/requirements/{freq.id}/waive", {"reason": "x"}),
                       (f"{mine}/facts/{ffact_id}/reject", {}),
                       (f"/admin/loans/{foreign.id}/requirements", {"code": "passport"}),
                       (f"/admin/loans/{foreign.id}/documents/{fdoc.id}/reject", {"reason": "x"})):
        assert post(client, path, **data).status_code == 404, path
    r = client.post(f"{mine}/requirements/{freq.id}/upload", data={"csrf_token": csrf(client)},
                    files={"file": ("a.pdf", STATEMENT, "application/pdf")})
    assert r.status_code == 404
    session.expire_all()
    assert session.get(Document, fdoc.id).status != "rejected" and session.get(Requirement, freq.id).status != "waived"


def test_missing_or_wrong_csrf_is_refused(signed_in, session, registry, loan):
    req = req_of(session, registry, loan, "photo_id")
    for token in ("", "wrong"):
        r = signed_in.post(f"/admin/loans/{loan.id}/requirements/{req.id}/waive", data={"csrf_token": token, "reason": "x"})
        assert r.status_code == 403
        r = upload(signed_in, loan, req, token=token)
        assert r.status_code == 403
    assert signed_in.post(f"/admin/loans/{loan.id}/requirements", data={"code": "passport"}).status_code == 403
    assert signed_in.post(f"/admin/loans/{loan.id}/documents/1/download", data={}).status_code == 403
    session.expire_all()
    assert req.status == "needed" and session.scalars(select(Document)).all() == []


def test_roles_and_sign_in(client, viewer, owner, session, registry, loan):
    anon = client.get(f"/admin/loans/{loan.id}/documents")
    assert anon.status_code == 303 and anon.headers["location"] == "/admin/sign-in"
    assert client.get("/admin/documents/open/x").status_code == 303

    login(client, owner)
    _, doc = uploaded_and_read(client, session, registry, loan)
    client.cookies.clear()
    req = req_of(session, registry, loan, "photo_id")
    login(client, viewer)
    page = client.get(f"/admin/loans/{loan.id}/documents")  # may read
    assert page.status_code == 200 and "statement.pdf" in page.text
    assert 'type="file"' not in page.text and "Waive" not in page.text and "Add an item" not in page.text
    assert "Confirm" not in page.text and "Reject this document" not in page.text
    fact = session.scalars(select(Fact).where(Fact.document_id == doc.id)).first()
    for path, data in ((f"/admin/loans/{loan.id}/requirements/{req.id}/waive", {"reason": "x"}),
                       (f"/admin/loans/{loan.id}/requirements", {"code": "passport"}),
                       (f"/admin/loans/{loan.id}/documents/{doc.id}/reject", {"reason": "x"}),
                       (f"/admin/loans/{loan.id}/facts/{fact.id}/confirm", {})):
        assert post(client, path, **data).status_code == 403
    assert upload(client, loan, req).status_code == 403
    session.expire_all()
    assert fact.status == "proposed" and req.status == "needed"
    # Reading includes downloading one's own link.
    r = post(client, f"/admin/loans/{loan.id}/documents/{doc.id}/download")
    assert r.status_code == 303 and client.get(r.headers["location"]).content == STATEMENT
