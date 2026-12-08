"""Compliance gate: may we contact this person, and may we take this loan here.

The contact-hour figures below are starting values and are NOT legal advice.
They are held as data so counsel can correct them without a code change, and
the weekly review keeps asking until someone records that counsel reviewed them.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import ForeignKey, Integer, String, UniqueConstraint, func, or_, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import DEFAULT_MARKETS, Company, audit, get_setting, set_setting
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

    # -- may we take this loan here ---------------------------------------
    def may_take(self, session: Session, company_id: int, state: str | None, segment: str) -> bool:
        markets = get_setting(session, company_id, "enabled_markets", DEFAULT_MARKETS)
        return {"state": state, "segment": segment} in markets

    def _misrouted(self, session: Session, early_only: bool):
        crm = self.registry.get("crm")
        out = []
        for company_id in session.scalars(select(Company.id)):
            markets = get_setting(session, company_id, "enabled_markets", DEFAULT_MARKETS)
            out += crm.leads_outside_markets(session, company_id, markets, early_only)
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

        return [
            Check("queued_to_suppressed", queued, remedy=cancel,
                  description="Nothing is queued for a suppressed contact"),
            Check("sent_to_suppressed", sent, description="Nothing was sent after an opt-out"),
            Check("pipeline_leads_in_closed_market", misrouted, remedy=self._hold_misrouted,
                  description="Every pipeline lead is in a market that is switched on"),
        ]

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
