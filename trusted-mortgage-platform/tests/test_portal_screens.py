import re

import pytest
from sqlalchemy import select

from tmap.kernel import crypto, storage
from tmap.pods.access import pod as access_pod
from tmap.pods.documents.pod import Document
from tmap.pods.portal.pod import Grant, Link

from .test_admin_screens import PW, csrf, login, new_client
from .test_documents import make_pdf
from .test_portal import PAT, completed, token_in

LEE = "lee@example.com"
SENT = "If that address has a loan with us, we have emailed a sign-in link."


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setenv("TMAP_STORAGE_DIR", str(tmp_path / "store"))
    monkeypatch.setitem(access_pod.SCRYPT, "n", 2**10)


@pytest.fixture
def loan(session, registry, company):
    return completed(session, registry, company)


@pytest.fixture
def portal(registry):
    return registry.get("portal")


@pytest.fixture
def borrower(factory, registry, loan):
    """A client that has asked for a link and used it."""
    client = new_client(factory, registry)
    sign_in(client, registry)
    return client


_FACTORY = []


@pytest.fixture(autouse=True)
def _remember_factory(factory):
    _FACTORY[:] = [factory]


def deliver(registry, client=None):
    """What the worker does a moment later: send the queued mail."""
    with _FACTORY[0]() as s:
        registry.get("portal").deliver(s)
        s.commit()


def sign_in(client, registry, email=PAT):
    portal = registry.get("portal")
    assert client.post("/portal/sign-in", data={"email": email}).status_code == 200
    deliver(registry, client)
    r = client.post(f"/portal/link/{token_in(portal.mailer.sent[-1])}")
    assert r.status_code == 303 and r.headers["location"] == "/portal"
    return client


def page_token(r) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', r.text).group(1)


def bt(client, loan) -> str:
    return page_token(client.get(f"/portal/loans/{loan.id}"))


def item_id(session, registry, loan, code="bank_statement") -> int:
    return next(r for r in registry.get("documents").requirements(session, loan.id) if r.code == code).id


PDF = make_pdf(["Statement", "Pat Example " * 6])


def send_file(client, loan, item, data=PDF, name="stmt.pdf", token=None, loan_id=None):
    data_fields = {} if token == "" else {"csrf_token": token or bt(client, loan)}
    return client.post(f"/portal/loans/{loan_id or loan.id}/items/{item}/upload", data=data_fields,
                       files={"file": (name, data, "application/octet-stream")})


# -- sign-in -----------------------------------------------------------------
def test_asking_for_a_link_looks_the_same_for_known_and_unknown_addresses(factory, registry, loan, portal):
    client = new_client(factory, registry)
    before = len(portal.mailer.sent)
    known = client.post("/portal/sign-in", data={"email": PAT})
    assert len(portal.mailer.sent) == before  # nothing is sent inside the request
    deliver(registry, client)
    sent_for_known = len(portal.mailer.sent) - before
    unknown = client.post("/portal/sign-in", data={"email": "nobody@example.com"})
    junk = client.post("/portal/sign-in", data={"email": "not an email"})
    assert sent_for_known == 1 and len(portal.mailer.sent) == before + 1  # nothing for the others
    assert known.status_code == unknown.status_code == junk.status_code == 200
    assert known.text == unknown.text == junk.text and SENT in known.text
    assert "set-cookie" not in known.headers


def test_the_sign_in_page_is_a_plain_form(factory, registry, loan):
    r = new_client(factory, registry).get("/portal")
    assert r.status_code == 200 and 'name="email"' in r.text and "/portal/sign-in" in r.text
    assert "/admin" not in r.text  # no staff navigation


def test_opening_a_link_does_not_use_it_up_and_the_button_signs_in(factory, registry, loan, portal, session):
    client = new_client(factory, registry)
    client.post("/portal/sign-in", data={"email": PAT})
    deliver(registry, client)
    raw = token_in(portal.mailer.sent[-1])
    for _ in range(2):  # a mail scanner opening it, then the borrower
        r = client.get(f"/portal/link/{raw}")
        assert r.status_code == 200 and "Continue to your portal" in r.text and "set-cookie" not in r.headers
        assert r.headers["referrer-policy"] == "no-referrer" and "no-store" in r.headers["cache-control"]
    assert client.get("/portal", follow_redirects=False).text.count("sign-in") >= 1  # still signed out
    r = client.post(f"/portal/link/{raw}")
    assert r.status_code == 303 and r.headers["location"] == "/portal"
    cookie = r.headers["set-cookie"].lower()
    assert "tmap_portal=" in cookie and "httponly" in cookie and "samesite=lax" in cookie
    assert "path=/portal" in cookie and "secure" in cookie
    assert 0 < int(re.search(r"max-age=(\d+)", cookie).group(1)) <= 8 * 3600
    home = client.get("/portal")
    assert "Loan file" in home.text and "items to send" in home.text or "item to send" in home.text


