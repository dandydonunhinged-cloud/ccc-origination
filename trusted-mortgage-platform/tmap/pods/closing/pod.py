"""Closing: from clear to close through recording.

Builds the closing checklist for the file, schedules the closing only on a day the law allows (the
disclosure waiting periods for consumer loans, the Texas home equity rules), guards the wire against
fraud, and refuses to mark a loan closed while anything required is open. For a consumer refinance of the
borrower's home it works out when the right to cancel ends, so funding waits for it.

Money is never moved here; funding does that, from the `loan.closed` event.
"""
from __future__ import annotations

import hmac
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel import crypto
from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Task, audit
from tmap.kernel.pod import Check, CheckResult, Pod
from tmap.pods.disclosures.calendar import add_specific

LOCATIONS = ("title_office", "attorney_office", "lender_office", "mobile", "remote")
TEXAS_HOME_EQUITY_LOCATIONS = ("title_office", "attorney_office", "lender_office")
RESCISSION_DAYS = 3          # specific business days after closing (12 CFR 1026.23)
URGENT_DAYS = 3              # open items this close to the closing get a task each
RECORDING_DUE_DAYS = 30
ITEM_STATUSES = ("open", "done", "waived")

# code: (label, applies(ctx) -> reason or None)
ITEMS: dict[str, tuple[str, Any]] = {
    "title_commitment_cleared": ("Title commitment with requirements cleared", lambda c: "every loan"),
    "insurance_binder": ("Insurance binder effective at closing, lender named as mortgagee", lambda c: "every loan"),
    "flood_insurance": ("Flood insurance policy",
                        lambda c: "the property is in a flood zone" if c["flood_zone"] else None),
    "settlement_statement": ("Final settlement statement approved by the lender",
                             lambda c: "the money at closing must match the approval"),
    "cd_matches_statement": ("Closing Disclosure figures match the settlement statement",
                             lambda c: "consumer loan" if c["consumer"] else None),
    "closing_package": ("Lender's closing package received by the settlement agent", lambda c: "every loan"),
    "payoffs_current": ("Payoff statements good through the closing date",
                        lambda c: "existing liens are paid off" if c["liens"] else None),
    "entity_authority": ("Entity resolution authorising the loan and signer",
                         lambda c: "the borrower is an entity" if c["entity"] else None),
    "texas_fmv_acknowledgment": ("Texas fair market value acknowledgment signed by borrower and lender",
                                 lambda c: "Texas home equity loan" if c["texas_he"] else None),
    "hpml_escrow": ("Escrow account for taxes and insurance set up (higher-priced first lien, 12 CFR 1026.35(b))",
                    lambda c: "higher-priced mortgage loan" if c.get("hpml") else None),
    "hpml_appraisal": ("Interior appraisal by a certified or licensed appraiser, copy given to the borrower at least "
                       "3 business days before closing (12 CFR 1026.35(c))",
                       lambda c: "higher-priced mortgage loan" if c.get("hpml") else None),
    "wire_verified": ("Settlement agent's wire instructions verified by phone", lambda c: "every loan"),
}


class Closing(Base):
    __tablename__ = "closings"
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    status: Mapped[str] = mapped_column(String(12), default="preparing", index=True)
    # preparing | scheduled | closed | cancelled
    lender_id: Mapped[int | None] = mapped_column(Integer)
    ctc_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    scheduled_for: Mapped[date | None] = mapped_column()
    location: Mapped[str | None] = mapped_column(String(16))
    settlement_agent: Mapped[Any] = mapped_column(JSON, default=dict)  # company, contact, email, phone, file_no
    flood_zone: Mapped[bool] = mapped_column(Boolean, default=False)
    cash_to_close_cents: Mapped[int | None] = mapped_column(Integer)
    wire_fingerprint: Mapped[str | None] = mapped_column(String(64))   # keyed hash of routing + account
    wire_last4: Mapped[str | None] = mapped_column(String(4))
    wire_verified_by: Mapped[str | None] = mapped_column(String(320))
    wire_verified_how: Mapped[str | None] = mapped_column(String(300))
    wire_verified_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    closed_on: Mapped[date | None] = mapped_column()
    rescission_ends: Mapped[date | None] = mapped_column()
    recorded_on: Mapped[date | None] = mapped_column()
    instrument_number: Mapped[str | None] = mapped_column(String(60))
    note: Mapped[str | None] = mapped_column(String(500))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class ClosingItem(Base):
    __tablename__ = "closing_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    code: Mapped[str] = mapped_column(String(40))
    label: Mapped[str] = mapped_column(String(200))
    reason: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(8), default="open")
    by: Mapped[str | None] = mapped_column(String(320))
    at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    note: Mapped[str | None] = mapped_column(String(500))


