"""CRM pod: contacts, leads, scoring, routing and the first-contact task."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String, UniqueConstraint, case, cast, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import audit, DEFAULT_MARKETS, get_setting, Task
from tmap.kernel.pod import Check, CheckResult, Pod

FIRST_CONTACT_WITHIN = timedelta(minutes=15)

# Starting weights carried over from the old lead-scoring bot. Unverified: the
# weekly review reports conversion by score band so they can be re-fitted.
SCORE_WEIGHTS = {
    "credit": {"740+": 25, "700-739": 20, "660-699": 15, "620-659": 10},
    "investor_or_commercial": 25,
    "detailed_message": 10,  # 50 characters or more
}

STAGES = {
    "new": {"contacted", "lost", "referred"},
    "contacted": {"qualified", "lost", "referred"},
    "qualified": {"application", "lost"},
    "application": {"lost", "funded"},
    "funded": set(),
    "referred": set(),
    "lost": {"new"},
}


class Contact(Base):
    __tablename__ = "crm_contacts"
    __table_args__ = (UniqueConstraint("company_id", "email"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    email: Mapped[str] = mapped_column(String(320))
    phone: Mapped[str | None] = mapped_column(String(20))
    full_name: Mapped[str] = mapped_column(String(200))
    state: Mapped[str | None] = mapped_column(String(2))
    consent_email: Mapped[bool] = mapped_column(Boolean, default=False)
    consent_sms: Mapped[bool] = mapped_column(Boolean, default=False)
    consent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Lead(Base):
    __tablename__ = "crm_leads"
    __table_args__ = (UniqueConstraint("company_id", "submission_id"), UniqueConstraint("company_id", "origin_key"))
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    contact_id: Mapped[int] = mapped_column(ForeignKey("crm_contacts.id"))
    submission_id: Mapped[int | None] = mapped_column(Integer)
    origin_key: Mapped[str | None] = mapped_column(String(80))   # e.g. "postclose:17", so a repeat makes nothing new
    segment: Mapped[str] = mapped_column(String(20))
    purpose: Mapped[str | None] = mapped_column(String(60))
    state: Mapped[str | None] = mapped_column(String(2))
    source: Mapped[str] = mapped_column(String(60))
    referral_code: Mapped[str | None] = mapped_column(String(60))
    score: Mapped[int] = mapped_column(Integer)
    score_detail: Mapped[Any] = mapped_column(JSON)
    route: Mapped[str] = mapped_column(String(12))  # pipeline | refer_out | hold
    route_reason: Mapped[str] = mapped_column(String(200))
    stage: Mapped[str] = mapped_column(String(20), default="new")
    outcome: Mapped[str | None] = mapped_column(String(20))       # funded | withdrawn | denied | incomplete
    outcome_reason: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    stage_changed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


def score_lead(p: dict) -> tuple[int, dict]:
    detail = {}
    credit = SCORE_WEIGHTS["credit"].get(p.get("credit_range") or "", 0)
    if credit:
        detail["credit"] = credit
    if p.get("segment") in ("investor", "commercial"):
        detail["investor_or_commercial"] = SCORE_WEIGHTS["investor_or_commercial"]
    if len((p.get("message") or "").strip()) >= 50:
        detail["detailed_message"] = SCORE_WEIGHTS["detailed_message"]
    return sum(detail.values()), detail


def route_lead(markets: list[dict], state: str | None, segment: str) -> tuple[str, str]:
    if {"state": state, "segment": segment} in markets:
        return "pipeline", "market is switched on"
    if segment == "consumer":
        return "refer_out", "consumer lending is not switched on for this state"
    if state is None:
        return "hold", "property state not given"
    return "hold", f"{state} is not switched on for {segment} loans"


class CrmPod(Pod):
    name = "crm"
    emits = frozenset({"lead.created", "lead.stage.changed"})

    def consumes(self):
        return {"lead.captured": self.on_lead_captured, "client.opportunity": self.on_client_opportunity,
                "partner.referral.submitted": self.on_referral, "loan.funded": self.on_loan_funded,
                "loan.ended": self.on_loan_ended}

    def _lead_for_loan(self, session: Session, loan_file_id: int) -> "Lead | None":
        from tmap.pods.intake.pod import LoanFile
        loan = session.get(LoanFile, loan_file_id)
        return session.get(Lead, loan.lead_id) if loan is not None and loan.lead_id else None

    def on_loan_funded(self, session: Session, event) -> None:
        lead = self._lead_for_loan(session, event.payload["loan_file_id"])
        if lead is None or lead.outcome == "funded":
            return
        lead.outcome, lead.outcome_reason = "funded", None
        if "funded" in STAGES.get(lead.stage, set()):
            self.set_stage(session, lead, "funded", actor="crm", now=event.created_at)

    def on_loan_ended(self, session: Session, event) -> None:
        p = event.payload
        lead = session.get(Lead, p["lead_id"]) if p.get("lead_id") else None
        if lead is None or lead.outcome:
            return
        lead.outcome, lead.outcome_reason = p["outcome"], (p.get("reason") or "")[:500]
        if "lost" in STAGES.get(lead.stage, set()):
            self.set_stage(session, lead, "lost", actor="crm", now=event.created_at)

    def on_lead_captured(self, session: Session, event) -> None:
        p, company_id = event.payload, event.company_id
        if session.scalar(select(Lead.id).where(Lead.company_id == company_id,
                                                Lead.submission_id == p["submission_id"])):
            return  # already handled; delivery was repeated
        contact = self._upsert_contact(session, company_id, p, event.created_at)
        markets = get_setting(session, company_id, "enabled_markets", DEFAULT_MARKETS)
        route, reason = route_lead(markets, p.get("state"), p["segment"])
        score, detail = score_lead(p)
        lead = Lead(company_id=company_id, contact_id=contact.id, submission_id=p["submission_id"],
                    segment=p["segment"], purpose=p.get("purpose"), state=p.get("state"),
                    source=p.get("source") or "web", referral_code=p.get("referral_code"),
                    score=score, score_detail=detail, route=route, route_reason=reason,
                    created_at=event.created_at, stage_changed_at=event.created_at)
        session.add(lead)
        session.flush()
        self._ensure_task(session, lead, event.created_at)
        self.emit(session, "lead.created",
                  {"lead_id": lead.id, "contact_id": contact.id, "segment": lead.segment,
                   "state": lead.state, "route": route, "score": score, "source": lead.source,
                   "referral_code": lead.referral_code}, company_id)

    def on_referral(self, session: Session, event) -> None:
        """A partner sent us someone who asked to be contacted. The partner cannot give marketing consent for
        them, so the contact gets none: a person calls, and the new-lead sequence is not started."""
        p, company_id = event.payload, event.company_id
        key = f"referral:{p['referral_id']}"
        if session.scalar(select(Lead.id).where(Lead.company_id == company_id, Lead.origin_key == key)):
            return
        contact = self._upsert_contact(session, company_id, {"email": p["email"], "phone": p.get("phone"),
                                                             "full_name": p["full_name"], "state": p.get("state")},
                                       event.created_at)
        markets = get_setting(session, company_id, "enabled_markets", DEFAULT_MARKETS)
        route, reason = route_lead(markets, p.get("state"), p["segment"])
        score, detail = score_lead({"segment": p["segment"], "purpose": p.get("purpose"), "phone": p.get("phone"),
                                    "state": p.get("state")})
        score, detail = min(100, score + 15), {**detail, "partner_referral": 15}
        lead = Lead(company_id=company_id, contact_id=contact.id, origin_key=key, segment=p["segment"],
                    purpose=p.get("purpose"), state=p.get("state"), source="partner",
                    referral_code=p.get("partner_code"), score=score, score_detail=detail, route=route,
                    route_reason=reason, created_at=event.created_at, stage_changed_at=event.created_at)
        session.add(lead)
        session.flush()
        self._ensure_task(session, lead, event.created_at)
        self.emit(session, "lead.created",
                  {"lead_id": lead.id, "contact_id": contact.id, "segment": lead.segment, "state": lead.state,
                   "route": route, "score": score, "source": lead.source, "referral_code": lead.referral_code,
                   "referral_id": p["referral_id"]}, company_id)

    def on_client_opportunity(self, session: Session, event) -> None:
        """A past client's loan reached a date that matters: a new lead for the same contact, with a call task.
        Outreach does not enrol past clients in the new-lead sequence; a person calls."""
        p, company_id = event.payload, event.company_id
        key = f"postclose:{p['trigger_id']}"
        if session.scalar(select(Lead.id).where(Lead.company_id == company_id, Lead.origin_key == key)):
            return
        contact = session.get(Contact, p["contact_id"]) if p.get("contact_id") else None
        if contact is None:
            if not p.get("email"):
                found = self.find_contact(session, company_id, p["phone"]) if p.get("phone") else None
                contact = session.get(Contact, found["id"]) if found else None
                if contact is None:
                    return
            else:   # the borrower of a file opened by staff: becomes a contact, with no marketing consent
                contact = self._upsert_contact(session, company_id, {"email": p["email"], "phone": p.get("phone"),
                                                                     "full_name": p["full_name"],
                                                                     "state": p.get("state")}, event.created_at)
        markets = get_setting(session, company_id, "enabled_markets", DEFAULT_MARKETS)
        state = p.get("state") or contact.state
        route, reason = route_lead(markets, state, p["segment"])
        lead = Lead(company_id=company_id, contact_id=contact.id, origin_key=key, segment=p["segment"],
                    purpose="refinance", state=state, source="past_client", score=80,
                    score_detail={"past_client": 80, "trigger": p["kind"]}, route=route, route_reason=reason,
                    created_at=event.created_at, stage_changed_at=event.created_at)
        session.add(lead)
        session.flush()
        session.add(Task(company_id=company_id, pod=self.name, kind="past_client",
                         title=f"Call past client {contact.full_name}: {p['reason']}"[:300], entity="lead",
                         entity_id=str(lead.id), due_at=event.created_at + timedelta(days=2)))
        self.emit(session, "lead.created",
                  {"lead_id": lead.id, "contact_id": contact.id, "segment": lead.segment, "state": lead.state,
                   "route": route, "score": lead.score, "source": lead.source}, company_id)

    def _upsert_contact(self, session, company_id, p, at) -> Contact:
        contact = session.scalars(select(Contact).where(
            Contact.company_id == company_id, Contact.email == p["email"])).one_or_none()
        if contact is None:
            contact = Contact(company_id=company_id, email=p["email"], phone=p.get("phone"),
                              full_name=p["full_name"], state=p.get("state"), created_at=at)
            session.add(contact)
        else:
            # A public form must never overwrite what we already hold. Fill blanks only.
            contact.phone = contact.phone or p.get("phone")
            contact.state = contact.state or p.get("state")
        if (p.get("consent_email") and not contact.consent_email) or (
                p.get("consent_sms") and not contact.consent_sms):
            contact.consent_email = contact.consent_email or bool(p.get("consent_email"))
            contact.consent_sms = contact.consent_sms or bool(p.get("consent_sms"))
            contact.consent_at = at
        session.flush()
        return contact

    def _ensure_task(self, session, lead: Lead, now) -> None:
        kinds = {"pipeline": ("first_contact", "Call new lead", FIRST_CONTACT_WITHIN),
                 "refer_out": ("refer_out", "Refer lead to a licensed originator", timedelta(days=1))}
        if lead.route not in kinds:
            return
        kind, title, within = kinds[lead.route]
        exists = session.scalar(select(Task.id).where(
            Task.entity == "lead", Task.entity_id == str(lead.id), Task.kind == kind))
        if not exists:
            session.add(Task(company_id=lead.company_id, pod=self.name, kind=kind,
                             title=f"{title} #{lead.id}", entity="lead", entity_id=str(lead.id),
                             due_at=now + within))

    def set_stage(self, session: Session, lead: Lead, stage: str, actor: str,
                  now: datetime | None = None) -> None:
        if stage not in STAGES.get(lead.stage, set()):
            raise ValueError(f"a lead cannot move from {lead.stage} to {stage}")
        now = now or utcnow()
        before = lead.stage
        lead.stage, lead.stage_changed_at = stage, now
        audit(session, company_id=lead.company_id, actor=actor, entity="lead", entity_id=lead.id,
              action="stage", before=before, after=stage)
        self.emit(session, "lead.stage.changed",
                  {"lead_id": lead.id, "from": before, "to": stage}, lead.company_id)

    # -- what other pods may ask ------------------------------------------
    def contact_card(self, session: Session, contact_id: int) -> dict | None:
        c = session.get(Contact, contact_id)
        if c is None:
            return None
        return {"id": c.id, "company_id": c.company_id, "full_name": c.full_name, "email": c.email,
                "phone": c.phone, "state": c.state, "consent_email": c.consent_email,
                "consent_sms": c.consent_sms}

    def find_contact(self, session: Session, company_id: int, address: str) -> dict | None:
        col = Contact.email if "@" in address else Contact.phone
        c = session.scalars(select(Contact).where(Contact.company_id == company_id, col == address)
                            .order_by(Contact.id)).first()
        return self.contact_card(session, c.id) if c else None

    def lead_summary(self, session: Session, lead_id: int) -> dict:
        lead = session.get(Lead, lead_id)
        c = session.get(Contact, lead.contact_id)
        return {"lead_id": lead.id, "segment": lead.segment, "state": lead.state, "contact_id": c.id,
                "full_name": c.full_name, "email": c.email, "phone": c.phone}

    def match_addresses(self, session: Session, company_id: int, emails: set[str],
                        phones: set[str]) -> dict[str, int]:
        """Bulk lookup: address -> contact id, for the addresses that belong to a contact."""
        out: dict[str, int] = {}
        if emails:
            for cid, email in session.execute(select(Contact.id, Contact.email).where(
                    Contact.company_id == company_id, Contact.email.in_(emails)).order_by(Contact.id.desc())):
                out[email] = cid
        if phones:
            for cid, phone in session.execute(select(Contact.id, Contact.phone).where(
                    Contact.company_id == company_id, Contact.phone.in_(phones)).order_by(Contact.id.desc())):
                out[phone] = cid
        return out

    def leads_outside_markets(self, session: Session, company_id: int, markets: list[dict],
                              early_only: bool) -> list[Lead]:
        """Pipeline leads whose state and section are not switched on."""
        open_ = {(m["state"], m["segment"]) for m in markets}
        q = select(Lead).where(Lead.company_id == company_id, Lead.route == "pipeline",
                               Lead.stage.not_in(("lost", "referred")))
        if early_only:
            q = q.where(Lead.stage.in_(("new", "contacted")))
        return [l for l in session.scalars(q) if (l.state, l.segment) not in open_]

    def hold(self, session: Session, lead: Lead, reason: str, actor: str) -> None:
        before = lead.route
        lead.route, lead.route_reason = "hold", reason[:200]
        audit(session, company_id=lead.company_id, actor=actor, entity="lead", entity_id=lead.id,
              action="route", before=before, after="hold")

    # -- self-checks -------------------------------------------------------
    @staticmethod
    def _untasked(session):
        tasked = select(Task.entity_id).where(Task.entity == "lead",
                                              Task.kind.in_(("first_contact", "refer_out")))
        return session.scalars(select(Lead).where(
            Lead.stage == "new", Lead.route.in_(("pipeline", "refer_out")),
            cast(Lead.id, String).not_in(tasked))).all()

    def checks(self) -> list[Check]:
        def check(session, now):
            n = len(self._untasked(session))
            return CheckResult(n == 0, f"{n} new leads have no follow-up task")

        def remedy(session, now):
            for lead in self._untasked(session):
                self._ensure_task(session, lead, now)

        return [Check("leads_without_task", check, remedy,
                      "Every new pipeline or refer-out lead must have a follow-up task.")]

    def optimize(self, session, now):
        since = now - timedelta(days=28)
        band = (Lead.score // 20) * 20
        rows = session.execute(
            select(band, func.count(),
                   func.sum(case((Lead.stage.in_(("qualified", "application")), 1), else_=0)))
            .where(Lead.created_at >= since).group_by(band).order_by(band)).all()
        out = [{"kind": "conversion_by_score_band", "window_days": 28,
                "rows": [{"band_from": int(b), "leads": c, "qualified": int(q or 0)}
                         for b, c, q in rows]}]
        out.append({"kind": "outcome_by_source", "window_days": 90,
                    "rows": self.outcomes_by_source(session, None, now)})
        return out

    def outcomes_by_source(self, session, company_id: int | None, now, days: int = 90) -> list[dict]:
        """Leads created in the last `days` days, by source: how many reached an application, funded, or ended
        without funding. `company_id=None` counts every company (the weekly review); screens always pass one."""
        query = (select(Lead.source, func.count(),
                        func.sum(case((Lead.stage.in_(("application", "funded")) | Lead.outcome.is_not(None), 1),
                                      else_=0)),
                        func.sum(case((Lead.outcome == "funded", 1), else_=0)),
                        func.sum(case((Lead.outcome.in_(("withdrawn", "denied", "incomplete")), 1), else_=0)))
                 .where(Lead.created_at >= now - timedelta(days=days)).group_by(Lead.source).order_by(Lead.source))
        if company_id is not None:
            query = query.where(Lead.company_id == company_id)
        return [{"source": s, "leads": n, "applications": int(a or 0), "funded": int(f or 0),
                 "ended_unfunded": int(x or 0), "funded_pct": round(100 * int(f or 0) / n, 1) if n else 0.0}
                for s, n, a, f, x in session.execute(query).all()]
