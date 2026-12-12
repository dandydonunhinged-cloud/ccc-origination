"""Compliance gate: may we contact this person, and may we take this loan here.

Consumer (residential, personal-use) loans need a licence: the company's and the loan
originator's, both active, for the property's state. Business-purpose loans (investor and
commercial) do not, and may be taken now. The licence register below is the only thing that
opens consumer lending; switching a market on is not enough.

The contact-hour figures below are starting values and are NOT legal advice.
They are held as data so counsel can correct them without a code change, and
the weekly review keeps asking until someone records that counsel reviewed them.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import ForeignKey, Integer, String, UniqueConstraint, func, or_, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import DEFAULT_MARKETS, Company, Task, audit, get_setting, set_setting
from tmap.kernel.pod import Check, CheckResult, Pod

# Hours (local to the recipient) in which a text may be sent: weekday -> (from, to), Monday = 0.
# "default" is the federal telemarketing window; TX is the narrower Texas window.
DEFAULT_CONTACT_HOURS = {
    "default": {str(d): [8, 21] for d in range(7)},
    "TX": {**{str(d): [9, 21] for d in range(6)}, "6": [12, 21]},
}
# A state can span time zones; the window must be open in every one of them.
STATE_ZONES = {"TX": ["America/Chicago", "America/Denver"]}
ALL_US_ZONES = ["America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles",
                "America/Anchorage", "Pacific/Honolulu"]
REVIEW_EVERY_DAYS = 90


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""
    retry_later: bool = False  # refused only because of the hour


class Suppression(Base):
    """An address we must not contact. Rows are never deleted."""

    __tablename__ = "compliance_suppressions"
    __table_args__ = (UniqueConstraint("company_id", "address"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    address: Mapped[str] = mapped_column(String(320), index=True)  # email or +1 phone
    contact_id: Mapped[int | None] = mapped_column(Integer, index=True)
    reason: Mapped[str] = mapped_column(String(30))
    source: Mapped[str] = mapped_column(String(320))  # a pod name, or the staff email that added it
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Wording(Base):
    """Consent and disclosure text. Each change is a new version with a named approver."""

    __tablename__ = "compliance_wordings"
    __table_args__ = (UniqueConstraint("company_id", "key", "version"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    key: Mapped[str] = mapped_column(String(60))
    version: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(String(4000))
    approved_by: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


LICENCE_KINDS = {"company": "Company licence (Texas: SML residential mortgage company licence)",
                 "originator": "Loan originator licence (NMLS RMLO) of the person taking applications"}
EXPIRY_WARNING_DAYS = 60


class Licence(Base):
    """A licence the company or its originator holds. The number is stored, never shown publicly."""
    __tablename__ = "compliance_licences"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    state: Mapped[str] = mapped_column(String(2))
    kind: Mapped[str] = mapped_column(String(12))          # company | originator
    holder: Mapped[str] = mapped_column(String(200))
    number: Mapped[str] = mapped_column(String(40))
    effective_on: Mapped[date] = mapped_column()
    expires_on: Mapped[date | None] = mapped_column()
    source: Mapped[str] = mapped_column(String(300))       # where it was checked, e.g. NMLS Consumer Access
    recorded_by: Mapped[str] = mapped_column(String(320))
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    revoked_reason: Mapped[str | None] = mapped_column(String(300))


class CompliancePod(Pod):
    name = "compliance"
    emits = frozenset({"contact.suppressed"})

    def consumes(self):
        return {"outreach.unsubscribed": self.on_unsubscribed,
                "company.settings.changed": self.on_settings_changed}

    # -- may we contact ----------------------------------------------------
    def is_suppressed(self, session: Session, company_id: int, address: str | None,
                      contact_id: int | None = None) -> bool:
        clauses = []
        if address:
            clauses.append(Suppression.address == address)
        if contact_id is not None:
            clauses.append(Suppression.contact_id == contact_id)
        if not clauses:
            return False
        return session.scalar(select(func.count()).select_from(Suppression).where(
            Suppression.company_id == company_id, or_(*clauses))) > 0

    def may_contact(self, session: Session, company_id: int, *, channel: str, address: str | None,
                    contact_id: int | None, consent: bool, state: str | None,
                    now: datetime | None = None) -> Decision:
        now = now or utcnow()
        if not address:
            return Decision(False, "no address")
        if self.is_suppressed(session, company_id, address, contact_id):
            return Decision(False, "opted out")
        if not consent:
            return Decision(False, f"no {channel} consent on record")
        if channel == "sms" and not self.within_contact_hours(session, company_id, state, now):
            return Decision(False, "outside contact hours", retry_later=True)
        return Decision(True)

    def within_contact_hours(self, session: Session, company_id: int, state: str | None,
                             now: datetime) -> bool:
        hours = get_setting(session, company_id, "contact_hours", DEFAULT_CONTACT_HOURS)
        table = hours.get(state or "", hours["default"])
        # Only Texas has its own zone list so far; any other state must fit every US zone.
        for zone in STATE_ZONES.get(state or "", ALL_US_ZONES):
            local = now.astimezone(ZoneInfo(zone))
            start, end = table[str(local.weekday())]
            if not (start <= local.hour < end):
                return False
        return True

    # -- opt-outs ----------------------------------------------------------
    def suppress(self, session: Session, company_id: int, addresses: list[str], *, reason: str,
                 source: str, contact_id: int | None = None, now: datetime | None = None) -> list[str]:
        """Records the opt-out for every address given and tells the other pods. Idempotent."""
        now, added = now or utcnow(), []
        for address in dict.fromkeys(a for a in addresses if a):
            exists = session.scalar(select(func.count()).select_from(Suppression).where(
                Suppression.company_id == company_id, Suppression.address == address))
            if exists:
                continue
            session.add(Suppression(company_id=company_id, address=address, contact_id=contact_id,
                                    reason=reason, source=source, created_at=now))
            added.append(address)
        if added:
            session.flush()
            audit(session, company_id=company_id, actor=source, entity="suppression",
                  entity_id=contact_id or added[0], action="add", after={"addresses": added, "reason": reason})
            self.emit(session, "contact.suppressed",
                      {"contact_id": contact_id, "addresses": added, "reason": reason}, company_id)
        return added

    def on_unsubscribed(self, session: Session, event) -> None:
        p = event.payload
        self.suppress(session, event.company_id, p.get("addresses") or [], reason=p.get("reason", "opt_out"),
                      source="outreach", contact_id=p.get("contact_id"), now=event.created_at)

    # -- licences ---------------------------------------------------------
    def record_licence(self, session: Session, company_id: int, *, state: str, kind: str, holder: str, number: str,
                       effective_on: date, expires_on: date | None, source: str, actor: str,
                       now: datetime | None = None) -> Licence:
        state = (state or "").strip().upper()
        if len(state) != 2 or not state.isalpha():
            raise ValueError("the state is two letters")
        if kind not in LICENCE_KINDS:
            raise ValueError("the licence is the company's or the loan originator's")
        if not holder.strip() or not number.strip():
            raise ValueError("name the holder and the licence number")
        if expires_on is not None and expires_on <= effective_on:
            raise ValueError("the licence must expire after it takes effect")
        if len(source.strip()) < 10:
            raise ValueError("say where the licence was checked (for example NMLS Consumer Access, and the date)")
        now = now or utcnow()
        row = Licence(company_id=company_id, state=state, kind=kind, holder=holder.strip()[:200],
                      number=number.strip()[:40], effective_on=effective_on, expires_on=expires_on,
                      source=source.strip()[:300], recorded_by=actor[:320], recorded_at=now)
        session.add(row)
        session.flush()
        audit(session, company_id=company_id, actor=actor, entity="licence", entity_id=row.id, action="record",
              after={"state": state, "kind": kind, "effective_on": effective_on.isoformat(),
                     "expires_on": expires_on.isoformat() if expires_on else None})
        return row

    def revoke_licence(self, session: Session, row: Licence, *, reason: str, actor: str,
                       now: datetime | None = None) -> Licence:
        if row.revoked_at is not None:
            raise ValueError("the licence is already withdrawn")
        if len(reason.strip()) < 5:
            raise ValueError("say why the licence no longer counts")
        row.revoked_at, row.revoked_reason = now or utcnow(), reason.strip()[:300]
        audit(session, company_id=row.company_id, actor=actor, entity="licence", entity_id=row.id, action="revoke",
              after={"reason": row.revoked_reason})
        self._close_unlicensed_markets(session, row.company_id, (now or utcnow()).date())
        return row

    def licences(self, session: Session, company_id: int) -> list[Licence]:
        return session.scalars(select(Licence).where(Licence.company_id == company_id)
                               .order_by(Licence.state, Licence.kind, Licence.effective_on.desc())).all()

    def _active(self, session: Session, company_id: int, state: str, kind: str, on: date) -> Licence | None:
        return session.scalars(select(Licence).where(
            Licence.company_id == company_id, Licence.state == state, Licence.kind == kind,
            Licence.revoked_at.is_(None), Licence.effective_on <= on,
            or_(Licence.expires_on.is_(None), Licence.expires_on > on))
            .order_by(Licence.effective_on.desc())).first()

    def consumer_licence_gap(self, session: Session, company_id: int, state: str | None,
                             on: date | None = None) -> str:
        """Why consumer loans may not be taken in this state on this day; empty when they may."""
        on = on or utcnow().date()
        state = (state or "").upper()
        if not state:
            return "the property's state is not known"
        missing = [LICENCE_KINDS[k].split(" (")[0].lower() for k in ("company", "originator")
                   if self._active(session, company_id, state, k, on) is None]
        return f"no active {' or '.join(missing)} on file for {state}" if missing else ""

    def require_consumer_licence(self, session: Session, loan, on: date | None = None) -> None:
        """Raises unless every property on a consumer file is in a state where we are licensed."""
        if loan.section != "consumer":
            return
        states = {p.state for p in self.registry.get("intake").properties(session, loan)} or {None}
        gaps = [g for g in (self.consumer_licence_gap(session, loan.company_id, s, on) for s in sorted(states, key=str))
                if g]
        if gaps:
            raise ValueError("consumer loans need a licence: " + "; ".join(gaps)
                             + ". Business-purpose (investor and commercial) loans can go ahead.")

    def open_markets(self, session: Session, company_id: int, on: date | None = None) -> list[dict]:
        """The markets switched on, less any consumer market we are not licensed for today."""
        markets = get_setting(session, company_id, "enabled_markets", DEFAULT_MARKETS)
        return [m for m in markets if m["segment"] != "consumer"
                or not self.consumer_licence_gap(session, company_id, m["state"], on)]

    def _unlicensed_markets(self, session: Session, company_id: int, on: date) -> list[dict]:
        markets = get_setting(session, company_id, "enabled_markets", DEFAULT_MARKETS)
        return [m for m in markets if m["segment"] == "consumer"
                and self.consumer_licence_gap(session, company_id, m["state"], on)]

    def _close_unlicensed_markets(self, session: Session, company_id: int, on: date) -> list[dict]:
        bad = self._unlicensed_markets(session, company_id, on)
        if bad:
            markets = get_setting(session, company_id, "enabled_markets", DEFAULT_MARKETS)
            set_setting(session, company_id, "enabled_markets", [m for m in markets if m not in bad],
                        actor="compliance")
            session.add(Task(company_id=company_id, pod=self.name, kind="consumer_market_closed",
                             title="Consumer lending was switched off in " + ", ".join(m["state"] for m in bad)
                                   + ": no active licence on file. Record the licence to switch it back on.",
                             due_at=utcnow()))
            self._hold_misrouted(session)
        return bad

    def _expiring(self, session: Session, today: date) -> list[Licence]:
        return session.scalars(select(Licence).where(
            Licence.revoked_at.is_(None), Licence.expires_on.is_not(None),
            Licence.expires_on > today, Licence.expires_on <= today + timedelta(days=EXPIRY_WARNING_DAYS))).all()

    # -- may we take this loan here ---------------------------------------
    def may_take(self, session: Session, company_id: int, state: str | None, segment: str) -> bool:
        return {"state": state, "segment": segment} in self.open_markets(session, company_id)

    def _misrouted(self, session: Session, early_only: bool):
        crm = self.registry.get("crm")
        out = []
        for company_id in session.scalars(select(Company.id)):
            out += crm.leads_outside_markets(session, company_id, self.open_markets(session, company_id), early_only)
        return out

    def _hold_misrouted(self, session: Session, now=None) -> int:
        crm, leads = self.registry.get("crm"), self._misrouted(session, early_only=True)
        for lead in leads:
            crm.hold(session, lead, f"{lead.state} is no longer switched on for {lead.segment} loans",
                     actor="compliance")
        return len(leads)

    def on_settings_changed(self, session: Session, event) -> None:
        if event.payload.get("key") == "enabled_markets":
            self._hold_misrouted(session)

    # -- wording -----------------------------------------------------------
    def publish_wording(self, session: Session, company_id: int, key: str, text: str, approved_by: str,
                        now: datetime | None = None) -> Wording:
        if not (approved_by or "").strip():
            raise ValueError("wording needs a named approver")
        latest = self.wording(session, company_id, key)
        row = Wording(company_id=company_id, key=key, version=(latest.version + 1 if latest else 1),
                      text=text, approved_by=approved_by.strip(), created_at=now or utcnow())
        session.add(row)
        audit(session, company_id=company_id, actor=approved_by, entity="wording", entity_id=key,
              action="publish", before=latest.version if latest else None, after=row.version)
        return row

    def wording(self, session: Session, company_id: int, key: str) -> Wording | None:
        return session.scalars(select(Wording).where(Wording.company_id == company_id, Wording.key == key)
                               .order_by(Wording.version.desc())).first()

    def record_rules_review(self, session: Session, company_id: int, reviewer: str,
                            now: datetime | None = None) -> None:
        set_setting(session, company_id, "compliance_rules_reviewed",
                    {"by": reviewer, "at": (now or utcnow()).isoformat()}, actor=reviewer)

    # -- self-checks -------------------------------------------------------
    def checks(self) -> list[Check]:
        outreach = lambda: self.registry.get("outreach")  # noqa: E731

        def queued(session, now):
            n = len(outreach().queued_to_suppressed(session))
            return CheckResult(n == 0, f"{n} queued message(s) addressed to someone who opted out")

        def cancel(session, now):
            outreach().cancel_queued_to_suppressed(session, now)

        def sent(session, now):
            n = outreach().count_sent_after_opt_out(session)
            return CheckResult(n == 0, f"{n} message(s) were sent after the recipient opted out")

        def misrouted(session, now):
            n = len(self._misrouted(session, early_only=False))
            return CheckResult(n == 0, f"{n} pipeline lead(s) are in a market that is switched off")

        def unlicensed(session, now):
            n = sum(len(self._unlicensed_markets(session, c, now.date())) for c in session.scalars(select(Company.id)))
            return CheckResult(n == 0, f"{n} consumer market(s) switched on without an active licence")

        def close_unlicensed(session, now):
            for company_id in session.scalars(select(Company.id)):
                self._close_unlicensed_markets(session, company_id, now.date())

        def expiring(session, now):
            rows = [r for r in self._expiring(session, now.date()) if not self._renewal_task(session, r)]
            return CheckResult(not rows, f"{len(rows)} licence(s) expire within {EXPIRY_WARNING_DAYS} days "
                                         "with no renewal task")

        def renewal_tasks(session, now):
            for r in self._expiring(session, now.date()):
                if not self._renewal_task(session, r):
                    session.add(Task(company_id=r.company_id, pod=self.name, kind="licence_renewal",
                                     title=f"Renew the {r.state} {r.kind} licence for {r.holder}: it expires "
                                           f"{r.expires_on.isoformat()}", entity="licence", entity_id=str(r.id),
                                     due_at=datetime.combine(r.expires_on - timedelta(days=30), datetime.min.time(),
                                                             tzinfo=now.tzinfo)))

        return [
            Check("consumer_market_unlicensed", unlicensed, remedy=close_unlicensed,
                  description="Consumer lending is switched on only where both licences are active"),
            Check("licence_expiring", expiring, remedy=renewal_tasks,
                  description=f"Every licence expiring within {EXPIRY_WARNING_DAYS} days has a renewal task"),
            Check("queued_to_suppressed", queued, remedy=cancel,
                  description="Nothing is queued for a suppressed contact"),
            Check("sent_to_suppressed", sent, description="Nothing was sent after an opt-out"),
            Check("pipeline_leads_in_closed_market", misrouted, remedy=self._hold_misrouted,
                  description="Every pipeline lead is in a market that is switched on"),
        ]

    def _renewal_task(self, session: Session, row: Licence) -> bool:
        return session.scalar(select(func.count()).select_from(Task).where(
            Task.kind == "licence_renewal", Task.entity_id == str(row.id))) > 0

    # -- weekly review -----------------------------------------------------
    def optimize(self, session: Session, now: datetime) -> list[dict]:
        rows = session.execute(select(Suppression.reason, func.count()).where(
            Suppression.created_at >= now - timedelta(days=7)).group_by(Suppression.reason)
            .order_by(Suppression.reason)).all()
        findings = [{"kind": "opt_outs_by_reason", "window_days": 7, "rows": [list(r) for r in rows]}]
        for company_id in session.scalars(select(Company.id)):
            review = get_setting(session, company_id, "compliance_rules_reviewed")
            stale = review is None or datetime.fromisoformat(review["at"]) < now - timedelta(days=REVIEW_EVERY_DAYS)
            if stale:
                findings.append({"kind": "proposal", "company_id": company_id, "detail":
                                 "Contact-hour and consent rules have not been reviewed by counsel in the last "
                                 f"{REVIEW_EVERY_DAYS} days. Have them checked against current federal and state "
                                 "rules and record the review."})
        return findings