def test_a_link_only_works_by_post_and_only_once(factory, registry, loan, portal):
    client = new_client(factory, registry)
    client.post("/portal/sign-in", data={"email": PAT})
    deliver(registry, client)
    raw = token_in(portal.mailer.sent[-1])
    assert client.put(f"/portal/link/{raw}").status_code == 405
    assert client.post(f"/portal/link/{raw}").status_code == 303
    again = new_client(factory, registry)
    used = again.post(f"/portal/link/{raw}")
    assert used.status_code == 200 and "expired or was already used" in used.text
    assert 'name="email"' in used.text and "set-cookie" not in used.headers
    shown = again.get(f"/portal/link/{raw}")
    assert "expired or was already used" in shown.text and "Continue to your portal" not in shown.text


def test_an_expired_or_made_up_link_shows_the_expired_page(factory, registry, loan, portal, session):
    client = new_client(factory, registry)
    client.post("/portal/sign-in", data={"email": PAT})
    deliver(registry, client)
    raw = token_in(portal.mailer.sent[-1])
    link = session.scalars(select(Link).order_by(Link.id.desc())).first()
    link.expires_at = link.created_at  # already past
    session.commit()
    for r in (client.get(f"/portal/link/{raw}"), client.post(f"/portal/link/{raw}"),
              client.get("/portal/link/made-up"), client.post("/portal/link/" + "x" * 500)):
        assert r.status_code == 200 and "expired or was already used" in r.text and "set-cookie" not in r.headers
    assert client.get("/portal/loans/1").status_code == 303  # nobody got in


# -- seeing and sending -----------------------------------------------------------
def test_a_borrower_sees_only_their_own_loan(session, registry, company, factory, loan):
    theirs = completed(session, registry, company, email=LEE, name="Lee Other")
    me = sign_in(new_client(factory, registry), registry)
    mine_page = me.get(f"/portal/loans/{loan.id}")
    assert mine_page.status_code == 200 and "Lee" not in mine_page.text
    assert "Government photo ID" in mine_page.text and "Send this file" in mine_page.text
    home = me.get("/portal")
    assert f"/portal/loans/{loan.id}" in home.text and f"/portal/loans/{theirs.id}" not in home.text
    other, missing = me.get(f"/portal/loans/{theirs.id}"), me.get("/portal/loans/99999")
    assert other.status_code == missing.status_code == 404 and other.text == missing.text
    assert me.get("/portal/loans/abc").status_code == 404
    # Another loan's checklist item, sent through my own loan or through theirs: both 404, nothing stored.
    their_item = item_id(session, registry, theirs)
    tok = bt(me, loan)
    assert send_file(me, loan, their_item, token=tok).status_code == 404
    assert send_file(me, loan, their_item, token=tok, loan_id=theirs.id).status_code == 404
    assert send_file(me, loan, 99999, token=tok).status_code == 404
    assert me.post(f"/portal/loans/{theirs.id}/messages", data={"csrf_token": tok, "body": "hi"}).status_code == 404
    assert session.scalars(select(Document)).all() == []


def test_a_borrower_can_send_a_file_and_it_shows(session, registry, borrower, loan):
    item = item_id(session, registry, loan)
    r = send_file(borrower, loan, item)
    assert r.status_code == 303 and r.headers["location"] == f"/portal/loans/{loan.id}?msg=uploaded"
    shown = borrower.get(r.headers["location"])
    assert "We received your file" in shown.text and "stmt.pdf" in shown.text
    session.expire_all()
    doc = session.scalars(select(Document)).one()
    assert doc.uploaded_by == f"borrower:{PAT}" and doc.requirement_id == item


def test_a_wrong_kind_of_file_and_an_empty_choice_are_refused_with_a_plain_message(session, registry, borrower, loan):
    item = item_id(session, registry, loan)
    bad = send_file(borrower, loan, item, data=b"just some text", name="notes.txt")
    assert bad.status_code == 400 and "Only PDF, JPEG, PNG and Excel files are accepted." in bad.text
    empty = borrower.post(f"/portal/loans/{loan.id}/items/{item}/upload",
                          files={"csrf_token": (None, bt(borrower, loan))})  # a form with no file chosen
    assert empty.status_code == 400 and "Choose a file to send." in empty.text
    session.expire_all()
    assert session.scalars(select(Document)).all() == []


