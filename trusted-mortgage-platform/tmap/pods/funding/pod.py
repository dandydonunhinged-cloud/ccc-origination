"""Funding and loan sale: from a closed loan to money disbursed, and for loans closed in our own name, to the
sale to the investor that pays the warehouse line back.

Three channels:
  brokered      the lender closes and funds in its own name; we record its funding confirmation.
  table_funded  the loan closes in our name with the lender's money at the table; we record the funding.
  own_name      we fund from the warehouse line, then sell the loan to an investor under a commitment.

Nothing here moves money. Each step records what a person did, and refuses to record a step the law or the
facts do not allow: disbursing before the right to cancel ends, wiring to unverified instructions, funding an
own-name loan with no investor commitment, or drawing past the line's limit. A purchase advice that does not
match its commitment is held for a person, never accepted silently.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Task, audit
from tmap.kernel.pod import Check, CheckResult, Pod

CHANNELS = ("brokered", "table_funded", "own_name")
COMMITMENT_TYPES = ("best_efforts", "mandatory")
PRICE_TOLERANCE_PCT = Decimal("0.001")   # purchase price may differ from the commitment by rounding only
EXPIRY_WARNING_DAYS = 5
DAYS_IN_YEAR = 360                        # warehouse interest is quoted actual/360


def as_decimal(value: Any, what: str = "the figure") -> Decimal:
    try:
        d = Decimal(str(value).strip().rstrip("%"))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{what} is not a number") from None
    if not d.is_finite():
        raise ValueError(f"{what} is not a number")
    return d


def pct(value: Any) -> Decimal:
    d = as_decimal(value, "the price")
    if not (Decimal("0") < d < Decimal("200")):
        raise ValueError("a price is a percentage of the loan amount, such as 101.25")
    return d


def of(amount_cents: int, price: Decimal) -> int:
    return int((Decimal(amount_cents) * price / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


class Funding(Base):
    __tablename__ = "funding_loans"
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    status: Mapped[str] = mapped_column(String(12), default="awaiting", index=True)
    # awaiting | funded | sold | rescinded | cancelled
    channel: Mapped[str] = mapped_column(String(14))
    lender_id: Mapped[int | None] = mapped_column(Integer)
    amount_cents: Mapped[int | None] = mapped_column(Integer)
    rate_pct: Mapped[str | None] = mapped_column(String(10))
    closed_on: Mapped[date] = mapped_column()
    disburse_on_or_after: Mapped[date] = mapped_column()
    funded_on: Mapped[date | None] = mapped_column()
    funded_by: Mapped[str | None] = mapped_column(String(320))
    confirmation: Mapped[str | None] = mapped_column(String(120))   # lender's funding number or wire reference
    note: Mapped[str | None] = mapped_column(String(500))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class WarehouseLine(Base):
    __tablename__ = "funding_warehouse_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    limit_cents: Mapped[int] = mapped_column(Integer)
    advance_rate_pct: Mapped[str] = mapped_column(String(10))   # share of the loan the bank advances, e.g. 98
    rate_pct: Mapped[str] = mapped_column(String(10))           # annual interest on advances
    dwell_limit_days: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Advance(Base):
    __tablename__ = "funding_advances"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    line_id: Mapped[int] = mapped_column(ForeignKey("funding_warehouse_lines.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    amount_cents: Mapped[int] = mapped_column(Integer)
    equity_cents: Mapped[int] = mapped_column(Integer)          # our own money in the loan (the haircut)
    advanced_on: Mapped[date] = mapped_column()
    paid_off_on: Mapped[date | None] = mapped_column()
    payoff_cents: Mapped[int | None] = mapped_column(Integer)
    interest_cents: Mapped[int | None] = mapped_column(Integer)


class Commitment(Base):
    __tablename__ = "funding_commitments"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    investor_id: Mapped[int] = mapped_column(Integer)
    number: Mapped[str] = mapped_column(String(60))
    kind: Mapped[str] = mapped_column(String(12))
    amount_cents: Mapped[int] = mapped_column(Integer)
    rate_pct: Mapped[str] = mapped_column(String(10))
    price_pct: Mapped[str] = mapped_column(String(12))
    expires_on: Mapped[date] = mapped_column()
    status: Mapped[str] = mapped_column(String(10), default="open")   # open | filled | expired | cancelled
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class PurchaseAdvice(Base):
    __tablename__ = "funding_purchase_advices"
    id: Mapped[int] = mapped_column(primary_key=True)
    commitment_id: Mapped[int] = mapped_column(ForeignKey("funding_commitments.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    upb_cents: Mapped[int] = mapped_column(Integer)
    price_pct: Mapped[str] = mapped_column(String(12))
    rate_pct: Mapped[str] = mapped_column(String(10))
    fees_cents: Mapped[int] = mapped_column(Integer, default=0)
    interest_cents: Mapped[int] = mapped_column(Integer, default=0)   # accrued interest the investor pays us
    proceeds_cents: Mapped[int] = mapped_column(Integer)
    expected_proceeds_cents: Mapped[int] = mapped_column(Integer)
    differences: Mapped[Any] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(10))   # matched | mismatch | accepted | settled
    received_on: Mapped[date] = mapped_column()
    resolved_by: Mapped[str | None] = mapped_column(String(320))
    resolution: Mapped[str | None] = mapped_column(String(500))


class FundingPod(Pod):
    name = "funding"
    emits = frozenset({"loan.funded", "loan.sold"})

    def consumes(self):
        return {"loan.closed": self.on_closed}

    # -- intake of a closed loan -------------------------------------------------------------
    def get(self, session: Session, loan_id: int) -> Funding | None:
        return session.get(Funding, loan_id)

    def _terms(self, session: Session, loan) -> tuple[int | None, str | None]:
        from tmap.pods.submission.pod import Submission
        sub = session.scalar(select(Submission).where(Submission.loan_file_id == loan.id,
                                                      Submission.status == "clear_to_close")
                             .order_by(Submission.id.desc()))
        terms = (sub.approved_terms or {}) if sub else {}
        amount = terms.get("amount_cents") or loan.requested_amount_cents
        rate = terms.get("rate_pct")
        return (int(amount) if amount else None), (str(rate) if rate is not None else None)

    def default_channel(self, session: Session, lender_id: int | None) -> str:
        """A lender we only sell to as a correspondent means an own-name closing; otherwise brokered."""
        from tmap.pods.lenders.pod import Lender
        lender = session.get(Lender, lender_id) if lender_id else None
        if lender is not None and "correspondent" in (lender.channels or []) and "broker" not in (lender.channels or []):
            return "own_name"
        return "brokered"

    def on_closed(self, session: Session, event) -> None:
        from tmap.pods.intake.pod import LoanFile
        p = event.payload
        loan = session.get(LoanFile, p["loan_file_id"])
        if loan is None or self.get(session, loan.id) is not None:
            return
        amount, rate = self._terms(session, loan)
        f = Funding(loan_file_id=loan.id, company_id=loan.company_id, lender_id=p.get("lender_id"),
                    channel=self.default_channel(session, p.get("lender_id")), amount_cents=amount, rate_pct=rate,
                    closed_on=date.fromisoformat(p["closed_on"]),
                    disburse_on_or_after=date.fromisoformat(p.get("disburse_on_or_after") or p["closed_on"]),
                    updated_at=utcnow())
        session.add(f)
        session.flush()
        audit(session, company_id=loan.company_id, actor="funding", entity="loan_file", entity_id=loan.id,
              action="funding_opened", after={"channel": f.channel,
                                              "disburse_on_or_after": f.disburse_on_or_after.isoformat()})

    def _awaiting(self, session: Session, loan) -> Funding:
        f = self.get(session, loan.id)
        if f is None:
            raise ValueError("the loan has not closed")
        if f.status != "awaiting":
            raise ValueError(f"the loan is already {f.status}")
        return f

    def set_channel(self, session: Session, loan, *, channel: str, actor: str) -> Funding:
        if channel not in CHANNELS:
            raise ValueError(f"channel must be one of {', '.join(CHANNELS)}")
        f = self._awaiting(session, loan)
        before, f.channel, f.updated_at = f.channel, channel, utcnow()
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="funding_channel", after={"from": before, "to": channel})
        return f

    def set_amount(self, session: Session, loan, *, amount, actor: str) -> Funding:
        from tmap.pods.intake.pod import cents
        f = self._awaiting(session, loan)
        f.amount_cents = cents(amount)
        if not f.amount_cents or f.amount_cents <= 0:
            raise ValueError("the loan amount must be more than zero")
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="funding_amount", after={"amount_cents": f.amount_cents})
        return f

    # -- warehouse lines ---------------------------------------------------------------------
    def add_line(self, session: Session, company_id: int, *, name: str, limit, advance_rate_pct, rate_pct,
                 dwell_limit_days: int, actor: str) -> WarehouseLine:
        from tmap.pods.intake.pod import cents
        adv = pct(advance_rate_pct)
        if adv > 100:
            raise ValueError("a warehouse bank advances at most 100% of the loan")
        try:
            dwell_limit_days = int(dwell_limit_days)
        except (TypeError, ValueError):
            raise ValueError("the dwell limit is a whole number of days") from None
        rate = as_decimal(rate_pct, "the line's interest rate")
        if not (Decimal(0) <= rate < Decimal(50)):
            raise ValueError("the line's interest rate is between 0 and 50")
        if not (1 <= dwell_limit_days <= 365):
            raise ValueError("the dwell limit is between 1 and 365 days")
        line = WarehouseLine(company_id=company_id, name=name.strip()[:120], limit_cents=cents(limit),
                             advance_rate_pct=str(adv), rate_pct=str(rate),
                             dwell_limit_days=int(dwell_limit_days))
        if not line.limit_cents or line.limit_cents <= 0:
            raise ValueError("the line limit must be more than zero")
        session.add(line)
        session.flush()
        audit(session, company_id=company_id, actor=actor, entity="warehouse_line", entity_id=line.id,
              action="line_added", after={"name": line.name, "limit_cents": line.limit_cents})
        return line

    def outstanding(self, session: Session, line_id: int) -> int:
        return sum(a.amount_cents for a in session.scalars(
            select(Advance).where(Advance.line_id == line_id, Advance.paid_off_on.is_(None))))

    def available(self, session: Session, line: WarehouseLine) -> int:
        return line.limit_cents - self.outstanding(session, line.id)

    def advance_for(self, session: Session, loan_id: int) -> Advance | None:
        return session.scalar(select(Advance).where(Advance.loan_file_id == loan_id).order_by(Advance.id.desc()))

    # -- commitments -------------------------------------------------------------------------
    def add_commitment(self, session: Session, loan, *, investor_id: int, number: str, kind: str, amount, rate_pct,
                       price_pct, expires_on: date, actor: str, now: datetime | None = None) -> Commitment:
        from tmap.pods.intake.pod import cents
        from tmap.pods.lenders.pod import Lender
        if kind not in COMMITMENT_TYPES:
            raise ValueError(f"a commitment is {' or '.join(COMMITMENT_TYPES)}")
        investor = session.get(Lender, investor_id)
        if investor is None or investor.company_id != loan.company_id:
            raise ValueError("unknown investor")
        if "correspondent" not in (investor.channels or []):
            raise ValueError(f"{investor.name} is not set up to buy loans from us (no correspondent channel)")
        if not number.strip():
            raise ValueError("the investor's commitment number is required")
        now = now or utcnow()
        if expires_on <= now.date():
            raise ValueError("the commitment has already expired")
        for c in self.commitments(session, loan.id):
            if c.status == "open":
                raise ValueError(f"commitment {c.number} is still open; cancel it first")
        c = Commitment(company_id=loan.company_id, loan_file_id=loan.id, investor_id=investor.id,
                       number=number.strip()[:60], kind=kind, amount_cents=cents(amount),
                       rate_pct=str(as_decimal(rate_pct, "the rate")), price_pct=str(pct(price_pct)), expires_on=expires_on,
                       created_by=actor[:320], created_at=now)
        session.add(c)
        session.flush()
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="commitment_added", after={"number": c.number, "investor_id": investor.id, "kind": kind,
                                                "price_pct": c.price_pct, "expires_on": expires_on.isoformat()})
        return c

    def commitments(self, session: Session, loan_id: int) -> list[Commitment]:
        return session.scalars(select(Commitment).where(Commitment.loan_file_id == loan_id)
                               .order_by(Commitment.id)).all()

    def open_commitment(self, session: Session, loan_id: int, today: date) -> Commitment | None:
        return next((c for c in self.commitments(session, loan_id)
                     if c.status == "open" and c.expires_on >= today), None)

    def cancel_commitment(self, session: Session, commitment: Commitment, *, actor: str, reason: str) -> Commitment:
        if commitment.status != "open":
            raise ValueError(f"the commitment is {commitment.status}")
        if not reason.strip():
            raise ValueError("say why; a mandatory commitment cancelled may cost a pair-off fee")
        commitment.status = "cancelled"
        audit(session, company_id=commitment.company_id, actor=actor, entity="loan_file",
              entity_id=commitment.loan_file_id, action="commitment_cancelled",
              after={"number": commitment.number, "kind": commitment.kind, "reason": reason.strip()[:200]})
        return commitment

    # -- funding -----------------------------------------------------------------------------
    def funding_problems(self, session: Session, loan, *, on: date, line_id: int | None = None,
                         routing: str | None = None, account: str | None = None) -> list[str]:
        """Everything that stops this loan being funded on that day. Empty means it may be recorded."""
        f = self.get(session, loan.id)
        if f is None:
            return ["The loan has not closed"]
        out = []
        if on < f.disburse_on_or_after:
            out.append(f"The right to cancel has not ended: funds may go out on or after {f.disburse_on_or_after}")
        if on < f.closed_on:
            out.append("A loan cannot fund before it closes")
        if not f.amount_cents:
            out.append("The loan amount is not known")
        if f.channel == "own_name":
            c = self.open_commitment(session, loan.id, on)
            if c is None:
                out.append("An own-name loan needs an open investor commitment before it funds")
            elif f.amount_cents and f.amount_cents > c.amount_cents:
                out.append("The loan amount is more than the investor committed to buy")
            elif f.rate_pct and Decimal(f.rate_pct) != Decimal(c.rate_pct):
                out.append(f"The note rate {f.rate_pct}% differs from the committed rate {c.rate_pct}%")
            line = session.get(WarehouseLine, line_id) if line_id else None
            if line is None or line.company_id != loan.company_id or not line.active:
                out.append("Choose an active warehouse line")
            elif f.amount_cents:
                need = of(f.amount_cents, Decimal(line.advance_rate_pct))
                if need > self.available(session, line):
                    out.append(f"The advance of ${need / 100:,.2f} is more than the ${self.available(session, line) / 100:,.2f} "
                               f"left on {line.name}")
        if f.channel in ("own_name", "table_funded"):
            # We send the money: it goes only to the wire details verified at closing.
            if not (routing and account):
                out.append("Enter the wire details being sent to, so they can be checked against the verified ones")
            elif not self.registry.get("closing").check_wire(session, loan, routing=routing, account=account):
                out.append("DO NOT SEND: these wire details are not the ones verified with the settlement agent")
        return out

    def fund(self, session: Session, loan, *, funded_on: date, actor: str, confirmation: str = "",
             line_id: int | None = None, routing: str | None = None, account: str | None = None,
             now: datetime | None = None) -> Funding:
        f = self._awaiting(session, loan)
        if f.channel == "brokered" and not confirmation.strip():
            raise ValueError("enter the lender's funding confirmation")
        problems = self.funding_problems(session, loan, on=funded_on, line_id=line_id, routing=routing, account=account)
        if problems:
            raise ValueError("Cannot fund: " + "; ".join(problems))
        now = now or utcnow()
        if f.channel == "own_name":
            line = session.get(WarehouseLine, line_id)
            amount = of(f.amount_cents, Decimal(line.advance_rate_pct))
            session.add(Advance(company_id=loan.company_id, line_id=line.id, loan_file_id=loan.id,
                                amount_cents=amount, equity_cents=f.amount_cents - amount, advanced_on=funded_on))
        f.status, f.funded_on, f.funded_by, f.updated_at = "funded", funded_on, actor[:320], now
        f.confirmation = confirmation.strip()[:120] or None
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="funded", after={"channel": f.channel, "funded_on": funded_on.isoformat(),
                                      "amount_cents": f.amount_cents})
        self.emit(session, "loan.funded", {"loan_file_id": loan.id, "channel": f.channel, "lender_id": f.lender_id,
                                           "amount_cents": f.amount_cents, "funded_on": funded_on.isoformat()},
                  loan.company_id)
        return f

    def rescind(self, session: Session, loan, *, actor: str, note: str, now: datetime | None = None) -> Funding:
        """The borrower cancelled within the rescission period: nothing funds, and the lender must be told."""
        f = self._awaiting(session, loan)
        if f.disburse_on_or_after <= f.closed_on:
            raise ValueError("this loan has no right to cancel")
        if not note.strip():
            raise ValueError("record how and when the borrower's notice of cancellation arrived")
        now = now or utcnow()
        f.status, f.note, f.updated_at = "rescinded", note.strip()[:500], now
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="rescinded", after={"note": note.strip()[:200]})
        session.add(Task(company_id=loan.company_id, pod=self.name, kind="rescission",
                         title="Borrower cancelled: tell the lender and title, and return any fees within 20 days",
                         entity="loan_file", entity_id=str(loan.id), due_at=now))
        return f

    # -- sale --------------------------------------------------------------------------------
    def expected_proceeds(self, commitment: Commitment, upb_cents: int, fees_cents: int, interest_cents: int) -> int:
        return of(upb_cents, Decimal(commitment.price_pct)) - fees_cents + interest_cents

    def record_purchase_advice(self, session: Session, loan, *, upb, price_pct, rate_pct, fees=0, interest=0,
                               proceeds, received_on: date, actor: str, now: datetime | None = None) -> PurchaseAdvice:
        """The investor's statement of what it is paying. Compared line by line with the commitment."""
        from tmap.pods.intake.pod import cents
        f = self.get(session, loan.id)
        if f is None or f.status != "funded" or f.channel != "own_name":
            raise ValueError("only a funded own-name loan is sold")
        c = next((c for c in reversed(self.commitments(session, loan.id)) if c.status == "open"), None)
        if c is None:
            raise ValueError("there is no open commitment for this loan")
        upb_c, fees_c, int_c, proc_c = cents(upb), cents(fees) or 0, cents(interest) or 0, cents(proceeds)
        price, rate = pct(price_pct), as_decimal(rate_pct, "the rate")
        expected = self.expected_proceeds(c, upb_c, fees_c, int_c)
        diffs = []
        if upb_c != f.amount_cents:
            diffs.append(f"Loan balance ${upb_c / 100:,.2f} differs from the funded ${f.amount_cents / 100:,.2f}")
        if abs(price - Decimal(c.price_pct)) > PRICE_TOLERANCE_PCT:
            diffs.append(f"Price {price} differs from the committed {c.price_pct}")
        if rate != Decimal(c.rate_pct):
            diffs.append(f"Rate {rate}% differs from the committed {c.rate_pct}%")
        if received_on > c.expires_on:
            diffs.append(f"Purchased after the commitment expired on {c.expires_on}")
        if abs(proc_c - expected) > 100:   # more than a dollar from the commitment's figures
            diffs.append(f"Proceeds ${proc_c / 100:,.2f} differ from the expected ${expected / 100:,.2f}")
        pa = PurchaseAdvice(commitment_id=c.id, loan_file_id=loan.id, upb_cents=upb_c, price_pct=str(price),
                            rate_pct=str(rate), fees_cents=fees_c, interest_cents=int_c, proceeds_cents=proc_c,
                            expected_proceeds_cents=expected, differences=diffs,
                            status="mismatch" if diffs else "matched", received_on=received_on)
        session.add(pa)
        session.flush()
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="purchase_advice", after={"status": pa.status, "differences": len(diffs)})
        if diffs:
            session.add(Task(company_id=loan.company_id, pod=self.name, kind="purchase_advice_mismatch",
                             title="Purchase advice does not match the commitment: " + "; ".join(diffs)[:220],
                             entity="loan_file", entity_id=str(loan.id), due_at=now or utcnow()))
        return pa

    def accept_advice(self, session: Session, pa: PurchaseAdvice, *, actor: str, reason: str) -> PurchaseAdvice:
        """A person accepts a mismatched advice, saying why (for example a price adjustment the investor documented)."""
        if pa.status != "mismatch":
            raise ValueError("only a mismatched advice needs accepting")
        if len(reason.strip()) < 10:
            raise ValueError("say why the difference is accepted")
        pa.status, pa.resolved_by, pa.resolution = "accepted", actor[:320], reason.strip()[:500]
        c = session.get(Commitment, pa.commitment_id)
        audit(session, company_id=c.company_id, actor=actor, entity="loan_file", entity_id=pa.loan_file_id,
              action="purchase_advice_accepted", after={"reason": reason.strip()[:200]})
        for t in session.scalars(select(Task).where(Task.kind == "purchase_advice_mismatch",
                                                    Task.entity_id == str(pa.loan_file_id), Task.done_at.is_(None))):
            t.done_at = utcnow()
        return pa

    def settle_sale(self, session: Session, loan, *, settled_on: date, received_cents, actor: str,
                    now: datetime | None = None) -> Funding:
        """The investor's money arrived. It pays off the warehouse advance; what is left is ours."""
        from tmap.pods.intake.pod import cents
        f = self.get(session, loan.id)
        if f is None or f.status != "funded" or f.channel != "own_name":
            raise ValueError("only a funded own-name loan is sold")
        pa = session.scalar(select(PurchaseAdvice).where(PurchaseAdvice.loan_file_id == loan.id,
                                                         PurchaseAdvice.status.in_(("matched", "accepted")))
                            .order_by(PurchaseAdvice.id.desc()))
        if pa is None:
            raise ValueError("record a matching or accepted purchase advice first")
        received = cents(received_cents)
        if received != pa.proceeds_cents:
            raise ValueError(f"the ${received / 100:,.2f} received is not the ${pa.proceeds_cents / 100:,.2f} "
                             "on the purchase advice")
        adv = self.advance_for(session, loan.id)
        line = session.get(WarehouseLine, adv.line_id)
        days = max((settled_on - adv.advanced_on).days, 1)
        interest = int((Decimal(adv.amount_cents) * Decimal(line.rate_pct) / 100 * days / DAYS_IN_YEAR)
                       .quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        adv.paid_off_on, adv.interest_cents, adv.payoff_cents = settled_on, interest, adv.amount_cents + interest
        pa.status = "settled"
        c = session.get(Commitment, pa.commitment_id)
        c.status = "filled"
        now = now or utcnow()
        f.status, f.updated_at = "sold", now
        net = received - adv.payoff_cents
        gain = received - pa.interest_cents - f.amount_cents - interest
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="sold", after={"investor_id": c.investor_id, "proceeds_cents": received,
                                    "warehouse_payoff_cents": adv.payoff_cents, "net_cents": net})
        self.emit(session, "loan.sold", {
            "loan_file_id": loan.id, "investor_id": c.investor_id, "sold_on": settled_on.isoformat(),
            "upb_cents": pa.upb_cents, "price_pct": pa.price_pct, "proceeds_cents": received,
            "warehouse_payoff_cents": adv.payoff_cents, "warehouse_interest_cents": interest,
            "net_to_company_cents": net, "gain_on_sale_cents": gain}, loan.company_id)
        return f

    # -- self-checks -------------------------------------------------------------------------
    def _over_dwell(self, session: Session, today: date) -> list[tuple[Advance, WarehouseLine]]:
        out = []
        for a in session.scalars(select(Advance).where(Advance.paid_off_on.is_(None))):
            line = session.get(WarehouseLine, a.line_id)
            if (today - a.advanced_on).days > line.dwell_limit_days:
                out.append((a, line))
        return out

    def _expiring(self, session: Session, today: date) -> list[Commitment]:
        soon = today + timedelta(days=EXPIRY_WARNING_DAYS)
        rows = session.scalars(select(Commitment).where(Commitment.status == "open", Commitment.expires_on <= soon)).all()
        return [c for c in rows if (self.get(session, c.loan_file_id) is None
                                    or self.get(session, c.loan_file_id).status in ("awaiting", "funded"))]

    def _mismatched(self, session: Session) -> list[PurchaseAdvice]:
        return session.scalars(select(PurchaseAdvice).where(PurchaseAdvice.status == "mismatch")).all()

    def _task(self, session: Session, company_id: int, loan_id: int, kind: str, title: str, now: datetime) -> None:
        if session.scalar(select(Task).where(Task.kind == kind, Task.entity_id == str(loan_id),
                                             Task.done_at.is_(None))) is None:
            session.add(Task(company_id=company_id, pod=self.name, kind=kind, title=title[:300], entity="loan_file",
                             entity_id=str(loan_id), due_at=now))

    def checks(self) -> list[Check]:
        def dwell(session, now):
            n = len(self._over_dwell(session, now.date()))
            return CheckResult(n == 0, f"{n} warehouse advance(s) past their dwell limit")

        def dwell_tasks(session, now):
            for a, line in self._over_dwell(session, now.date()):
                self._task(session, a.company_id, a.loan_file_id, "warehouse_dwell",
                           f"Loan on {line.name} for {(now.date() - a.advanced_on).days} days (limit "
                           f"{line.dwell_limit_days}): push the investor to purchase or arrange a curtailment", now)

        def advice(session, now):
            n = len(self._mismatched(session))
            return CheckResult(n == 0, f"{n} purchase advice(s) that do not match the commitment")

        def advice_tasks(session, now):
            for pa in self._mismatched(session):
                c = session.get(Commitment, pa.commitment_id)
                self._task(session, c.company_id, pa.loan_file_id, "purchase_advice_mismatch",
                           "Purchase advice does not match the commitment: " + "; ".join(pa.differences)[:220], now)

        def expiring(session, now):
            n = len(self._expiring(session, now.date()))
            return CheckResult(n == 0, f"{n} commitment(s) expiring within {EXPIRY_WARNING_DAYS} days before the sale")

        def expiring_tasks(session, now):
            for c in self._expiring(session, now.date()):
                self._task(session, c.company_id, c.loan_file_id, "commitment_expiring",
                           f"Commitment {c.number} expires {c.expires_on}: deliver the loan or ask for an extension", now)

        return [Check("warehouse_dwell", dwell, remedy=dwell_tasks,
                      description="No warehouse advance is past its line's dwell limit without a task"),
                Check("purchase_advice_matches", advice, remedy=advice_tasks,
                      description="Every purchase advice matches its commitment, or a person is resolving it"),
                Check("commitments_current", expiring, remedy=expiring_tasks,
                      description="No commitment runs out before its loan is sold without a task")]

    def optimize(self, session: Session, now: datetime) -> list[dict]:
        since = now.date() - timedelta(days=28)
        paid = session.scalars(select(Advance).where(Advance.paid_off_on >= since)).all()
        dwell = [(a.paid_off_on - a.advanced_on).days for a in paid]
        lines = []
        for line in session.scalars(select(WarehouseLine).where(WarehouseLine.active.is_(True))):
            used = self.outstanding(session, line.id)
            lines.append({"line": line.name, "outstanding_cents": used,
                          "used_pct": round(100 * used / line.limit_cents, 1) if line.limit_cents else None})
        funded = session.scalars(select(Funding).where(Funding.funded_on >= since)).all()
        lag = [(f.funded_on - f.closed_on).days for f in funded]
        return [{"kind": "warehouse_dwell", "window_days": 28, "paid_off": len(paid),
                 "avg_dwell_days": round(sum(dwell) / len(dwell), 1) if dwell else None,
                 "over_limit": len(self._over_dwell(session, now.date())), "lines": lines},
                {"kind": "funding_speed", "window_days": 28, "funded": len(funded),
                 "avg_days_close_to_fund": round(sum(lag) / len(lag), 1) if lag else None}]
