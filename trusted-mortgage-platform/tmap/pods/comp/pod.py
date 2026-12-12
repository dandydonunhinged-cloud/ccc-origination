"""Compensation ledger: what each funded loan should pay us, what actually arrived, and whether they agree.

One account per funded loan. Lender-paid compensation (brokered and table-funded loans) is expected from the
lender's verified compensation schedule at the funded amount; for an own-name loan the expected revenue is the
gain on sale reported by funding. The ledger is append-only: payments, reversals and accepted differences are
entries, never edits, so the history of every dollar stays visible. A difference is never written off by the
system; a person accepts it with a reason.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import ForeignKey, Integer, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Task, audit
from tmap.kernel.pod import Check, CheckResult, Pod

UNPAID_DAYS = 30
TOLERANCE_CENTS = 100          # a dollar of rounding between lender and us
ENTRY_KINDS = ("payment", "reversal", "sale_settlement", "accepted_difference")


class CompAccount(Base):
    __tablename__ = "comp_accounts"
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    lender_id: Mapped[int | None] = mapped_column(Integer)
    channel: Mapped[str] = mapped_column(String(14))
    amount_cents: Mapped[int | None] = mapped_column(Integer)       # funded loan amount
    funded_on: Mapped[date] = mapped_column()
    expected_cents: Mapped[int | None] = mapped_column(Integer)
    expected_basis: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    # needs_expected | awaiting_sale | open | difference | reconciled
    reconciled_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class CompEntry(Base):
    __tablename__ = "comp_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("comp_accounts.loan_file_id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    amount_cents: Mapped[int] = mapped_column(Integer)
    on: Mapped[date] = mapped_column()
    reference: Mapped[str | None] = mapped_column(String(120))
    reverses_id: Mapped[int | None] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(String(500))
    by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class CompPod(Pod):
    name = "comp"
    emits = frozenset({"comp.reconciled"})

    def consumes(self):
        return {"loan.funded": self.on_funded, "loan.sold": self.on_sold}

    def get(self, session: Session, loan_id: int) -> CompAccount | None:
        return session.get(CompAccount, loan_id)

    def entries(self, session: Session, loan_id: int) -> list[CompEntry]:
        return session.scalars(select(CompEntry).where(CompEntry.loan_file_id == loan_id).order_by(CompEntry.id)).all()

    def received(self, session: Session, loan_id: int) -> int:
        return sum(e.amount_cents for e in self.entries(session, loan_id) if e.kind != "accepted_difference")

    # -- expected ----------------------------------------------------------------------------
    def lender_schedule(self, session: Session, lender_id: int | None, amount_cents: int | None,
                        now: datetime) -> tuple[int | None, str | None]:
        """Expected lender-paid compensation from the lender's verified, current schedule."""
        from tmap.pods.lenders.pod import Compensation, Lender, is_usable
        lender = session.get(Lender, lender_id) if lender_id else None
        if lender is None or not amount_cents:
            return None, None
        amount = self.registry.get("pricing")._compensation(session, lender.id, lender.channels, amount_cents, now,
                                                            Compensation, is_usable)
        if amount is None:
            return None, None
        row = max((c for c in session.scalars(select(Compensation).where(Compensation.lender_id == lender.id,
                                                                          Compensation.status == "verified"))
                   if is_usable(c, now) and c.effective_from <= now), key=lambda c: c.effective_from)
        return amount, f"{lender.name} schedule: {row.bps} bps of ${amount_cents / 100:,.2f}"

    def on_funded(self, session: Session, event) -> None:
        p = event.payload
        if self.get(session, p["loan_file_id"]) is not None:
            return
        funded_on = date.fromisoformat(p["funded_on"])
        acct = CompAccount(loan_file_id=p["loan_file_id"], company_id=event.company_id, lender_id=p.get("lender_id"),
                           channel=p["channel"], amount_cents=p.get("amount_cents"), funded_on=funded_on)
        if p["channel"] == "own_name":
            acct.status = "awaiting_sale"
        else:
            when = datetime.combine(funded_on, datetime.min.time()).replace(tzinfo=utcnow().tzinfo)
            acct.expected_cents, acct.expected_basis = self.lender_schedule(session, acct.lender_id,
                                                                            acct.amount_cents, when)
            acct.status = "open" if acct.expected_cents is not None else "needs_expected"
        session.add(acct)
        session.flush()
        if acct.status == "needs_expected":
            session.add(Task(company_id=acct.company_id, pod=self.name, kind="comp_expected",
                             title="No verified compensation schedule for this lender: enter the expected amount "
                                   "from the compensation agreement", entity="loan_file",
                             entity_id=str(acct.loan_file_id), due_at=utcnow()))
        audit(session, company_id=acct.company_id, actor="comp", entity="loan_file", entity_id=acct.loan_file_id,
              action="comp_opened", after={"channel": acct.channel, "expected_cents": acct.expected_cents})

    def on_sold(self, session: Session, event) -> None:
        p = event.payload
        acct = self.get(session, p["loan_file_id"])
        if acct is None or acct.status not in ("awaiting_sale",):
            return
        gain = int(p["gain_on_sale_cents"])
        acct.expected_cents = gain
        acct.expected_basis = (f"Gain on sale at {p['price_pct']}: proceeds less loan amount, investor fees "
                               "and warehouse interest")
        acct.status = "open"
        self._entry(session, acct, kind="sale_settlement", amount_cents=gain, on=date.fromisoformat(p["sold_on"]),
                    reference=f"investor {p['investor_id']}", by="funding", note=None)
        if gain < 0:
            session.add(Task(company_id=acct.company_id, pod=self.name, kind="loss_on_sale",
                             title=f"Loan sold at a loss of ${-gain / 100:,.2f}: review pricing and the lock",
                             entity="loan_file", entity_id=str(acct.loan_file_id), due_at=utcnow()))

    def set_expected(self, session: Session, acct: CompAccount, *, amount, basis: str, actor: str) -> CompAccount:
        from tmap.pods.intake.pod import cents
        if acct.status in ("reconciled", "awaiting_sale"):
            raise ValueError(f"the account is {acct.status.replace('_', ' ')}")
        if len(basis.strip()) < 10:
            raise ValueError("say where the figure comes from, such as the lender's compensation agreement")
        amount_c = cents(amount)
        if amount_c is None or amount_c < 0:
            raise ValueError("the expected amount must be zero or more")
        before = acct.expected_cents
        acct.expected_cents, acct.expected_basis = amount_c, basis.strip()[:300]
        audit(session, company_id=acct.company_id, actor=actor, entity="loan_file", entity_id=acct.loan_file_id,
              action="comp_expected", after={"from": before, "to": acct.expected_cents})
        self._close_tasks(session, acct.loan_file_id, "comp_expected")
        acct.status = "open"
        self._reconcile(session, acct, actor)
        return acct

    # -- entries -----------------------------------------------------------------------------
    def _entry(self, session: Session, acct: CompAccount, *, kind: str, amount_cents: int, on: date, by: str,
               reference: str | None = None, note: str | None = None, reverses_id: int | None = None) -> CompEntry:
        e = CompEntry(loan_file_id=acct.loan_file_id, kind=kind, amount_cents=amount_cents, on=on,
                      reference=(reference or "").strip()[:120] or None, note=(note or "").strip()[:500] or None,
                      reverses_id=reverses_id, by=by[:320], created_at=utcnow())
        session.add(e)
        session.flush()
        audit(session, company_id=acct.company_id, actor=by, entity="loan_file", entity_id=acct.loan_file_id,
              action=f"comp_{kind}", after={"amount_cents": amount_cents, "entry": e.id})
        self._reconcile(session, acct, by)
        return e

    def record_payment(self, session: Session, acct: CompAccount, *, amount, received_on: date, reference: str,
                       actor: str) -> CompEntry:
        from tmap.pods.intake.pod import cents
        if acct.status == "awaiting_sale":
            raise ValueError("an own-name loan is paid by its sale")
        amt = cents(amount)
        if not amt or amt <= 0:
            raise ValueError("a payment is more than zero; record a refund as a reversal")
        if not reference.strip():
            raise ValueError("enter the payment reference (check, wire or statement number)")
        return self._entry(session, acct, kind="payment", amount_cents=amt, on=received_on, by=actor,
                           reference=reference)

    def reverse(self, session: Session, entry: CompEntry, *, actor: str, reason: str, on: date) -> CompEntry:
        if entry.kind not in ("payment",):
            raise ValueError("only a payment is reversed")
        if any(e.reverses_id == entry.id for e in self.entries(session, entry.loan_file_id)):
            raise ValueError("this payment is already reversed")
        if len(reason.strip()) < 5:
            raise ValueError("say why the payment is reversed")
        acct = self.get(session, entry.loan_file_id)
        if acct.status == "reconciled":
            acct.status, acct.reconciled_at = "open", None
        return self._entry(session, acct, kind="reversal", amount_cents=-entry.amount_cents, on=on, by=actor,
                           note=reason, reverses_id=entry.id)

    def accept_difference(self, session: Session, acct: CompAccount, *, actor: str, reason: str,
                          on: date) -> CompEntry:
        if acct.status != "difference":
            raise ValueError("there is no difference to accept")
        if len(reason.strip()) < 10:
            raise ValueError("say why the difference is accepted")
        diff = acct.expected_cents - self.received(session, acct.loan_file_id)
        e = CompEntry(loan_file_id=acct.loan_file_id, kind="accepted_difference", amount_cents=diff, on=on,
                      note=reason.strip()[:500], by=actor[:320], created_at=utcnow())
        session.add(e)
        session.flush()
        audit(session, company_id=acct.company_id, actor=actor, entity="loan_file", entity_id=acct.loan_file_id,
              action="comp_accepted_difference", after={"difference_cents": diff})
        self._finish(session, acct, actor, difference_cents=diff)
        return e

    def _reconcile(self, session: Session, acct: CompAccount, actor: str) -> None:
        if acct.expected_cents is None or acct.status in ("awaiting_sale", "reconciled"):
            return
        got = self.received(session, acct.loan_file_id)
        if not any(e.kind != "accepted_difference" for e in self.entries(session, acct.loan_file_id)):
            acct.status = "open"
            return
        diff = got - acct.expected_cents
        if abs(diff) <= TOLERANCE_CENTS:
            self._finish(session, acct, actor, difference_cents=-diff)
        else:
            acct.status = "difference"
            self._task(session, acct, "comp_difference",
                       f"Compensation received ${got / 100:,.2f} differs from expected "
                       f"${acct.expected_cents / 100:,.2f}: ask the lender or accept the difference with a reason")

    def _finish(self, session: Session, acct: CompAccount, actor: str, *, difference_cents: int) -> None:
        now = utcnow()
        acct.status, acct.reconciled_at = "reconciled", now
        for kind in ("comp_difference", "comp_unpaid", "comp_expected"):
            self._close_tasks(session, acct.loan_file_id, kind)
        self.emit(session, "comp.reconciled", {
            "loan_file_id": acct.loan_file_id, "channel": acct.channel, "lender_id": acct.lender_id,
            "expected_cents": acct.expected_cents, "received_cents": self.received(session, acct.loan_file_id),
            "difference_cents": difference_cents}, acct.company_id)

    def _task(self, session: Session, acct: CompAccount, kind: str, title: str, now: datetime | None = None) -> None:
        if session.scalar(select(Task).where(Task.kind == kind, Task.entity_id == str(acct.loan_file_id),
                                             Task.done_at.is_(None))) is None:
            session.add(Task(company_id=acct.company_id, pod=self.name, kind=kind, title=title[:300],
                             entity="loan_file", entity_id=str(acct.loan_file_id), due_at=now or utcnow()))

    def _close_tasks(self, session: Session, loan_id: int, kind: str) -> None:
        for t in session.scalars(select(Task).where(Task.kind == kind, Task.entity_id == str(loan_id),
                                                    Task.done_at.is_(None))):
            t.done_at = utcnow()

    # -- self-checks -------------------------------------------------------------------------
    def _unpaid(self, session: Session, today: date) -> list[CompAccount]:
        cutoff = today - timedelta(days=UNPAID_DAYS)
        rows = session.scalars(select(CompAccount).where(CompAccount.status.in_(("open", "needs_expected")),
                                                         CompAccount.funded_on <= cutoff)).all()
        return [a for a in rows if not self.entries(session, a.loan_file_id)]

    def _differences(self, session: Session) -> list[CompAccount]:
        return session.scalars(select(CompAccount).where(CompAccount.status == "difference")).all()

    def checks(self) -> list[Check]:
        def unpaid(session, now):
            n = len(self._unpaid(session, now.date()))
            return CheckResult(n == 0, f"{n} funded loan(s) with no compensation after {UNPAID_DAYS} days")

        def unpaid_tasks(session, now):
            for a in self._unpaid(session, now.date()):
                self._task(session, a, "comp_unpaid", f"Funded {a.funded_on} and no compensation received: "
                           "ask the lender's accounting for the payment date", now)

        def differences(session, now):
            n = len(self._differences(session))
            return CheckResult(n == 0, f"{n} loan(s) where compensation received differs from expected")

        def difference_tasks(session, now):
            for a in self._differences(session):
                self._task(session, a, "comp_difference", "Compensation received differs from expected: ask the "
                           "lender or accept the difference with a reason", now)

        return [Check("comp_paid", unpaid, remedy=unpaid_tasks,
                      description="Every funded loan is paid within 30 days, or followed up"),
                Check("comp_matches", differences, remedy=difference_tasks,
                      description="Every difference between expected and received has a person on it")]

    def optimize(self, session: Session, now: datetime) -> list[dict]:
        from tmap.pods.lenders.pod import Lender
        since = now.date() - timedelta(days=28)
        rows = session.scalars(select(CompAccount).where(CompAccount.funded_on >= since)).all()
        groups: dict[tuple, dict] = {}
        for a in rows:
            lender = session.get(Lender, a.lender_id) if a.lender_id else None
            g = groups.setdefault((lender.name if lender else "unknown", a.channel),
                                  {"lender": lender.name if lender else "unknown", "channel": a.channel, "loans": 0,
                                   "expected_cents": 0, "received_cents": 0, "reconciled": 0})
            g["loans"] += 1
            g["expected_cents"] += a.expected_cents or 0
            g["received_cents"] += self.received(session, a.loan_file_id)
            g["reconciled"] += a.status == "reconciled"
        return [{"kind": "comp_by_lender_and_channel", "window_days": 28,
                 "groups": sorted(groups.values(), key=lambda g: -g["expected_cents"]),
                 "unpaid_over_30_days": len(self._unpaid(session, now.date())),
                 "open_differences": len(self._differences(session))}]