def test_an_oversize_file_is_refused_and_not_stored(session, registry, borrower, loan, monkeypatch):
    item = item_id(session, registry, loan)
    tok = bt(borrower, loan)
    monkeypatch.setattr(storage, "MAX_BYTES", 1024)
    r = send_file(borrower, loan, item, data=PDF + b"0" * 200_000, token=tok)
    assert r.status_code == 413 and "Files must be" in r.text and "MB or smaller" in r.text
    session.expire_all()
    assert session.scalars(select(Document)).all() == []


def test_a_message_is_sent_and_blank_or_long_ones_are_refused(session, registry, borrower, loan):
    tok = bt(borrower, loan)
    r = borrower.post(f"/portal/loans/{loan.id}/messages", data={"csrf_token": tok, "body": "When is closing?"})
    assert r.status_code == 303
    assert "When is closing?" in borrower.get(r.headers["location"]).text
    blank = borrower.post(f"/portal/loans/{loan.id}/messages", data={"csrf_token": tok, "body": "  "})
    assert blank.status_code == 400 and "Write a message first." in blank.text
    long = borrower.post(f"/portal/loans/{loan.id}/messages", data={"csrf_token": tok, "body": "x" * 5000})
    assert long.status_code == 400 and "4000 characters" in long.text


def test_a_message_is_shown_escaped(borrower, loan):
    tok = bt(borrower, loan)
    borrower.post(f"/portal/loans/{loan.id}/messages", data={"csrf_token": tok, "body": "<script>alert(1)</script>"})
    page = borrower.get(f"/portal/loans/{loan.id}").text
    assert "<script>alert" not in page and "&lt;script&gt;" in page


# -- CSRF and sign-out ---------------------------------------------------------------
def test_changes_without_the_csrf_token_are_refused(session, registry, borrower, loan):
    item = item_id(session, registry, loan)
    assert send_file(borrower, loan, item, token="").status_code == 403
    assert send_file(borrower, loan, item, token="wrong").status_code == 403
    assert borrower.post(f"/portal/loans/{loan.id}/messages", data={"body": "hello"}).status_code == 403
    assert borrower.post(f"/portal/loans/{loan.id}/messages", data={"csrf_token": "no", "body": "hello"}).status_code == 403
    assert borrower.post("/portal/sign-out").status_code == 403
    session.expire_all()
    assert session.scalars(select(Document)).all() == []
    assert "hello" not in borrower.get(f"/portal/loans/{loan.id}").text
    assert borrower.get(f"/portal/loans/{loan.id}").status_code == 200  # still signed in


def test_signing_out_ends_the_session_for_good(factory, registry, borrower, loan):
    old = borrower.cookies.get("tmap_portal")
    assert old
    r = borrower.post("/portal/sign-out", data={"csrf_token": bt(borrower, loan)})
    assert r.status_code == 303 and r.headers["location"] == "/portal"
    assert "tmap_portal=" in r.headers["set-cookie"].lower() and "max-age=0" in r.headers["set-cookie"].lower()
    replay = new_client(factory, registry)
    replay.cookies.set("tmap_portal", old, path="/portal")
    after = replay.get(f"/portal/loans/{loan.id}")
    assert after.status_code == 303 and after.headers["location"] == "/portal"
    assert 'name="email"' in replay.get("/portal").text


def test_the_session_cookie_is_not_sent_outside_the_portal(borrower):
    # Path=/portal keeps it away from /admin and the public site.
    cookie = next(c for c in borrower.cookies.jar if c.name == "tmap_portal")
    assert cookie.path == "/portal" and cookie.secure


# -- headers ---------------------------------------------------------------------------
def test_every_response_is_no_store_with_security_headers(session, registry, factory, borrower, loan):
    item = item_id(session, registry, loan)
    tok = bt(borrower, loan)
    anon = new_client(factory, registry)
    responses = [
        anon.get("/portal"), anon.post("/portal/sign-in", data={"email": PAT}), anon.get("/portal/link/x"),
        anon.post("/portal/link/x"), anon.get(f"/portal/loans/{loan.id}"),
        borrower.get("/portal"), borrower.get(f"/portal/loans/{loan.id}"), borrower.get("/portal/loans/999"),
        send_file(borrower, loan, item, token=tok),
        borrower.post(f"/portal/loans/{loan.id}/messages", data={"csrf_token": tok, "body": "hi"}),
        borrower.post("/portal/sign-out"),
    ]
    for r in responses:
        assert "no-store" in r.headers["cache-control"], r.request.url
        assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
        assert "default-src 'none'" in r.headers["content-security-policy"]
    assert "<script" not in borrower.get(f"/portal/loans/{loan.id}").text.lower()


