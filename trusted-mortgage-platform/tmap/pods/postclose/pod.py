"""Post-close: keeps every funded loan on record for life and brings the borrower back when it matters.

A funded loan gets a record of its note terms, servicer and key dates. Dated triggers come from those terms:
a short-term investor loan nearing maturity, a prepayment penalty ending, a balloon coming due, a year since
closing, or the market rate falling well below the note rate. When a trigger's day arrives the borrower comes
back to the CRM as a past-client opportunity with a call task. No automated message is sent: a person calls,
and nobody who has opted out is put back in front of us.

This is also where a servicing module would attach later: the record holds the servicer and its loan number.
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import ForeignKey, Integer, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Task, audit
from tmap.kernel.pod import Check, CheckResult, Pod

SERVICER_DUE_DAYS = 15
SHORT_TERM_MONTHS = 36           # bridge, fix-and-flip and construction loans: refinance before maturity
LEAD_DAYS = {"maturity": 90, "prepay_end": 60, "balloon": 180, "anniversary": 0}
RATE_DROP_PCT = Decimal("0.75")  # note rate this far above the market is worth a call
SEASONING_MONTHS = 6
RATE_DROP_REPEAT_DAYS = 180
TRIGGER_KINDS = ("maturity", "prepay_end", "balloon", "anniversary", "rate_drop")
REASONS = {"maturity": "Short-term loan matures {d}: offer the refinance or the next deal",
           "prepay_end": "Prepayment penalty ends {d}: review a refinance",
           "balloon": "Balloon payment due {d}: arrange the refinance",
           "anniversary": "A year since closing ({d}): annual review",
           "rate_drop": "Market rate is {gap} points under the note rate: review a refinance"}


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


class ClosedLoan(Base):
    __tablename__ = "postclose_loans"
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    contact_id: Mapped[int | None] = mapped_column(Integer)
    section: Mapped[str] = mapped_column(String(12))
    channel: Mapped[str] = mapped_column(String(14))
    lender_id: Mapped[int | None] = mapped_column(Integer)
    amount_cents: Mapped[int | None] = mapped_column(Integer)
    rate_pct: Mapped[str | None] = mapped_column(String(10))
    term_months: Mapped[int | None] = mapped_column(Integer)
    funded_on: Mapped[date] = mapped_column()
    first_payment_on: Mapped[date | None] = mapped_column()
    maturity_on: Mapped[date | None] = mapped_column()
    prepay_penalty_ends_on: Mapped[date | None] = mapped_column()
    balloon_on: Mapped[date | None] = mapped_column()
    servicer: Mapped[str | None] = mapped_column(String(120))
    servicer_loan_number: Mapped[str | None] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(10), default="active", index=True)  # active | paid_off
    paid_off_on: Mapped[date | None] = mapped_column()
    payoff_reason: Mapped[str | None] = mapped_column(String(200))
    comp_reconciled: Mapped[bool] = mapped_column(default=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Trigger(Base):
    __tablename__ = "postclose_triggers"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("postclose_loans.loan_file_id"), index=True)
    kind: Mapped[str] = mapped_column(String(12))
    event_on: Mapped[date] = mapped_column()          # the date that matters (maturity, penalty end, ...)
    fire_on: Mapped[date] = mapped_column(index=True)  # when the borrower is brought back
    status: Mapped[str] = mapped_column(String(10), default="pending", index=True)
    # pending | fired | suppressed | cancelled
    note: Mapped[str | None] = mapped_column(String(300))
    fired_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class PostClosePod(Pod):
    name = "postclose"
    emits = frozenset({"client.opportunity"})

    def consumes(self):
        return {"loan.funded": self.on_funded, "comp.reconciled": self.on_comp}

    def get(self, session: Session, loan_id: int) -> ClosedLoan | None:
        return session.get(ClosedLoan, loan_id)

    def triggers(self, session: Session, loan_id: int) -> list[Trigger]:
        return session.scalars(select(Trigger).where(Trigger.loan_file_id == loan_id).order_by(Trigger.fire_on)).all()

    def on_funded(self, session: Session, event) -> None:
        from tmap.pods.crm.pod import Lead
        from tmap.pods.intake.pod import LoanFile
        p = event.payload
        loan = session.get(LoanFile, p["loan_file_id"])
        if loan is None or self.get(session, loan.id) is not None:
            return
        lead = session.get(Lead, loan.lead_id) if loan.lead_id else None
        f = self.registry.get("funding").get(session, loan.id)
        funded_on = date.fromisoformat(p["funded_on"])
        rec = ClosedLoan(loan_file_id=loan.id, company_id=loan.company_id,
                         contact_id=lead.contact_id if lead else self._contact_from_parties(session, loan),
                         section=loan.section, channel=p["channel"], lender_id=p.get("lender_id"),
                         amount_cents=p.get("amount_cents"), rate_pct=f.rate_pct if f else None,
                         term_months=self._approved_term(session, loan) or loan.term_months, funded_on=funded_on,
                         updated_at=utcnow())
        # First payment is due the first of the second month after funding (interest is paid in arrears).
        rec.first_payment_on = add_months(funded_on.replace(day=1), 2)
        if rec.term_months:
            rec.maturity_on = add_months(rec.first_payment_on, rec.term_months - 1)
        session.add(rec)
        session.flush()
        self.plan(session, rec)
        audit(session, company_id=rec.company_id, actor="postclose", entity="loan_file", entity_id=loan.id,
              action="postclose_opened", after={"maturity_on": rec.maturity_on.isoformat() if rec.maturity_on else None})

    def _approved_term(self, session: Session, loan) -> int | None:
        from tmap.pods.submission.pod import Submission
        sub = session.scalar(select(Submission).where(Submission.loan_file_id == loan.id,
                                                      Submission.status == "clear_to_close")
                             .order_by(Submission.id.desc()))
        term = (sub.approved_terms or {}).get("term_months") if sub else None
        return int(term) if term else None

    def _contact_from_parties(self, session: Session, loan) -> int | None:
        """A file opened by staff has no lead: find the borrower's contact by email or phone."""
        crm = self.registry.get("crm")
        for party in self.registry.get("intake").parties(session, loan):
            if party.role not in ("borrower", "guarantor"):
                continue
            for address in (party.email, party.phone):
                if address and (card := crm.find_contact(session, loan.company_id, address)):
                    return card["id"]
        return None

    def _borrower(self, session: Session, rec: ClosedLoan) -> dict | None:
        """Who to bring back: the CRM contact if there is one, else the borrower named on the file."""
        from tmap.pods.intake.pod import LoanFile
        if rec.contact_id and (card := self.registry.get("crm").contact_card(session, rec.contact_id)):
            return card
        loan = session.get(LoanFile, rec.loan_file_id)
        props = self.registry.get("intake").properties(session, loan)
        for party in self.registry.get("intake").parties(session, loan):
            if party.role in ("borrower", "guarantor") and (party.email or party.phone):
                return {"full_name": party.full_name, "email": party.email, "phone": party.phone,
                        "state": next((pr.state for pr in props if getattr(pr, "state", None)), None)}
        return None

    def on_comp(self, session: Session, event) -> None:
        rec = self.get(session, event.payload["loan_file_id"])
        if rec is not None:
            rec.comp_reconciled = True

    # -- terms and the triggers they create ---------------------------------------------------
    def plan(self, session: Session, rec: ClosedLoan) -> list[Trigger]:
        """Recomputes dated triggers from the terms. Triggers already fired are kept as history."""
        wanted: dict[str, date] = {}
        if rec.maturity_on and rec.term_months and rec.term_months <= SHORT_TERM_MONTHS and rec.balloon_on is None:
            wanted["maturity"] = rec.maturity_on
        if rec.prepay_penalty_ends_on:
            wanted["prepay_end"] = rec.prepay_penalty_ends_on
        if rec.balloon_on:
            wanted["balloon"] = rec.balloon_on
        wanted["anniversary"] = add_months(rec.funded_on, 12)
        have = {t.kind: t for t in self.triggers(session, rec.loan_file_id) if t.status == "pending"}
        out = []
        for kind, on in wanted.items():
            fire = on - timedelta(days=LEAD_DAYS[kind])
            t = have.pop(kind, None)
            if t is None:
                t = Trigger(company_id=rec.company_id, loan_file_id=rec.loan_file_id, kind=kind, event_on=on,
                            fire_on=fire)
                session.add(t)
            else:
                t.event_on, t.fire_on = on, fire
            out.append(t)
        for t in have.values():
            if t.kind != "rate_drop":
                t.status, t.note = "cancelled", "terms changed"
        session.flush()
        return out

    def update_terms(self, session: Session, rec: ClosedLoan, *, actor: str, **fields) -> ClosedLoan:
        allowed = {"servicer", "servicer_loan_number", "prepay_penalty_ends_on", "balloon_on", "first_payment_on",
                   "rate_pct", "term_months"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown field(s): {', '.join(sorted(bad))}")
        if rec.status != "active":
            raise ValueError("the loan is paid off")
        for k, v in fields.items():
            if k in ("servicer", "servicer_loan_number"):
                v = (v or "").strip()[:120] or None
            elif k == "rate_pct" and v is not None:
                v = str(Decimal(str(v)))
            elif k == "term_months" and v is not None:
                v = int(v)
                if not 1 <= v <= 480:
                    raise ValueError("the term is 1 to 480 months")
            elif k in ("balloon_on", "prepay_penalty_ends_on", "first_payment_on") and v is not None \
                    and v < rec.funded_on:
                raise ValueError(f"{k.replace('_', ' ')} cannot be before funding")
            setattr(rec, k, v)
        if {"first_payment_on", "term_months"} & set(fields) and rec.first_payment_on and rec.term_months:
            rec.maturity_on = add_months(rec.first_payment_on, rec.term_months - 1)
        rec.updated_at = utcnow()
        self.plan(session, rec)
        if rec.servicer:
            self._close_tasks(session, rec.loan_file_id, "record_servicer")
        audit(session, company_id=rec.company_id, actor=actor, entity="loan_file", entity_id=rec.loan_file_id,
              action="postclose_terms", after={"fields": sorted(fields)})
        return rec

    def record_payoff(self, session: Session, rec: ClosedLoan, *, paid_off_on: date, reason: str,
                      actor: str, now: datetime | None = None) -> ClosedLoan:
        if rec.status != "active":
            raise ValueError("the loan is already paid off")
        if not reason.strip():
            raise ValueError("say how the loan was paid off (refinanced with us, sold the property, ...)")
        if paid_off_on < rec.funded_on or paid_off_on > (now or utcnow()).date() + timedelta(days=1):
            raise ValueError("the payoff date must be between funding and today")
        rec.status, rec.paid_off_on, rec.payoff_reason = "paid_off", paid_off_on, reason.strip()[:200]
        for t in self.triggers(session, rec.loan_file_id):
            if t.status == "pending":
                t.status, t.note = "cancelled", "loan paid off"
        audit(session, company_id=rec.company_id, actor=actor, entity="loan_file", entity_id=rec.loan_file_id,
              action="paid_off", after={"on": paid_off_on.isoformat(), "reason": rec.payoff_reason})
        return rec

    def rate_watch(self, session: Session, company_id: int, *, section: str, market_rate_pct, today: date,
                   actor: str) -> list[Trigger]:
        """Today's market rate for a section, entered by a person or a rate feed: every seasoned loan whose note
        rate is at least RATE_DROP_PCT above it gets a rate-drop trigger, at most once per 180 days."""
        try:
            market = Decimal(str(market_rate_pct))
        except Exception:  # noqa: BLE001 - any unparseable input
            raise ValueError("the market rate is not a number") from None
        if not (Decimal(0) < market < Decimal(25)):
            raise ValueError("the market rate is out of range")
        out = []
        loans = session.scalars(select(ClosedLoan).where(ClosedLoan.company_id == company_id,
                                                         ClosedLoan.section == section,
                                                         ClosedLoan.status == "active")).all()
        for rec in loans:
            if not rec.rate_pct or add_months(rec.funded_on, SEASONING_MONTHS) > today:
                continue
            gap = Decimal(rec.rate_pct) - market
            if gap < RATE_DROP_PCT:
                continue
            recent = session.scalar(select(Trigger).where(
                Trigger.loan_file_id == rec.loan_file_id, Trigger.kind == "rate_drop",
                Trigger.status.in_(("pending", "fired", "suppressed")),
                Trigger.event_on > today - timedelta(days=RATE_DROP_REPEAT_DAYS)))
            if recent is not None:
                continue
            t = Trigger(company_id=company_id, loan_file_id=rec.loan_file_id, kind="rate_drop", event_on=today,
                        fire_on=today, note=f"note {rec.rate_pct}%, market {market}%, gap {gap}")
            session.add(t)
            out.append(t)
        session.flush()
        audit(session, company_id=company_id, actor=actor, entity="company", entity_id=company_id,
              action="rate_watch", after={"section": section, "market": str(market), "triggers": len(out)})
        return out

    # -- firing ------------------------------------------------------------------------------
    def fire_due(self, session: Session, today: date, now: datetime | None = None) -> int:
        n, now = 0, now or utcnow()
        due = session.scalars(select(Trigger).where(Trigger.status == "pending", Trigger.fire_on <= today)).all()
        for t in due:
            rec = self.get(session, t.loan_file_id)
            if rec.status != "active":
                t.status, t.note = "cancelled", "loan paid off"
                continue
            who = self._borrower(session, rec)
            compliance = self.registry.get("compliance")
            if who is None or any(compliance.is_suppressed(session, rec.company_id, a, rec.contact_id)
                                  for a in (who["email"], who["phone"]) if a):
                t.status, t.note = "suppressed", "no way to reach the borrower, or the borrower opted out"
                continue
            gap = (t.note or "").rsplit("gap ", 1)[-1] if t.kind == "rate_drop" else ""
            reason = REASONS[t.kind].format(d=t.event_on.isoformat(), gap=gap)
            t.status, t.fired_at = "fired", now
            self.emit(session, "client.opportunity", {
                "trigger_id": t.id, "kind": t.kind, "loan_file_id": rec.loan_file_id, "contact_id": rec.contact_id,
                "full_name": who["full_name"], "email": who["email"], "phone": who["phone"],
                "segment": rec.section, "state": who.get("state"),
                "reason": reason, "event_on": t.event_on.isoformat()}, rec.company_id)
            n += 1
        return n

    def tick(self, session: Session, now: datetime) -> dict:
        return {"fired": self.fire_due(session, now.date(), now)}

    # -- self-checks -------------------------------------------------------------------------
    def _close_tasks(self, session: Session, loan_id: int, kind: str) -> None:
        for t in session.scalars(select(Task).where(Task.kind == kind, Task.entity_id == str(loan_id),
                                                    Task.done_at.is_(None))):
            t.done_at = utcnow()

    def _no_servicer(self, session: Session, today: date) -> list[ClosedLoan]:
        cutoff = today - timedelta(days=SERVICER_DUE_DAYS)
        return session.scalars(select(ClosedLoan).where(ClosedLoan.status == "active", ClosedLoan.servicer.is_(None),
                                                        ClosedLoan.funded_on <= cutoff)).all()

    def _overdue(self, session: Session, today: date) -> list[Trigger]:
        return session.scalars(select(Trigger).where(Trigger.status == "pending",
                                                     Trigger.fire_on < today - timedelta(days=1))).all()

    def checks(self) -> list[Check]:
        def servicer(session, now):
            n = len(self._no_servicer(session, now.date()))
            return CheckResult(n == 0, f"{n} funded loan(s) with no servicer recorded after {SERVICER_DUE_DAYS} days")

        def servicer_tasks(session, now):
            for rec in self._no_servicer(session, now.date()):
                if session.scalar(select(Task).where(Task.kind == "record_servicer",
                                                     Task.entity_id == str(rec.loan_file_id),
                                                     Task.done_at.is_(None))) is None:
                    session.add(Task(company_id=rec.company_id, pod=self.name, kind="record_servicer",
                                     title="Record who services this loan and its servicing loan number "
                                           "(from the welcome letter or the lender)", entity="loan_file",
                                     entity_id=str(rec.loan_file_id), due_at=now))

        def fired(session, now):
            n = len(self._overdue(session, now.date()))
            return CheckResult(n == 0, f"{n} trigger(s) past their day and not fired")

        def fire(session, now):
            self.fire_due(session, now.date(), now)

        return [Check("servicer_recorded", servicer, remedy=servicer_tasks,
                      description="Every funded loan has its servicer recorded within 15 days"),
                Check("triggers_fired", fired, remedy=fire,
                      description="Every trigger whose day has come has brought the borrower back")]

    def optimize(self, session: Session, now: datetime) -> list[dict]:
        today = now.date()
        horizon = today + timedelta(days=90)
        upcoming = session.scalars(select(Trigger).where(Trigger.status == "pending",
                                                         Trigger.kind.in_(("prepay_end", "balloon", "maturity")),
                                                         Trigger.event_on <= horizon)).all()
        since = now - timedelta(days=28)
        fired = session.scalars(select(Trigger).where(Trigger.status == "fired", Trigger.fired_at >= since)).all()
        by_kind: dict[str, int] = {}
        for t in upcoming:
            by_kind[t.kind] = by_kind.get(t.kind, 0) + 1
        return [{"kind": "upcoming_dates", "within_days": 90, "loans": len({t.loan_file_id for t in upcoming}),
                 "by_kind": by_kind},
                {"kind": "opportunities_raised", "window_days": 28, "fired": len(fired),
                 "suppressed": len(session.scalars(select(Trigger).where(Trigger.status == "suppressed")).all())}]
