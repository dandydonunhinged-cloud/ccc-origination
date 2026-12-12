import re
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from tmap.kernel import bus, crypto, sentinel
from tmap.kernel.models import Event, Task
from tmap.pods.portal.pod import ABSOLUTE, IDLE, LINK_TTL, Link

from .conftest import T0
from .test_documents import make_pdf
from .test_pricing import reference_file

PAT = "pat@example.com"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setenv("TMAP_STORAGE_DIR", str(tmp_path / "store"))


def token_in(mail: dict) -> str:
    return re.search(r"/portal/link/(\S+)", mail["body"]).group(1)


def completed(session, registry, company, email=PAT, name="Pat Example"):
    intake = registry.get("intake")
    loan = reference_file(session, registry, company)
    borrower = next(p for p in intake.parties(session, loan) if p.role == "borrower")
    borrower.email, borrower.full_name = email, name
    intake.complete(session, loan, actor="owner")
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=1))
    return loan


def sign_in(session, registry, company, email=PAT, now=T0):
    portal = registry.get("portal")
    portal.request_link(session, company.id, email, ip="203.0.113.9", now=now)
    portal.deliver(session)
    raw = token_in(portal.mailer.sent[-1])
    ps, _ = portal.redeem(session, company.id, raw, now=now)
    return ps


def test_signers_get_access_and_an_invitation_without_loan_details(session, registry, company):
    loan = completed(session, registry, company)
    portal = registry.get("portal")
    assert portal.loan_ids_for_email(session, company.id, "PAT@example.com ") == [loan.id]
    [invite] = portal.mailer.sent
    assert invite["to"] == PAT and "/portal/link/" in invite["body"]
    assert "400,000" not in invite["body"] and "Buy St" not in invite["body"]
    # The raw token is never stored.
    assert session.scalar(select(Link.token_hash)) != token_in(invite)


def test_asking_for_a_link_reveals_nothing_and_is_rate_limited(session, registry, company):
    completed(session, registry, company)
    portal = registry.get("portal")
    before = len(portal.mailer.sent)
    assert portal.request_link(session, company.id, "nobody@example.com", ip="1.2.3.4", now=T0) is None
    portal.deliver(session)
    assert len(portal.mailer.sent) == before
    for i in range(5):
        portal.request_link(session, company.id, PAT, ip="1.2.3.4", now=T0 + timedelta(minutes=i))
        portal.deliver(session)
    # The invite plus two requests make three in 15 minutes; later requests send nothing.
    assert len([m for m in portal.mailer.sent if m["to"] == PAT]) == 3


def test_links_work_once_expire_and_are_replaced_by_newer_ones(session, registry, company):
    completed(session, registry, company)
    portal = registry.get("portal")
    first = token_in(portal.mailer.sent[-1])
    portal.request_link(session, company.id, PAT, ip=None, now=T0 + timedelta(minutes=2))
    portal.deliver(session)
    second = token_in(portal.mailer.sent[-1])
    assert portal.redeem(session, company.id, first, now=T0 + timedelta(minutes=3)) is None  # superseded
    assert portal.link_is_open(session, company.id, second, now=T0 + timedelta(minutes=3))
    assert portal.redeem(session, company.id, second, now=T0 + timedelta(minutes=3)) is not None
    assert portal.redeem(session, company.id, second, now=T0 + timedelta(minutes=4)) is None  # used
    portal.request_link(session, company.id, PAT, ip=None, now=T0 + timedelta(minutes=20))
    portal.deliver(session)
    late = token_in(portal.mailer.sent[-1])
    assert portal.redeem(session, company.id, late, now=T0 + timedelta(minutes=20) + LINK_TTL) is None
    assert portal.redeem(session, company.id, "made-up", now=T0) is None


def test_a_borrower_can_only_ever_see_their_own_loans_and_documents(session, registry, company):
    """The pod's done criterion."""
    mine = completed(session, registry, company)
    theirs = completed(session, registry, company, email="lee@example.com", name="Lee Other")
    portal, documents = registry.get("portal"), registry.get("documents")
    ps = sign_in(session, registry, company, now=T0 + timedelta(minutes=2))
    assert portal.loan_ids_for(session, ps) == [mine.id]
    assert portal.loan_for(session, ps, theirs.id) is None and portal.loan_for(session, ps, "x") is None
    assert portal.loan_for(session, ps, mine.id).id == mine.id
    their_req = documents.requirements(session, theirs.id)[0]
    with pytest.raises(LookupError):  # their checklist item, through my loan
        portal.upload(session, ps, mine, their_req.id, make_pdf(["x" * 60]), "x.pdf")
    status = portal.status(session, ps, mine)
    assert {i["id"] for i in status["items"]} <= {r.id for r in documents.requirements(session, mine.id)}
    assert "Lee" not in str(status)
    # Revoking the only grant ends the session at once.
    from tmap.pods.portal.pod import Grant
    grant = session.scalar(select(Grant).where(Grant.loan_file_id == mine.id))
    portal.revoke(session, grant, actor="owner")
    assert ps.revoked_at is not None


def test_sessions_end_when_idle_or_too_old(session, registry, company):
    completed(session, registry, company)
    portal = registry.get("portal")
    portal.request_link(session, company.id, PAT, ip=None, now=T0)
    portal.deliver(session)
    ps, raw = portal.redeem(session, company.id, token_in(portal.mailer.sent[-1]), now=T0)
    assert portal.authenticate(session, company.id, raw, now=T0 + IDLE - timedelta(seconds=1)) is ps
    assert portal.authenticate(session, company.id, raw, now=T0 + 2 * IDLE) is None
    t = T0
    while t < T0 + ABSOLUTE - IDLE:
        t += IDLE - timedelta(minutes=1)
        portal.authenticate(session, company.id, raw, now=t)
    assert portal.authenticate(session, company.id, raw, now=T0 + ABSOLUTE) is None
    assert not portal.csrf_ok(ps, "wrong") and portal.csrf_ok(ps, ps.csrf_token)


