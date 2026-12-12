"""Agents and partners: accounts, referrals, the status of referred loans, listings and the MLS switch.

Security and privacy
- A partner signs in by emailed link, with the same rules as the borrower portal: single-use, 15 minutes, stored
  only as a hash, redeemed by a POST, rate limited, and the same answer whether or not the address is a partner.
  Partner sessions are their own: 30 minutes idle, 8 hours at most.
- A partner sees only referrals that are theirs (made by them, or leads that arrived with their code), and only
  the stage name. No amount, rate, credit or document is ever shown. Even the stage is shown only after the
  borrower has agreed to share it with the partner and a staff member has recorded that; until then the partner
  sees "Received".
- No referral fee is calculated or paid here. Paying a real estate agent for referring a mortgage is barred by
  RESPA section 8; the partner record has no field for one.

Referrals become leads through the CRM ("partner.referral.submitted"); a referral with no lead after ten minutes
is sent again.
"""
from __future__ import annotations

import hmac
import os
import secrets
from datetime import datetime, timedelta

from sqlalchemy import Boolean, ForeignKey, Integer, String, UniqueConstraint, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import audit, get_setting
from tmap.kernel.pod import Check, CheckResult, Pod
from tmap.pods.capture.pod import normalize_phone
from tmap.pods.portal.pod import EMAIL_RE, SandboxMailer, _hash, norm_email

KINDS = ("agent", "investor", "wholesaler", "builder", "cpa", "attorney", "financial_advisor", "other")
LINK_TTL = timedelta(minutes=15)
IDLE = timedelta(minutes=30)
ABSOLUTE = timedelta(hours=8)
LINKS_PER_EMAIL = 3
LINKS_PER_IP = 10
ORPHAN_AFTER = timedelta(minutes=10)
MAX_LISTINGS = 50
SEGMENTS = ("investor", "commercial", "consumer")
# Loan events, in order, and the words a partner may see for each.
MILESTONES = {"lead": "Received", "loan.submitted": "Submitted to the lender",
              "loan.cleared_to_close": "Clear to close", "loan.closed": "Closed", "loan.funded": "Funded"}
ORDER = list(MILESTONES)
LISTING_TYPES = ("sfr", "2-4", "condo", "townhome", "5+", "mixed_use", "retail", "office", "industrial", "land")


