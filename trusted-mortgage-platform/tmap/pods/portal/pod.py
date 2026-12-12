"""Borrower portal: sign-in by emailed link, uploads against the checklist, messages and status.

Security model
- A borrower is an email address granted access to specific loan files (`Grant`). Every read goes
  through `loan_ids_for(portal_session)`; nothing takes a loan id from the borrower without checking it.
- Sign-in links are single-use, expire in 15 minutes, and are stored only as a hash. Asking for a
  link gives the same answer whether or not the address has a loan, and is rate limited.
- The emailed link opens a page with a button; only pressing it (a POST) signs in, so mail scanners
  that open links cannot use them up or sign in.
- Portal sessions are separate from staff sessions: their own cookie, 30 minutes idle, 8 hours at most.
- Emails carry no loan details: only that there is something to see, and the link.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from datetime import datetime, timedelta
from statistics import median
from typing import Any

from sqlalchemy import Boolean, ForeignKey, Integer, String, Text, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Task, audit, get_setting
from tmap.kernel.pod import Check, CheckResult, Pod

LINK_TTL = timedelta(minutes=15)
IDLE = timedelta(minutes=30)
ABSOLUTE = timedelta(hours=8)
LINKS_PER_EMAIL = 3          # per 15 minutes
LINKS_PER_IP = 10            # per 15 minutes
UNDELIVERED_AFTER = timedelta(minutes=5)
MAX_MESSAGE = 4000
SIGNER_ROLES = ("borrower", "co_borrower", "guarantor")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[a-z]{2,}$", re.I)


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def norm_email(email: str) -> str:
    return (email or "").strip().lower()


class Grant(Base):
    __tablename__ = "portal_grants"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    party_id: Mapped[int | None] = mapped_column(Integer)
    email: Mapped[str] = mapped_column(String(320), index=True)
    granted_by: Mapped[str] = mapped_column(String(320))
    granted_at: Mapped[datetime] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    revoked_by: Mapped[str | None] = mapped_column(String(320))


class Link(Base):
    __tablename__ = "portal_links"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    purpose: Mapped[str] = mapped_column(String(12))  # sign_in | invite | resend
    ip: Mapped[str | None] = mapped_column(String(60), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    superseded: Mapped[bool] = mapped_column(Boolean, default=False)
    delivery: Mapped[str] = mapped_column(String(10), default="queued")  # queued | sent | failed
    delivery_error: Mapped[str | None] = mapped_column(String(200))
    resent: Mapped[bool] = mapped_column(Boolean, default=False)


class PortalSession(Base):
    __tablename__ = "portal_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class PortalMessage(Base):
    __tablename__ = "portal_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    direction: Mapped[str] = mapped_column(String(3))  # in (from borrower) | out (from staff or the system)
    author: Mapped[str] = mapped_column(String(320))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    read_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class SandboxMailer:
    """Sends nothing. Keeps the last messages in memory so a developer (or a test) can follow a link.
    Set TMAP_PORTAL_PRINT_LINKS=1 to print them to the console on a local machine."""
    live = False

    def __init__(self):
        self.sent: list[dict] = []

    def send(self, to: str, subject: str, body: str) -> str:
        self.sent = (self.sent + [{"to": to, "subject": subject, "body": body}])[-50:]
        if os.environ.get("TMAP_PORTAL_PRINT_LINKS") == "1":
            print(f"[portal sandbox] to={to} subject={subject}\n{body}\n")
        return "sandbox"


class PortalPod(Pod):
    name = "portal"
    emits = frozenset({"borrower.document.uploaded", "borrower.message.sent"})
    # Mail goes out from the worker, never inside the request that asked for it: a request for a
    # known address then takes as long as one for an unknown address.
    background_only = True

    def __init__(self, mailer=None):
        super().__init__()
        self.mailer = mailer or SandboxMailer()
        # (link id, to, subject, body). The raw link exists only here and in the email. If the process
        # stops before sending, the link stays "queued" and the self-check sends a fresh one.
        self._outbox: list[tuple[int | None, str, str, str]] = []

    def consumes(self):
        return {"loan.application.completed": self.on_completed,
                "underwriting.condition.opened": self.on_condition_opened}

    # -- access -------------------------------------------------------------------------------
    def on_completed(self, session: Session, event) -> None:
        """Everyone who signs for the loan gets access and an invitation."""
        from tmap.pods.intake.pod import LoanFile
        loan = session.get(LoanFile, event.payload["loan_file_id"])
        if loan is None:
            return
        for party in self.registry.get("intake").parties(session, loan):
            if party.role in SIGNER_ROLES and party.email and EMAIL_RE.match(norm_email(party.email)):
                self.grant(session, loan, party.email, actor="portal", party_id=party.id)

    def grant(self, session: Session, loan, email: str, *, actor: str, party_id: int | None = None,
              now: datetime | None = None, invite: bool = True) -> tuple[Grant, bool]:
        """Give an address access to a loan file; a new grant sends an invitation with a sign-in link."""
        email = norm_email(email)
        if not EMAIL_RE.match(email):
            raise ValueError("that is not an email address")
        existing = session.scalar(select(Grant).where(Grant.loan_file_id == loan.id, Grant.email == email,
                                                      Grant.revoked_at.is_(None)))
        if existing is not None:
            return existing, False
        g = Grant(company_id=loan.company_id, loan_file_id=loan.id, party_id=party_id, email=email,
                  granted_by=actor[:320], granted_at=now or utcnow())
        session.add(g)
        session.flush()
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="portal_grant", after={"grant_id": g.id})
        if invite:
            self._issue(session, loan.company_id, email, purpose="invite", ip=None, now=now or utcnow())
        return g, True

    def revoke(self, session: Session, grant: Grant, *, actor: str, now: datetime | None = None) -> None:
        now = now or utcnow()
        grant.revoked_at, grant.revoked_by = now, actor[:320]
        audit(session, company_id=grant.company_id, actor=actor, entity="loan_file", entity_id=grant.loan_file_id,
              action="portal_revoke", after={"grant_id": grant.id})
        if not self.loan_ids_for_email(session, grant.company_id, grant.email):
            # No loans left: end any session at once rather than at its next request.
            for ps in session.scalars(select(PortalSession).where(PortalSession.email == grant.email,
                                                                  PortalSession.company_id == grant.company_id,
                                                                  PortalSession.revoked_at.is_(None))):
                ps.revoked_at = now

    def loan_ids_for_email(self, session: Session, company_id: int, email: str) -> list[int]:
        return list(session.scalars(select(Grant.loan_file_id).where(
            Grant.company_id == company_id, Grant.email == norm_email(email), Grant.revoked_at.is_(None))
            .order_by(Grant.loan_file_id)).unique())

    def loan_ids_for(self, session: Session, ps: PortalSession) -> list[int]:
        return self.loan_ids_for_email(session, ps.company_id, ps.email)

    def loan_for(self, session: Session, ps: PortalSession, loan_id) -> Any:
        """The loan file, only if this borrower may see it. None otherwise; callers answer 404."""
        from tmap.pods.intake.pod import LoanFile
        try:
            loan_id = int(loan_id)
        except (TypeError, ValueError):
            return None
        if loan_id not in self.loan_ids_for(session, ps):
            return None
        loan = session.get(LoanFile, loan_id)
        return loan if loan is not None and loan.company_id == ps.company_id else None

    # -- links ----------------------------------------------------------------------------------
    def request_link(self, session: Session, company_id: int, email: str, *, ip: str | None,
                     now: datetime | None = None) -> None:
        """Always returns nothing: the caller shows the same message whatever happened."""
        now = now or utcnow()
        email = norm_email(email)
        if not EMAIL_RE.match(email) or not self.loan_ids_for_email(session, company_id, email):
            return
        window = now - timedelta(minutes=15)
        by_email = session.scalar(select(func.count()).select_from(Link).where(
            Link.email == email, Link.company_id == company_id, Link.created_at >= window)) or 0
        by_ip = session.scalar(select(func.count()).select_from(Link).where(
            Link.ip == ip, Link.created_at >= window)) or 0 if ip else 0
        if by_email >= LINKS_PER_EMAIL or by_ip >= LINKS_PER_IP:
            return
        self._issue(session, company_id, email, purpose="sign_in", ip=ip, now=now)

    def _issue(self, session: Session, company_id: int, email: str, *, purpose: str, ip: str | None,
               now: datetime) -> Link:
        raw = secrets.token_urlsafe(32)
        # A new link replaces any unused one: only the latest email works.
        for old in session.scalars(select(Link).where(Link.email == email, Link.company_id == company_id,
                                                      Link.used_at.is_(None), Link.superseded.is_(False))):
            old.superseded = True
        link = Link(company_id=company_id, email=email, token_hash=_hash(raw), purpose=purpose, ip=ip,
                    created_at=now, expires_at=now + LINK_TTL)
        session.add(link)
        session.flush()
        base = (get_setting(session, company_id, "portal_base_url", None) or
                os.environ.get("TMAP_PUBLIC_URL", "http://localhost:8000")).rstrip("/")
        company = get_setting(session, company_id, "company_name", None) or "Your loan team"
        subject = "Your sign-in link" if purpose != "invite" else "Your loan portal is ready"
        body = (f"{'Your loan portal is ready. ' if purpose == 'invite' else ''}"
                f"Use this link to sign in. It works once and expires in {int(LINK_TTL.total_seconds() // 60)} minutes:\n\n"
                f"{base}/portal/link/{raw}\n\n"
                "If you did not ask for this, ignore this email.\n\n"
                f"{company}")
        self._outbox.append((link.id, email, subject, body))
        return link

    def tick(self, session: Session, now: datetime) -> dict:
        return {"mail_sent": self.deliver(session)}

    def deliver(self, session: Session) -> int:
        """Send queued mail. Links that were replaced or used meanwhile are not sent."""
        queue, self._outbox, sent = self._outbox, [], 0
        for link_id, to, subject, body in queue:
            link = session.get(Link, link_id) if link_id else None
            if link is not None and (link.superseded or link.used_at is not None):
                continue
            try:
                self.mailer.send(to, subject, body)
                sent += 1
                if link is not None:
                    link.delivery = "sent"
            except Exception as exc:  # noqa: BLE001 - the self-check re-sends once
                if link is not None:
                    link.delivery, link.delivery_error = "failed", type(exc).__name__[:200]
        return sent

    def redeem(self, session: Session, company_id: int, raw: str, *, now: datetime | None = None
               ) -> tuple[PortalSession, str] | None:
        """Exchange a link for a session. Returns (session row, raw session token) or None."""
        now = now or utcnow()
        link = session.scalar(select(Link).where(Link.token_hash == _hash(raw or ""), Link.company_id == company_id))
        if link is None or link.used_at is not None or link.superseded or link.expires_at <= now:
            return None
        link.used_at = now
        if not self.loan_ids_for_email(session, company_id, link.email):
            return None
        token = secrets.token_urlsafe(32)
        ps = PortalSession(company_id=company_id, email=link.email, token_hash=_hash(token),
                           csrf_token=secrets.token_urlsafe(24), created_at=now, last_seen_at=now)
        session.add(ps)
        session.flush()
        audit(session, company_id=company_id, actor=f"borrower:{link.email}", entity="portal", entity_id=ps.id,
              action="sign_in", after={})
        return ps, token

    def link_is_open(self, session: Session, company_id: int, raw: str, now: datetime | None = None) -> bool:
        """For the confirm page shown before redeeming: does not use the link up."""
        now = now or utcnow()
        link = session.scalar(select(Link).where(Link.token_hash == _hash(raw or ""), Link.company_id == company_id))
        return link is not None and link.used_at is None and not link.superseded and link.expires_at > now

    def authenticate(self, session: Session, company_id: int, raw: str | None,
                     now: datetime | None = None) -> PortalSession | None:
        if not raw:
            return None
        now = now or utcnow()
        ps = session.scalar(select(PortalSession).where(PortalSession.token_hash == _hash(raw),
                                                        PortalSession.company_id == company_id))
        if ps is None or ps.revoked_at is not None or ps.last_seen_at + IDLE <= now or ps.created_at + ABSOLUTE <= now:
            return None
        if not self.loan_ids_for(session, ps):
            return None
        ps.last_seen_at = now
        return ps

    def csrf_ok(self, ps: PortalSession, sent: str | None) -> bool:
        return hmac.compare_digest((sent or "").encode(), ps.csrf_token.encode())

    def sign_out(self, session: Session, ps: PortalSession, now: datetime | None = None) -> None:
        ps.revoked_at = now or utcnow()

    # -- business-purpose certification --------------------------------------------------------
    def _signer(self, session: Session, ps: PortalSession, loan):
        """The borrower, co-borrower or guarantor on this file whose email is the signed-in address."""
        return next((p for p in self.registry.get("intake").parties(session, loan)
                     if p.role in SIGNER_ROLES and norm_email(p.email or "") == ps.email), None)

    def certification(self, session: Session, ps: PortalSession, loan) -> dict | None:
        """What the borrower sees about the business-purpose certification; None when it does not apply
        (consumer files) or the signed-in person is not a signer."""
        if loan.section == "consumer" or self._signer(session, ps, loan) is None:
            return None
        if loan.bp_certified_by:
            return {"done": True, "on": loan.bp_signed_on}
        from tmap.pods.intake.pod import BP_DRAFT_WORDING
        wording = self.registry.get("compliance").wording(session, loan.company_id, "business_purpose_certification")
        return {"done": False, "wording": wording.text if wording else BP_DRAFT_WORDING}

    def certify(self, session: Session, ps: PortalSession, loan, *, agreed: bool, typed_name: str,
                now: datetime | None = None) -> None:
        """Record the certification from the portal. The typed name must be the signed-in signer's own name."""
        now = now or utcnow()
        signer = self._signer(session, ps, loan)
        if loan.section == "consumer" or signer is None:
            raise LookupError("not found")
        if loan.bp_certified_by:
            raise ValueError("This has already been certified.")
        if not agreed:
            raise ValueError("Tick the box to say you have read and agree.")
        if " ".join((typed_name or "").split()).lower() != " ".join(signer.full_name.split()).lower():
            raise ValueError("Type your full name exactly as it appears on your application.")
        self.registry.get("intake").certify_business_purpose(
            session, loan, certified_by=signer.full_name, method="portal", signed_on=now.date(),
            actor=f"borrower:{ps.email}", now=now)

    # -- what the borrower sees -------------------------------------------------------------------
    def status(self, session: Session, ps: PortalSession, loan) -> dict:
        """Only what a borrower should see: no internal findings, notes, pricing or other parties' IDs."""
        documents = self.registry.get("documents")
        from tmap.pods.documents.pod import Document
        reqs = documents.requirements(session, loan.id)
        docs = session.scalars(select(Document).where(Document.loan_file_id == loan.id)).all()
        by_req: dict[int, list] = {}
        for d in docs:
            by_req.setdefault(d.requirement_id, []).append(d)
        items = []
        from tmap.pods.documents.rules import staff_only
        for r in reqs:
            if r.status == "waived" or staff_only(r.code):
                continue
            uploads = [{"filename": d.filename, "status": _borrower_doc_status(d.status),
                        "note": d.review_note if d.status == "rejected" else None,
                        "uploaded_at": d.uploaded_at.isoformat()} for d in by_req.get(r.id, [])]
            items.append({"id": r.id, "label": r.label, "reason": r.reason, "required": r.required,
                          "status": {"needed": "Needed", "received": "Received, being reviewed",
                                     "accepted": "Accepted"}[r.status], "uploads": uploads})
        stage = "Application received" if loan.status == "completed" else "Application in progress"
        try:
            run = self.registry.get("underwriting_investor").current_run(session, loan.id)
        except KeyError:
            run = None
        if run is not None:
            stage = {"ready": "Ready for the lender", "conditions": "In review: a few items are needed",
                     "needs_info": "In review: a few items are needed",
                     "ineligible": "In review with your loan officer"}[run.decision]
        msgs = session.scalars(select(PortalMessage).where(PortalMessage.loan_file_id == loan.id)
                               .order_by(PortalMessage.id)).all()
        props = self.registry.get("intake").properties(session, loan)
        first = next((p.address for p in props if p.address), None)
        label = (first or "Your loan") + (f" and {len(props) - 1} more" if first and len(props) > 1 else "")
        return {"loan_id": loan.id, "label": label, "stage": stage, "items": items,
                "outstanding": sum(1 for i in items if i["required"] and i["status"] == "Needed"),
                "messages": [{"from": "you" if m.direction == "in" and m.author == f"borrower:{ps.email}"
                              else ("borrower" if m.direction == "in" else "your loan team"),
                              "body": m.body, "at": m.created_at.isoformat()} for m in msgs]}

    def upload(self, session: Session, ps: PortalSession, loan, requirement_id, data: bytes, filename: str,
               now: datetime | None = None):
        from tmap.pods.documents.pod import Requirement
        documents = self.registry.get("documents")
        try:
            req = session.get(Requirement, int(requirement_id))
        except (TypeError, ValueError):
            req = None
        from tmap.pods.documents.rules import staff_only
        if req is None or req.loan_file_id != loan.id or staff_only(req.code):
            raise LookupError("not found")
        if req.status in ("accepted", "waived"):
            raise ValueError("This item is already complete.")
        doc = documents.upload(session, loan, data, filename=filename, actor=f"borrower:{ps.email}",
                               requirement=req, now=now)
        self.emit(session, "borrower.document.uploaded",
                  {"loan_file_id": loan.id, "document_id": doc.id, "requirement_id": req.id}, loan.company_id)
        return doc

    def send_message(self, session: Session, ps: PortalSession, loan, body: str,
                     now: datetime | None = None) -> PortalMessage:
        body = (body or "").strip()
        if not body:
            raise ValueError("Write a message first.")
        if len(body) > MAX_MESSAGE:
            raise ValueError(f"Messages can be up to {MAX_MESSAGE} characters.")
        now = now or utcnow()
        m = PortalMessage(company_id=loan.company_id, loan_file_id=loan.id, direction="in",
                          author=f"borrower:{ps.email}", body=body, created_at=now)
        session.add(m)
        session.flush()
        session.add(Task(company_id=loan.company_id, pod=self.name, kind="reply_to_borrower",
                         title=f"Reply to the borrower's message on loan file {loan.id}", entity="loan_file",
                         entity_id=str(loan.id), due_at=now + timedelta(hours=4)))
        self.emit(session, "borrower.message.sent", {"loan_file_id": loan.id, "message_id": m.id},
                  loan.company_id)
        return m

    def staff_reply(self, session: Session, loan, body: str, *, actor: str, now: datetime | None = None,
                    notify: bool = True) -> PortalMessage:
        body = (body or "").strip()
        if not body or len(body) > MAX_MESSAGE:
            raise ValueError(f"A reply must be 1 to {MAX_MESSAGE} characters.")
        now = now or utcnow()
        m = PortalMessage(company_id=loan.company_id, loan_file_id=loan.id, direction="out", author=actor[:320],
                          body=body, created_at=now)
        session.add(m)
        for t in session.scalars(select(Task).where(Task.kind == "reply_to_borrower", Task.entity_id == str(loan.id),
                                                    Task.done_at.is_(None))):
            t.done_at = now
        if notify:
            self._notify(session, loan, now)
        return m

    def _notify(self, session: Session, loan, now: datetime) -> None:
        """Tell each borrower there is something new, without saying what (email is not private)."""
        base = (get_setting(session, loan.company_id, "portal_base_url", None) or
                os.environ.get("TMAP_PUBLIC_URL", "http://localhost:8000")).rstrip("/")
        for g in session.scalars(select(Grant).where(Grant.loan_file_id == loan.id, Grant.revoked_at.is_(None))):
            self._outbox.append((None, g.email, "There is an update in your loan portal",
                                 f"Sign in to see it: {base}/portal\n"))

    def on_condition_opened(self, session: Session, event) -> None:
        """A predicted condition the borrower can answer, and that the checklist does not already ask
        for, is added to the checklist and explained in a portal message."""
        from tmap.pods.intake.pod import LoanFile
        from tmap.pods.documents.rules import staff_only
        from tmap.pods.underwriting.consumer_playbooks import playbook_for, text_for
        p = event.payload
        pb = playbook_for(p.get("code"))
        if pb is None or pb.third_party or not pb.satisfied_by or p.get("origin") != "predicted" \
                or staff_only(pb.satisfied_by[0]):
            return
        loan = session.get(LoanFile, p["loan_file_id"])
        if loan is None:
            return
        documents = self.registry.get("documents")
        if any(r.code in pb.satisfied_by for r in documents.requirements(session, loan.id)):
            return  # already on the checklist: nothing new to tell the borrower
        documents.add_requirement(session, loan, code=pb.satisfied_by[0], actor="underwriting",
                                  source="underwriting", note=f"expected by the lender: {text_for(pb.code)['title']}")
        self.staff_reply(session, loan, f"We will also need: {text_for(pb.code)['title']}. {text_for(pb.code)['what_they_want']} "
                         "It is now on your checklist.", actor="system")

    # -- self-checks --------------------------------------------------------------------------------
    def _undelivered(self, session: Session, now: datetime) -> list[Link]:
        return session.scalars(select(Link).where(
            Link.used_at.is_(None), Link.superseded.is_(False), Link.resent.is_(False),
            (Link.delivery == "failed") | ((Link.delivery == "queued") & (Link.created_at <= now - UNDELIVERED_AFTER))
        )).all()

    def checks(self) -> list[Check]:
        def undelivered(session, now):
            n = len(self._undelivered(session, now))
            return CheckResult(n == 0, f"{n} sign-in link(s) never delivered")

        def resend(session, now):
            for link in self._undelivered(session, now):
                link.resent = True
                new = self._issue(session, link.company_id, link.email, purpose="resend", ip=None, now=now)
                new.resent = True  # re-sent once only; a second failure is left to a person

        def stale_sessions(session, now):
            n = session.scalar(select(func.count()).select_from(PortalSession).where(
                PortalSession.revoked_at.is_(None), PortalSession.created_at <= now - ABSOLUTE)) or 0
            return CheckResult(n == 0, f"{n} portal session(s) past their limit not yet closed")

        def close_sessions(session, now):
            for ps in session.scalars(select(PortalSession).where(PortalSession.revoked_at.is_(None),
                                                                  PortalSession.created_at <= now - ABSOLUTE)):
                ps.revoked_at = now

        return [Check("links_delivered", undelivered, remedy=resend,
                      description="Every sign-in link is delivered; an undelivered one is re-sent once"),
                Check("sessions_closed", stale_sessions, remedy=close_sessions,
                      description="Portal sessions past eight hours are closed")]

    def optimize(self, session: Session, now: datetime) -> list[dict]:
        """Hours from a checklist item being created to the borrower's first upload for it."""
        from tmap.pods.documents.pod import Document, Requirement
        since = now - timedelta(days=28)
        rows = session.execute(select(Requirement.created_at, func.min(Document.uploaded_at))
                               .join(Document, Document.requirement_id == Requirement.id)
                               .where(Document.uploaded_by.like("borrower:%"), Document.uploaded_at >= since)
                               .group_by(Requirement.id)).all()
        hours = [(up - made).total_seconds() / 3600 for made, up in rows if made and up]
        return [{"kind": "request_to_upload", "window_days": 28, "uploads": len(hours),
                 "median_hours": round(median(hours), 1) if hours else None}]


def _borrower_doc_status(s: str) -> str:
    return {"received": "Received", "reading": "Received", "read": "Being reviewed",
            "needs_review": "Being reviewed", "accepted": "Accepted",
            "rejected": "Not accepted"}[s]