def test_upload_and_messages(session, registry, company):
    loan = completed(session, registry, company)
    portal, documents = registry.get("portal"), registry.get("documents")
    ps = sign_in(session, registry, company)
    req = next(r for r in documents.requirements(session, loan.id) if r.code == "bank_statement")
    doc = portal.upload(session, ps, loan, req.id, make_pdf(["Statement", "Pat Example " * 6]), "stmt.pdf",
                        now=T0)
    assert doc.uploaded_by == f"borrower:{PAT}"
    assert session.scalars(select(Event).where(Event.type == "borrower.document.uploaded")).one()
    portal.send_message(session, ps, loan, "When is closing?", now=T0)
    task = session.scalars(select(Task).where(Task.kind == "reply_to_borrower")).one()
    with pytest.raises(ValueError):
        portal.send_message(session, ps, loan, " ")
    sent = len(portal.mailer.sent)
    portal.staff_reply(session, loan, "Target is the 15th.", actor="owner", now=T0 + timedelta(hours=1))
    portal.deliver(session)
    assert task.done_at is not None and len(portal.mailer.sent) == sent + 1
    assert "15th" not in portal.mailer.sent[-1]["body"]  # the email only says there is an update
    msgs = portal.status(session, ps, loan)["messages"]
    assert [m["from"] for m in msgs][-2:] == ["you", "your loan team"]


def test_undelivered_links_are_resent_once(session, registry, company):
    class Down:
        sent = []
        def send(self, *a):
            raise ConnectionError("mail vendor down")
    portal = registry.get("portal")
    portal.mailer = Down()
    completed(session, registry, company)
    assert session.scalars(select(Link)).one().delivery == "failed"
    sentinel.run_checks(session, registry, now=T0 + timedelta(minutes=10))
    links = session.scalars(select(Link).order_by(Link.id)).all()
    assert len(links) == 2 and links[0].resent and links[1].purpose == "resend"
    sentinel.run_checks(session, registry, now=T0 + timedelta(minutes=20))
    assert len(session.scalars(select(Link)).all()) == 2  # once only


def test_expected_lender_items_missing_from_the_checklist_are_added_and_explained(session, registry, company):
    loan = completed(session, registry, company)
    portal, documents = registry.get("portal"), registry.get("documents")
    for r in documents.requirements(session, loan.id):
        if r.code in ("lease", "rent_roll"):
            session.delete(r)
    session.flush()
    portal.on_condition_opened(session, SimpleNamespace(payload={
        "loan_file_id": loan.id, "condition_id": 1, "code": "lease", "origin": "predicted"}))
    added = [r for r in documents.requirements(session, loan.id) if r.code == "lease"]
    assert len(added) == 1 and added[0].source == "underwriting"
    ps = sign_in(session, registry, company)
    assert "now on your checklist" in portal.status(session, ps, loan)["messages"][-1]["body"]
    # Third-party items (an appraisal) are not the borrower's to send.
    n = len(documents.requirements(session, loan.id))
    portal.on_condition_opened(session, SimpleNamespace(payload={
        "loan_file_id": loan.id, "condition_id": 2, "code": "appraisal", "origin": "predicted"}))
    assert len(documents.requirements(session, loan.id)) == n


def test_weekly_review_measures_request_to_upload(session, registry, company):
    loan = completed(session, registry, company)
    portal, documents = registry.get("portal"), registry.get("documents")
    ps = sign_in(session, registry, company)
    req = documents.requirements(session, loan.id)[0]
    req.created_at = T0
    portal.upload(session, ps, loan, req.id, make_pdf(["ID", "Pat Example " * 6]), "id.pdf",
                  now=T0 + timedelta(hours=6))
    [report] = portal.optimize(session, T0 + timedelta(days=1))
    assert report["uploads"] == 1 and report["median_hours"] == 6.0


def test_staff_grants_send_an_invitation_and_loans_have_a_label(session, registry, company):
    loan = completed(session, registry, company)
    portal = registry.get("portal")
    portal.deliver(session)
    before = len(portal.mailer.sent)
    portal.grant(session, loan, "Co.Signer@Example.com", actor="owner")
    assert len(portal.mailer.sent) == before  # queued, not sent in the request
    portal.deliver(session)
    assert portal.mailer.sent[-1]["to"] == "co.signer@example.com"
    ps = sign_in(session, registry, company)
    assert portal.status(session, ps, loan)["label"] == "1 Buy St and 2 more"


def test_client_address_and_scheme_behind_a_proxy(monkeypatch):
    from starlette.requests import Request
    from tmap.kernel.web import client_ip, is_https

    def req(headers):
        return Request({"type": "http", "scheme": "http", "client": ("10.0.0.2", 1234), "server": ("x", 80),
                        "path": "/", "headers": [(k.encode(), v.encode()) for k, v in headers.items()]})

    spoof = {"x-forwarded-for": "6.6.6.6, 198.51.100.7", "x-forwarded-proto": "https"}
    monkeypatch.delenv("TMAP_TRUSTED_PROXY_HOPS", raising=False)
    assert client_ip(req(spoof)) == "10.0.0.2" and not is_https(req(spoof))  # headers ignored by default
    monkeypatch.setenv("TMAP_TRUSTED_PROXY_HOPS", "1")
    assert client_ip(req(spoof)) == "198.51.100.7" and is_https(req(spoof))  # the entry our proxy added