# -- staff -------------------------------------------------------------------------------
@pytest.fixture
def staff(factory, registry, session, company):
    user = registry.get("access").create_user(session, company.id, email="owner@example.com",
                                              full_name="The Owner", password=PW)
    session.commit()
    client = new_client(factory, registry)
    login(client, user)
    return client


def test_a_staff_reply_reaches_the_borrower_and_their_message_reaches_staff(staff, borrower, loan):
    borrower.post(f"/portal/loans/{loan.id}/messages", data={"csrf_token": bt(borrower, loan), "body": "Any news?"})
    docs = staff.get(f"/admin/loans/{loan.id}/documents")
    assert "Any news?" in docs.text and "Borrower portal" in docs.text and pat_visible(docs.text)
    r = staff.post(f"/admin/loans/{loan.id}/portal/reply", data={"csrf_token": csrf(staff), "body": "Closing is the 15th."})
    assert r.status_code == 303 and r.headers["location"].endswith("msg=replied")
    mine = borrower.get(f"/portal/loans/{loan.id}").text
    assert "Closing is the 15th." in mine and "Your loan team" in mine
    assert "owner@example.com" not in mine and "The Owner" not in mine  # no staff addresses
    assert "Closing is the 15th." in staff.get(f"/admin/loans/{loan.id}/documents").text


def pat_visible(text: str) -> bool:
    return PAT in text


def test_staff_changes_need_the_staff_csrf_token_and_a_valid_reply(staff, loan):
    base = f"/admin/loans/{loan.id}/portal"
    assert staff.post(f"{base}/reply", data={"body": "x"}).status_code == 403
    assert staff.post(f"{base}/grant", data={"email": "a@example.com"}).status_code == 403
    bad = staff.post(f"{base}/reply", data={"csrf_token": csrf(staff), "body": " "})
    assert bad.status_code == 303 and bad.headers["location"].endswith("msg=bad_reply")
    assert "A reply must be" in staff.get(bad.headers["location"]).text
    badmail = staff.post(f"{base}/grant", data={"csrf_token": csrf(staff), "email": "nope"})
    assert badmail.headers["location"].endswith("msg=bad_grant")


def test_revoking_access_removes_the_borrower_at_once(session, staff, borrower, loan):
    page = staff.get(f"/admin/loans/{loan.id}/documents").text
    assert "Revoke" in page
    grant = session.scalar(select(Grant).where(Grant.loan_file_id == loan.id, Grant.email == PAT))
    r = staff.post(f"/admin/loans/{loan.id}/portal/grants/{grant.id}/revoke", data={"csrf_token": csrf(staff)})
    assert r.status_code == 303 and r.headers["location"].endswith("msg=revoked")
    assert borrower.get(f"/portal/loans/{loan.id}").status_code == 303  # session ended
    assert 'name="email"' in borrower.get("/portal").text


def test_granting_access_lets_a_new_email_ask_for_a_link(session, registry, factory, staff, loan, portal):
    r = staff.post(f"/admin/loans/{loan.id}/portal/grant", data={"csrf_token": csrf(staff), "email": "Co@Example.com"})
    assert r.headers["location"].endswith("msg=granted")
    assert "co@example.com" in staff.get(f"/admin/loans/{loan.id}/documents").text
    guest = sign_in(new_client(factory, registry), registry, email="co@example.com")
    assert guest.get(f"/portal/loans/{loan.id}").status_code == 200


def test_staff_cannot_revoke_a_grant_of_another_file(session, registry, company, staff, loan):
    other = completed(session, registry, company, email=LEE, name="Lee Other")
    grant = session.scalar(select(Grant).where(Grant.loan_file_id == other.id))
    r = staff.post(f"/admin/loans/{loan.id}/portal/grants/{grant.id}/revoke", data={"csrf_token": csrf(staff)})
    assert r.status_code == 404
    session.expire_all()
    assert session.get(Grant, grant.id).revoked_at is None


def test_the_staff_routes_need_a_staff_sign_in(factory, registry, loan):
    r = new_client(factory, registry).post(f"/admin/loans/{loan.id}/portal/reply", data={"body": "x"})
    assert r.status_code == 303 and r.headers["location"] == "/admin/sign-in"