class Partner(Base):
    __tablename__ = "partners_partners"
    __table_args__ = (UniqueConstraint("company_id", "email"), UniqueConstraint("company_id", "code"))
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    full_name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(320))
    phone: Mapped[str | None] = mapped_column(String(20))
    business: Mapped[str | None] = mapped_column(String(200))
    license_no: Mapped[str | None] = mapped_column(String(40))
    state: Mapped[str | None] = mapped_column(String(2))
    code: Mapped[str] = mapped_column(String(12))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Referral(Base):
    __tablename__ = "partners_referrals"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    partner_id: Mapped[int] = mapped_column(ForeignKey("partners_partners.id"), index=True)
    source: Mapped[str] = mapped_column(String(10))        # partner (entered by them) | code (web form with code)
    full_name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(320))
    phone: Mapped[str | None] = mapped_column(String(20))
    state: Mapped[str | None] = mapped_column(String(2))
    segment: Mapped[str] = mapped_column(String(12))
    purpose: Mapped[str | None] = mapped_column(String(14))
    note: Mapped[str | None] = mapped_column(String(1000))
    lead_id: Mapped[int | None] = mapped_column(Integer, index=True)
    loan_file_id: Mapped[int | None] = mapped_column(Integer, index=True)
    milestone: Mapped[str] = mapped_column(String(24), default="lead")
    milestone_at: Mapped[datetime] = mapped_column(UTCDateTime)
    share_status: Mapped[bool] = mapped_column(Boolean, default=False)   # borrower agreed; recorded by staff
    share_recorded_by: Mapped[str | None] = mapped_column(String(320))
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime)
    send_count: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Listing(Base):
    __tablename__ = "partners_listings"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    partner_id: Mapped[int] = mapped_column(ForeignKey("partners_partners.id"), index=True)
    address: Mapped[str] = mapped_column(String(200))
    city: Mapped[str] = mapped_column(String(80))
    state: Mapped[str] = mapped_column(String(2))
    zip: Mapped[str] = mapped_column(String(10))
    property_type: Mapped[str] = mapped_column(String(12))
    units: Mapped[int] = mapped_column(Integer, default=1)
    price_cents: Mapped[int] = mapped_column(Integer)
    rent_cents: Mapped[int | None] = mapped_column(Integer)   # monthly market rent, for the DSCR view
    status: Mapped[str] = mapped_column(String(10), default="active")   # active | pending | sold | withdrawn
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class PartnerLink(Base):
    __tablename__ = "partners_links"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    partner_id: Mapped[int] = mapped_column(ForeignKey("partners_partners.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    ip: Mapped[str | None] = mapped_column(String(60), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    superseded: Mapped[bool] = mapped_column(Boolean, default=False)


class PartnerSession(Base):
    __tablename__ = "partners_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    partner_id: Mapped[int] = mapped_column(ForeignKey("partners_partners.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


def new_code() -> str:
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O or 1/I/L to misread
    return "".join(secrets.choice(alphabet) for _ in range(8))


class PartnersPod(Pod):
    name = "partners"
    emits = frozenset({"partner.referral.submitted"})
    background_only = True    # sign-in mail goes out from the worker

    def __init__(self, mailer=None):
        super().__init__()
        self.mailer = mailer or SandboxMailer()
        self._outbox: list[tuple[int, str, str, str]] = []

    def consumes(self):
        return {"lead.created": self.on_lead_created, "loan.submitted": self.on_loan_event,
                "loan.cleared_to_close": self.on_loan_event, "loan.closed": self.on_loan_event,
                "loan.funded": self.on_loan_event, "loan.application.started": self.on_application}

    # -- accounts (staff) ---------------------------------------------------------------------
    def add_partner(self, session: Session, company_id: int, *, kind: str, full_name: str, email: str, actor: str,
                    phone: str | None = None, business: str | None = None, license_no: str | None = None,
                    state: str | None = None, now: datetime | None = None) -> Partner:
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        email = norm_email(email)
        if not EMAIL_RE.match(email):
            raise ValueError("enter a valid email address")
        if not full_name.strip():
            raise ValueError("enter the partner's name")
        if session.scalar(select(Partner).where(Partner.company_id == company_id, Partner.email == email)):
            raise ValueError("a partner with that email already exists")
        code = new_code()
        while session.scalar(select(Partner).where(Partner.company_id == company_id, Partner.code == code)):
            code = new_code()
        p = Partner(company_id=company_id, kind=kind, full_name=full_name.strip()[:200], email=email,
                    phone=normalize_phone(phone) if phone else None, business=(business or "").strip()[:200] or None,
                    license_no=(license_no or "").strip()[:40] or None, state=(state or "").upper()[:2] or None,
                    code=code, created_by=actor[:320], created_at=now or utcnow())
        session.add(p)
        session.flush()
        audit(session, company_id=company_id, actor=actor, entity="partner", entity_id=p.id, action="partner_added",
              after={"kind": kind, "code": code})
        return p

    def set_active(self, session: Session, partner: Partner, *, active: bool, actor: str) -> Partner:
        partner.active = active
        if not active:   # suspended partners are signed out at once
            for s in session.scalars(select(PartnerSession).where(PartnerSession.partner_id == partner.id,
                                                                  PartnerSession.revoked_at.is_(None))):
                s.revoked_at = utcnow()
        audit(session, company_id=partner.company_id, actor=actor, entity="partner", entity_id=partner.id,
              action="partner_active" if active else "partner_suspended", after={})
        return partner

    def by_code(self, session: Session, company_id: int, code: str | None) -> Partner | None:
        if not code:
            return None
        return session.scalar(select(Partner).where(Partner.company_id == company_id,
                                                    Partner.code == code.strip().upper(), Partner.active.is_(True)))

    def referral_link(self, session: Session, partner: Partner) -> str:
        base = (get_setting(session, partner.company_id, "portal_base_url", None) or
                os.environ.get("TMAP_PUBLIC_URL", "http://localhost:8000")).rstrip("/")
        return f"{base}/?ref={partner.code}"

    # -- sign-in ------------------------------------------------------------------------------
    def request_link(self, session: Session, company_id: int, email: str, *, ip: str | None,
                     now: datetime | None = None) -> None:
        """Returns nothing whatever happens, so the page cannot tell who is a partner."""
        now = now or utcnow()
        email = norm_email(email)
        partner = session.scalar(select(Partner).where(Partner.company_id == company_id, Partner.email == email,
                                                       Partner.active.is_(True))) if EMAIL_RE.match(email) else None
        if partner is None:
            return
        window = now - timedelta(minutes=15)
        by_partner = session.scalar(select(func.count()).select_from(PartnerLink).where(
            PartnerLink.partner_id == partner.id, PartnerLink.created_at >= window)) or 0
        by_ip = (session.scalar(select(func.count()).select_from(PartnerLink).where(
            PartnerLink.ip == ip, PartnerLink.created_at >= window)) or 0) if ip else 0
        if by_partner >= LINKS_PER_EMAIL or by_ip >= LINKS_PER_IP:
            return
        raw = secrets.token_urlsafe(32)
        for old in session.scalars(select(PartnerLink).where(PartnerLink.partner_id == partner.id,
                                                             PartnerLink.used_at.is_(None),
                                                             PartnerLink.superseded.is_(False))):
            old.superseded = True
        link = PartnerLink(company_id=company_id, partner_id=partner.id, token_hash=_hash(raw), ip=ip,
                           created_at=now, expires_at=now + LINK_TTL)
        session.add(link)
        session.flush()
        base = (get_setting(session, company_id, "portal_base_url", None) or
                os.environ.get("TMAP_PUBLIC_URL", "http://localhost:8000")).rstrip("/")
        company = get_setting(session, company_id, "company_name", None) or "Your loan team"
        self._outbox.append((link.id, email, "Your partner sign-in link",
                             f"Use this link to sign in. It works once and expires in 15 minutes:\n\n"
                             f"{base}/partners/link/{raw}\n\nIf you did not ask for this, ignore this email.\n\n"
                             f"{company}"))

    def deliver(self, session: Session) -> int:
        queue, self._outbox, sent = self._outbox, [], 0
        for link_id, to, subject, body in queue:
            link = session.get(PartnerLink, link_id)
            if link is None or link.superseded or link.used_at is not None:
                continue
            try:
                self.mailer.send(to, subject, body)
                sent += 1
            except Exception:  # noqa: BLE001 - the partner can ask again
                pass
        return sent

    def tick(self, session: Session, now: datetime) -> dict:
        return {"mail_sent": self.deliver(session)}

    def redeem(self, session: Session, company_id: int, raw: str, *, now: datetime | None = None
               ) -> tuple[PartnerSession, str] | None:
        now = now or utcnow()
        link = session.scalar(select(PartnerLink).where(PartnerLink.token_hash == _hash(raw or ""),
                                                        PartnerLink.company_id == company_id))
        if link is None or link.used_at is not None or link.superseded or link.expires_at <= now:
            return None
        link.used_at = now
        partner = session.get(Partner, link.partner_id)
        if partner is None or not partner.active:
            return None
        token = secrets.token_urlsafe(32)
        ps = PartnerSession(company_id=company_id, partner_id=partner.id, token_hash=_hash(token),
                            csrf_token=secrets.token_urlsafe(24), created_at=now, last_seen_at=now)
        session.add(ps)
        session.flush()
        audit(session, company_id=company_id, actor=f"partner:{partner.email}", entity="partner",
              entity_id=partner.id, action="sign_in", after={})
        return ps, token

    def link_is_open(self, session: Session, company_id: int, raw: str, now: datetime | None = None) -> bool:
        now = now or utcnow()
        link = session.scalar(select(PartnerLink).where(PartnerLink.token_hash == _hash(raw or ""),
                                                        PartnerLink.company_id == company_id))
        return link is not None and link.used_at is None and not link.superseded and link.expires_at > now

    def authenticate(self, session: Session, company_id: int, raw: str | None,
                     now: datetime | None = None) -> PartnerSession | None:
        if not raw:
            return None
        now = now or utcnow()
        ps = session.scalar(select(PartnerSession).where(PartnerSession.token_hash == _hash(raw),
                                                         PartnerSession.company_id == company_id))
        if ps is None or ps.revoked_at is not None or ps.last_seen_at + IDLE <= now or ps.created_at + ABSOLUTE <= now:
            return None
        partner = session.get(Partner, ps.partner_id)
        if partner is None or not partner.active:
            return None
        ps.last_seen_at = now
        return ps

    def csrf_ok(self, ps: PartnerSession, sent: str | None) -> bool:
        return hmac.compare_digest((sent or "").encode(), ps.csrf_token.encode())

    def sign_out(self, session: Session, ps: PartnerSession, now: datetime | None = None) -> None:
        ps.revoked_at = now or utcnow()

    # -- referrals ----------------------------------------------------------------------------
    def submit_referral(self, session: Session, ps: PartnerSession, *, full_name: str, email: str | None,
                        phone: str | None, state: str | None, segment: str, purpose: str | None = None,
                        note: str | None = None, borrower_asked: bool, now: datetime | None = None) -> Referral:
        """The partner sends us someone who asked to be contacted. They must say the person asked."""
        partner = session.get(Partner, ps.partner_id)
        if not borrower_asked:
            raise ValueError("Only refer someone who has asked to hear from us")
        if segment not in SEGMENTS:
            raise ValueError(f"segment must be one of {', '.join(SEGMENTS)}")
        email = norm_email(email or "")
        if not EMAIL_RE.match(email):
            raise ValueError("enter the person's email address")
        if phone and normalize_phone(phone) is None:
            raise ValueError("the phone number is not valid; leave it empty or enter 10 digits")
        phone = normalize_phone(phone) if phone else None
        if purpose not in (None, "", "purchase", "refinance", "cash_out"):
            raise ValueError("purpose must be purchase, refinance or cash_out")
        purpose = purpose or None
        if not full_name.strip():
            raise ValueError("enter the person's name")
        now = now or utcnow()
        recent = session.scalar(select(Referral).where(
            Referral.partner_id == partner.id, Referral.created_at >= now - timedelta(days=30),
            Referral.email == email))
        if recent is not None:
            raise ValueError("you referred this person in the last 30 days; we are already in touch")
        r = Referral(company_id=partner.company_id, partner_id=partner.id, source="partner",
                     full_name=full_name.strip()[:200], email=email, phone=phone, state=(state or "").upper()[:2] or None,
                     segment=segment, purpose=(purpose or None), note=(note or "").strip()[:1000] or None,
                     milestone_at=now, sent_at=now, created_at=now)
        session.add(r)
        session.flush()
        audit(session, company_id=partner.company_id, actor=f"partner:{partner.email}", entity="referral",
              entity_id=r.id, action="referral_submitted", after={"segment": segment})
        self._send(session, r, partner)
        return r

    def _send(self, session: Session, r: Referral, partner: Partner) -> None:
        self.emit(session, "partner.referral.submitted", {
            "referral_id": r.id, "partner_code": partner.code, "partner_kind": partner.kind,
            "full_name": r.full_name, "email": r.email, "phone": r.phone, "state": r.state, "segment": r.segment,
            "purpose": r.purpose}, r.company_id)

    def on_lead_created(self, session: Session, event) -> None:
        """Links a lead to its referral: one we sent, or one that arrived from the web with a partner's code."""
        p = event.payload
        if p.get("referral_id"):
            r = session.get(Referral, p["referral_id"])
            if r is not None and r.lead_id is None:
                r.lead_id = p["lead_id"]
            return
        partner = self.by_code(session, event.company_id, p.get("referral_code"))
        if partner is None or session.scalar(select(Referral).where(Referral.lead_id == p["lead_id"])):
            return
        card = self.registry.get("crm").contact_card(session, p["contact_id"]) or {}
        now = event.created_at
        session.add(Referral(company_id=event.company_id, partner_id=partner.id, source="code",
                             full_name=card.get("full_name") or "", email=card.get("email"), phone=card.get("phone"),
                             state=p.get("state"), segment=p["segment"], lead_id=p["lead_id"], milestone_at=now,
                             sent_at=now, created_at=now))

    def on_application(self, session: Session, event) -> None:
        """A loan file opened from a referred lead: later loan events find the referral by the file."""
        from tmap.pods.intake.pod import LoanFile
        loan = session.get(LoanFile, event.payload.get("loan_file_id"))
        if loan is None or loan.lead_id is None:
            return
        for r in session.scalars(select(Referral).where(Referral.lead_id == loan.lead_id)):
            r.loan_file_id = loan.id

    def on_loan_event(self, session: Session, event) -> None:
        from tmap.pods.intake.pod import LoanFile
        loan_id = event.payload.get("loan_file_id")
        rows = session.scalars(select(Referral).where(Referral.loan_file_id == loan_id)).all()
        if not rows:
            loan = session.get(LoanFile, loan_id)
            if loan is None or loan.lead_id is None:
                return
            rows = session.scalars(select(Referral).where(Referral.lead_id == loan.lead_id)).all()
            for r in rows:
                r.loan_file_id = loan.id
        for r in rows:
            if ORDER.index(event.type) > ORDER.index(r.milestone):   # never moves backwards
                r.milestone, r.milestone_at = event.type, event.created_at

    def record_sharing(self, session: Session, r: Referral, *, allowed: bool, actor: str, note: str) -> Referral:
        """Staff record that the borrower agreed (or no longer agrees) to the partner seeing the loan's stage."""
        if allowed and len(note.strip()) < 10:
            raise ValueError("say how the borrower agreed (signed authorization, recorded call, ...)")
        r.share_status, r.share_recorded_by = allowed, actor[:320]
        audit(session, company_id=r.company_id, actor=actor, entity="referral", entity_id=r.id,
              action="share_allowed" if allowed else "share_withdrawn", after={"note": note.strip()[:200]})
        return r

    def my_referrals(self, session: Session, ps: PartnerSession) -> list[dict]:
        """Everything a partner may see. Nothing else about the loan leaves this function."""
        rows = session.scalars(select(Referral).where(Referral.partner_id == ps.partner_id)
                               .order_by(Referral.created_at.desc())).all()
        out = []
        for r in rows:
            shown = r.milestone if r.share_status else "lead"
            out.append({"id": r.id, "name": r.full_name, "referred_on": r.created_at.date().isoformat(),
                        "status": MILESTONES[shown],
                        "updated_on": (r.milestone_at if r.share_status else r.created_at).date().isoformat(),
                        "shared": r.share_status})
        return out

    # -- listings -----------------------------------------------------------------------------
    def add_listing(self, session: Session, ps: PartnerSession, *, address: str, city: str, state: str, zip: str,
                    property_type: str, price, units: int = 1, rent=None, now: datetime | None = None) -> Listing:
        from tmap.pods.intake.pod import cents
        partner = session.get(Partner, ps.partner_id)
        if property_type not in LISTING_TYPES:
            raise ValueError(f"property type must be one of {', '.join(LISTING_TYPES)}")
        if not (address.strip() and city.strip() and len(state.strip()) == 2 and zip.strip()[:5].isdigit()):
            raise ValueError("enter the full address, a two-letter state and a ZIP code")
        open_count = session.scalar(select(func.count()).select_from(Listing).where(
            Listing.partner_id == partner.id, Listing.status.in_(("active", "pending")))) or 0
        if open_count >= MAX_LISTINGS:
            raise ValueError(f"at most {MAX_LISTINGS} open listings per partner")
        price_c = cents(price)
        if not price_c or price_c <= 0:
            raise ValueError("enter the list price")
        if not 1 <= int(units) <= 1000:
            raise ValueError("units is between 1 and 1000")
        now = now or utcnow()
        listing = Listing(company_id=partner.company_id, partner_id=partner.id, address=address.strip()[:200],
                          city=city.strip()[:80], state=state.strip().upper(), zip=zip.strip()[:10],
                          property_type=property_type, units=int(units), price_cents=price_c,
                          rent_cents=cents(rent) if rent not in (None, "") else None, created_at=now, updated_at=now)
        session.add(listing)
        session.flush()
        return listing

    def my_listings(self, session: Session, ps: PartnerSession) -> list[Listing]:
        return session.scalars(select(Listing).where(Listing.partner_id == ps.partner_id)
                               .order_by(Listing.created_at.desc())).all()

    def set_listing_status(self, session: Session, ps: PartnerSession, listing_id, status: str) -> Listing:
        listing = session.get(Listing, int(listing_id)) if str(listing_id).isdigit() else None
        if listing is None or listing.partner_id != ps.partner_id:
            raise ValueError("no such listing")
        if status not in ("active", "pending", "sold", "withdrawn"):
            raise ValueError("unknown status")
        listing.status, listing.updated_at = status, utcnow()
        return listing

    def mls_enabled(self, session: Session, company_id: int) -> bool:
        """The MLS connector stays off until the company holds an MLS membership and data licence."""
        return bool(get_setting(session, company_id, "mls_connector_enabled", False))

    # -- self-checks --------------------------------------------------------------------------
    def _orphans(self, session: Session, now: datetime) -> list[Referral]:
        return session.scalars(select(Referral).where(Referral.lead_id.is_(None), Referral.source == "partner",
                                                      Referral.sent_at <= now - ORPHAN_AFTER)).all()

    def checks(self) -> list[Check]:
        def orphans(session, now):
            n = len(self._orphans(session, now))
            return CheckResult(n == 0, f"{n} referral(s) with no matching lead")

        def resend(session, now):
            for r in self._orphans(session, now):
                if r.send_count >= 3:
                    continue   # three tries; the weekly report shows it
                r.sent_at, r.send_count = now, r.send_count + 1
                self._send(session, r, session.get(Partner, r.partner_id))

        return [Check("referrals_reach_the_crm", orphans, remedy=resend,
                      description="Every referral a partner sends becomes a lead")]

    def optimize(self, session: Session, now: datetime) -> list[dict]:
        since = now - timedelta(days=28)
        out = []
        for partner in session.scalars(select(Partner).where(Partner.active.is_(True))):
            rows = session.scalars(select(Referral).where(Referral.partner_id == partner.id,
                                                          Referral.created_at >= since)).all()
            funded = session.scalar(select(func.count()).select_from(Referral).where(
                Referral.partner_id == partner.id, Referral.milestone == "loan.funded",
                Referral.milestone_at >= since)) or 0
            if rows or funded:
                out.append({"partner": partner.full_name, "kind": partner.kind, "referrals": len(rows),
                            "funded": funded})
        stuck = [r.id for r in session.scalars(select(Referral).where(Referral.lead_id.is_(None),
                                                                      Referral.source == "partner",
                                                                      Referral.send_count >= 3))]
        return [{"kind": "referrals_by_partner", "window_days": 28,
                 "partners": sorted(out, key=lambda x: (-x["funded"], -x["referrals"])),
                 "never_reached_crm": stuck}]