def wire_fingerprint(routing: str, account: str) -> str:
    """A keyed hash of the wire details: detects any change without keeping the account number."""
    return crypto.fingerprint("wire", f"{routing.strip()}|{account.strip()}")


class ClosingPod(Pod):
    name = "closing"
    emits = frozenset({"closing.scheduled", "loan.closed"})

    def consumes(self):
        return {"loan.cleared_to_close": self.on_ctc, "disclosure.clock.cleared": self.on_clock,
                "loan.ended": self.on_loan_ended}

    def on_loan_ended(self, session: Session, event) -> None:
        c = self.get(session, event.payload["loan_file_id"])
        if c is None or c.status in ("closed", "cancelled"):
            return
        from tmap.pods.intake.pod import LoanFile
        self.cancel(session, session.get(LoanFile, c.loan_file_id), actor="closing", now=event.created_at,
                    reason=f"Loan file {event.payload['outcome']}")

    # -- setup -------------------------------------------------------------------------------
    def get(self, session: Session, loan_id: int) -> Closing | None:
        return session.get(Closing, loan_id)

    def items(self, session: Session, loan_id: int) -> list[ClosingItem]:
        return session.scalars(select(ClosingItem).where(ClosingItem.loan_file_id == loan_id)
                               .order_by(ClosingItem.id)).all()

    def on_ctc(self, session: Session, event) -> None:
        from tmap.pods.intake.pod import LoanFile
        p = event.payload
        loan = session.get(LoanFile, p["loan_file_id"])
        if loan is None:
            return
        c = self.get(session, loan.id) or Closing(loan_file_id=loan.id, company_id=loan.company_id,
                                                   updated_at=utcnow(), settlement_agent={})
        if c.status == "closed":
            return
        at = datetime.fromisoformat(p["at"]) if p.get("at") else utcnow()
        c.lender_id, c.ctc_at, c.updated_at = p.get("lender_id"), at, at
        session.add(c)
        session.flush()
        self.build(session, loan)
        audit(session, company_id=loan.company_id, actor="closing", entity="loan_file", entity_id=loan.id,
              action="closing_opened", after={"items": len(self.items(session, loan.id))})

    def _ctx(self, session: Session, loan, c: Closing) -> dict:
        intake = self.registry.get("intake")
        props, parties = intake.properties(session, loan), intake.parties(session, loan)
        price = self.registry.get("disclosures").price_test(session, loan) if loan.section == "consumer" else None
        return {"consumer": loan.section == "consumer", "flood_zone": c.flood_zone,
                "hpml": bool(price and price.hpml),
                "liens": any(p.existing_liens_cents for p in props),
                "entity": any(p.role == "entity" for p in parties),
                "texas_he": loan.section == "consumer" and self.registry.get("disclosures").texas_applies(session, loan)}

    def build(self, session: Session, loan) -> list[ClosingItem]:
        """Adds the items that now apply; never removes one a person has touched."""
        c = self.get(session, loan.id)
        ctx = self._ctx(session, loan, c)
        have = {i.code: i for i in self.items(session, loan.id)}
        added = []
        for code, (label, applies) in ITEMS.items():
            why = applies(ctx)
            if why and code not in have:
                item = ClosingItem(loan_file_id=loan.id, code=code, label=label, reason=why)
                session.add(item)
                added.append(item)
            elif not why and code in have and have[code].status == "open" and have[code].by is None:
                session.delete(have[code])
        session.flush()
        return added

    def update(self, session: Session, loan, *, actor: str, now: datetime | None = None, **fields) -> Closing:
        c = self._open(session, loan)
        allowed = {"settlement_agent", "flood_zone", "cash_to_close", "location", "note"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown field(s): {', '.join(sorted(bad))}")
        from tmap.pods.intake.pod import cents
        if "location" in fields and fields["location"] not in LOCATIONS:
            raise ValueError(f"location must be one of {', '.join(LOCATIONS)}")
        for k, v in fields.items():
            if k == "cash_to_close":
                c.cash_to_close_cents = cents(v)
            elif k == "settlement_agent":
                merged = dict(c.settlement_agent or {})  # a partial update keeps the other fields
                merged.update({kk: str(vv).strip()[:200] for kk, vv in (v or {}).items()
                               if kk in ("company", "contact", "email", "phone", "file_no")})
                c.settlement_agent = {kk: vv for kk, vv in merged.items() if vv}
            elif k == "note":
                c.note = (v or "")[:500] or None
            else:
                setattr(c, k, v)
        c.updated_at = now or utcnow()
        self.build(session, loan)
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="closing_update", after={"fields": sorted(fields)})
        return c

    def _open(self, session: Session, loan) -> Closing:
        c = self.get(session, loan.id)
        if c is None:
            raise ValueError("the loan is not clear to close yet")
        if c.status in ("closed", "cancelled"):
            raise ValueError(f"the closing is {c.status}")
        return c

    # -- items -------------------------------------------------------------------------------
    def mark(self, session: Session, item: ClosingItem, *, status: str, actor: str, note: str = "",
             now: datetime | None = None) -> ClosingItem:
        if status not in ("done", "waived"):
            raise ValueError("an item is marked done or waived")
        if item.code == "wire_verified":
            raise ValueError("record the wire verification itself; it marks this item")
        if status == "waived" and not note.strip():
            raise ValueError("say why the item is waived")
        from tmap.pods.intake.pod import LoanFile
        self._open(session, session.get(LoanFile, item.loan_file_id))
        item.status, item.by, item.at, item.note = status, actor[:320], now or utcnow(), note.strip()[:500] or None
        audit(session, company_id=session.get(Closing, item.loan_file_id).company_id, actor=actor, entity="loan_file",
              entity_id=item.loan_file_id, action=f"closing_item_{status}", after={"code": item.code})
        self._task_done(session, item.loan_file_id, f"closing_item:{item.code}", now or utcnow())
        return item

    def record_wire(self, session: Session, loan, *, routing: str, account: str, verified_by: str, how: str,
                    actor: str, now: datetime | None = None) -> Closing:
        """The settlement agent's wire details, confirmed by a call to a number not taken from the
        instructions themselves. Any later change to the details undoes the verification."""
        c = self._open(session, loan)
        routing, account = (routing or "").strip(), (account or "").strip()
        if not (routing.isdigit() and len(routing) == 9):
            raise ValueError("the routing number is 9 digits")
        if not (account.isdigit() and 4 <= len(account) <= 17):
            raise ValueError("the account number is 4 to 17 digits")
        if len((how or "").strip()) < 15:
            raise ValueError("say how it was verified: who was called, at which number, and where that number came from")
        now = now or utcnow()
        fp = wire_fingerprint(routing, account)
        changed = c.wire_fingerprint is not None and c.wire_fingerprint != fp
        c.wire_fingerprint, c.wire_last4 = fp, account[-4:]
        c.wire_verified_by, c.wire_verified_how, c.wire_verified_at = verified_by[:320], how.strip()[:300], now
        item = next((i for i in self.items(session, loan.id) if i.code == "wire_verified"), None)
        if item is not None:
            item.status, item.by, item.at = "done", actor[:320], now
            item.note = f"account ending {c.wire_last4}" + (" (changed from earlier instructions)" if changed else "")
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="wire_verified", after={"last4": c.wire_last4, "changed": changed})
        return c

    def check_wire(self, session: Session, loan, *, routing: str, account: str) -> bool:
        """True when these details are the ones verified; a mismatch is a fraud warning."""
        c = self.get(session, loan.id)
        return bool(c and c.wire_fingerprint and hmac.compare_digest(c.wire_fingerprint,
                                                                     wire_fingerprint(routing, account)))

    def report_wire_change(self, session: Session, loan, *, actor: str, note: str, now: datetime | None = None) -> None:
        """New wire instructions arrived: the earlier verification no longer counts."""
        c = self._open(session, loan)
        c.wire_fingerprint = c.wire_verified_at = c.wire_verified_by = c.wire_verified_how = None
        item = next((i for i in self.items(session, loan.id) if i.code == "wire_verified"), None)
        if item is not None:
            item.status, item.by, item.at, item.note = "open", None, None, f"new instructions: {note.strip()[:400]}"
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="wire_change_reported", after={"note": note.strip()[:200]})
        session.add(Task(company_id=loan.company_id, pod=self.name, kind="wire_change",
                         title="Wire instructions changed: verify by phone with a known number before any money moves",
                         entity="loan_file", entity_id=str(loan.id), due_at=now or utcnow()))

    # -- scheduling and closing --------------------------------------------------------------
    def date_problems(self, session: Session, loan, day: date, location: str | None) -> list[str]:
        out = []
        if loan.section == "consumer":
            disclosures = self.registry.get("disclosures")
            out += disclosures.can_close_on(session, loan, day)
            price = disclosures.price_test(session, loan)
            if price is not None:
                out += price.blocks
            if self.registry.get("disclosures").texas_applies(session, loan) and location not in TEXAS_HOME_EQUITY_LOCATIONS:
                out.append("A Texas home equity loan must close at the office of a title company, an attorney or the lender")
        return out

    def schedule(self, session: Session, loan, *, day: date, location: str, actor: str,
                 now: datetime | None = None) -> Closing:
        c = self._open(session, loan)
        if location not in LOCATIONS:
            raise ValueError(f"location must be one of {', '.join(LOCATIONS)}")
        problems = self.date_problems(session, loan, day, location)
        if problems:
            raise ValueError("Cannot close that day: " + "; ".join(problems))
        now = now or utcnow()
        c.scheduled_for, c.location, c.status, c.updated_at = day, location, "scheduled", now
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="closing_scheduled", after={"day": day.isoformat(), "location": location})
        self.emit(session, "closing.scheduled", {"loan_file_id": loan.id, "day": day.isoformat(), "location": location},
                  loan.company_id)
        return c

    def open_items(self, session: Session, loan_id: int) -> list[ClosingItem]:
        return [i for i in self.items(session, loan_id) if i.status == "open"]

    def rescission_applies(self, session: Session, loan) -> bool:
        """A consumer loan secured by the borrower's home, other than a purchase (12 CFR 1026.23)."""
        if loan.section != "consumer" or loan.purpose == "purchase":
            return False
        return any(p.occupancy == "primary" for p in self.registry.get("intake").properties(session, loan))

    def close(self, session: Session, loan, *, closed_on: date, actor: str, now: datetime | None = None) -> Closing:
        c = self._open(session, loan)
        if c.status != "scheduled":
            raise ValueError("schedule the closing first")
        missing = [i.label for i in self.open_items(session, loan.id)]
        if missing:
            raise ValueError("Open closing items: " + "; ".join(missing))
        problems = self.date_problems(session, loan, closed_on, c.location)
        if problems:
            raise ValueError("Cannot close that day: " + "; ".join(problems))
        now = now or utcnow()
        c.status, c.closed_on, c.updated_at = "closed", closed_on, now
        c.rescission_ends = add_specific(closed_on, RESCISSION_DAYS) if self.rescission_applies(session, loan) else None
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="closed", after={"closed_on": closed_on.isoformat(),
                                      "rescission_ends": c.rescission_ends.isoformat() if c.rescission_ends else None})
        self.emit(session, "loan.closed", {
            "loan_file_id": loan.id, "closed_on": closed_on.isoformat(), "lender_id": c.lender_id,
            "cash_to_close_cents": c.cash_to_close_cents,
            # Funds may not be disbursed until the day after the right to cancel ends.
            "disburse_on_or_after": (c.rescission_ends + timedelta(days=1)).isoformat() if c.rescission_ends
            else closed_on.isoformat()}, loan.company_id)
        return c

    def cancel(self, session: Session, loan, *, actor: str, reason: str, now: datetime | None = None) -> Closing:
        c = self._open(session, loan)
        if not reason.strip():
            raise ValueError("say why the closing is cancelled")
        c.status, c.note, c.updated_at = "cancelled", reason.strip()[:500], now or utcnow()
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="closing_cancelled", after={"reason": reason.strip()[:200]})
        return c

    def record_recording(self, session: Session, loan, *, recorded_on: date, instrument_number: str, actor: str) -> Closing:
        c = self.get(session, loan.id)
        if c is None or c.status != "closed":
            raise ValueError("only a closed loan is recorded")
        if not instrument_number.strip():
            raise ValueError("the county's instrument number is required")
        c.recorded_on, c.instrument_number = recorded_on, instrument_number.strip()[:60]
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="recorded", after={"recorded_on": recorded_on.isoformat()})
        return c

    # -- reacting to the disclosure clock ----------------------------------------------------
    def on_clock(self, session: Session, event) -> None:
        """A new earliest closing date: a closing already scheduled earlier is taken off the calendar."""
        from tmap.pods.intake.pod import LoanFile
        loan = session.get(LoanFile, event.payload["loan_file_id"])
        c = self.get(session, loan.id) if loan else None
        if c is None or c.status != "scheduled" or c.scheduled_for is None:
            return
        problems = self.date_problems(session, loan, c.scheduled_for, c.location)
        if problems:
            c.status = "preparing"
            audit(session, company_id=loan.company_id, actor="closing", entity="loan_file", entity_id=loan.id,
                  action="closing_unscheduled", after={"was": c.scheduled_for.isoformat()})
            session.add(Task(company_id=loan.company_id, pod=self.name, kind="reschedule_closing",
                             title=f"Reschedule the closing of {c.scheduled_for}: " + "; ".join(problems)[:240],
                             entity="loan_file", entity_id=str(loan.id), due_at=utcnow()))

    # -- self-checks -------------------------------------------------------------------------
    def _task_done(self, session: Session, loan_id: int, kind: str, now: datetime) -> None:
        for t in session.scalars(select(Task).where(Task.kind == kind, Task.entity == "loan_file",
                                                    Task.entity_id == str(loan_id), Task.done_at.is_(None))):
            t.done_at = now

    def _urgent(self, session: Session, now: datetime) -> list[tuple[Closing, ClosingItem]]:
        soon = now.date() + timedelta(days=URGENT_DAYS)
        out = []
        for c in session.scalars(select(Closing).where(Closing.status == "scheduled", Closing.scheduled_for <= soon)):
            out += [(c, i) for i in self.open_items(session, c.loan_file_id)]
        return out

    def _unrecorded(self, session: Session, now: datetime) -> list[Closing]:
        cutoff = now.date() - timedelta(days=RECORDING_DUE_DAYS)
        return session.scalars(select(Closing).where(Closing.status == "closed", Closing.recorded_on.is_(None),
                                                     Closing.closed_on <= cutoff)).all()

    def checks(self) -> list[Check]:
        def urgent(session, now):
            n = len(self._urgent(session, now))
            return CheckResult(n == 0, f"{n} open item(s) on closings within {URGENT_DAYS} days")

        def urgent_tasks(session, now):
            for c, item in self._urgent(session, now):
                kind = f"closing_item:{item.code}"
                exists = session.scalar(select(Task).where(Task.kind == kind, Task.entity_id == str(c.loan_file_id),
                                                           Task.done_at.is_(None)))
                if exists is None:
                    session.add(Task(company_id=c.company_id, pod=self.name, kind=kind,
                                     title=f"Closing {c.scheduled_for}: {item.label}", entity="loan_file",
                                     entity_id=str(c.loan_file_id), due_at=now))

        def recorded(session, now):
            n = len(self._unrecorded(session, now))
            return CheckResult(n == 0, f"{n} loan(s) closed over {RECORDING_DUE_DAYS} days ago without a recording")

        def recording_tasks(session, now):
            for c in self._unrecorded(session, now):
                exists = session.scalar(select(Task).where(Task.kind == "recording_follow_up",
                                                           Task.entity_id == str(c.loan_file_id), Task.done_at.is_(None)))
                if exists is None:
                    session.add(Task(company_id=c.company_id, pod=self.name, kind="recording_follow_up",
                                     title="Ask the title company for the recorded deed of trust", entity="loan_file",
                                     entity_id=str(c.loan_file_id), due_at=now))

        return [Check("closing_items_ready", urgent, remedy=urgent_tasks,
                      description="Closings inside three days have no open item without a task"),
                Check("recordings_followed_up", recorded, remedy=recording_tasks,
                      description="Every closed loan is recorded within 30 days, or followed up")]

    def optimize(self, session: Session, now: datetime) -> list[dict]:
        since = (now - timedelta(days=28)).date()
        rows = session.scalars(select(Closing).where(Closing.status == "closed", Closing.closed_on >= since)).all()
        days = [(c.closed_on - c.ctc_at.date()).days for c in rows if c.ctc_at and c.closed_on]
        return [{"kind": "closing_speed", "window_days": 28, "closed": len(rows),
                 "avg_days_ctc_to_close": round(sum(days) / len(days), 1) if days else None,
                 "unrecorded": len(self._unrecorded(session, now))}]
