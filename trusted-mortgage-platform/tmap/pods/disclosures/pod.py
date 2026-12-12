"""Consumer disclosures: Loan Estimate and Closing Disclosure timing, tolerances, Texas home equity.

The clock starts when a consumer file first has the six facts that make an application (intake stamps
it). From there this pod knows every deadline and waiting period, opens a task for each disclosure due,
records what was given (by the lender or by the company, from an approved template), compares fees for
tolerance, and answers one question for closing: the earliest day this loan may close, or why it cannot.

Dates are the company's local calendar dates (setting `timezone`, default America/Chicago). Where a rule
is unclear, the reading that waits longer or acts sooner is used. Figures are starting values for
attorney review.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Task, audit, get_setting
from tmap.kernel.pod import Check, CheckResult, Pod
from tmap.pods.disclosures import rules as R
from tmap.pods.disclosures.calendar import previous_general

KINDS = ("le", "revised_le", "cd", "revised_cd")
ISSUERS = ("lender", "company")
DEFAULT_TZ = "America/Chicago"


class Disclosure(Base):
    __tablename__ = "disclosures"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    kind: Mapped[str] = mapped_column(String(12))
    issued_by: Mapped[str] = mapped_column(String(10))          # lender | company
    lender_name: Mapped[str | None] = mapped_column(String(200))
    template_key: Mapped[str | None] = mapped_column(String(60))  # company-issued: the approved wording used
    template_version: Mapped[int | None] = mapped_column(Integer)
    method: Mapped[str] = mapped_column(String(10))
    sent_on: Mapped[date] = mapped_column()
    received_on: Mapped[date] = mapped_column()                # actual (in person, acknowledged) or presumed
    receipt_evidence: Mapped[str | None] = mapped_column(String(300))
    figures: Mapped[Any] = mapped_column(JSON, default=dict)   # apr, rate_pct, loan_amount_cents, product, ...
    fees: Mapped[Any] = mapped_column(JSON, default=list)      # [{name, amount_cents, bucket, tx_kind}]
    changed_circumstance_id: Mapped[int | None] = mapped_column(Integer)
    resets_baseline: Mapped[bool] = mapped_column(Boolean, default=False)
    late: Mapped[bool] = mapped_column(Boolean, default=False)
    new_wait_reasons: Mapped[Any] = mapped_column(JSON, default=list)
    recorded_by: Mapped[str] = mapped_column(String(320))
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime)


class RegThreshold(Base):
    """A yearly dollar figure from the regulation, entered and verified by a person for the year."""
    __tablename__ = "disclosure_thresholds"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    key: Mapped[str] = mapped_column(String(40))
    year: Mapped[int] = mapped_column(Integer)
    amount_cents: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(300))
    verified_by: Mapped[str] = mapped_column(String(320))
    verified_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Apor(Base):
    """Average prime offer rate published weekly by the FFIEC, entered by a person."""
    __tablename__ = "disclosure_apor"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    effective_on: Mapped[date] = mapped_column(index=True)
    product: Mapped[str] = mapped_column(String(8))     # fixed | variable
    term_years: Mapped[int] = mapped_column(Integer)    # fixed: loan term; variable: initial fixed period
    rate_pct: Mapped[str] = mapped_column(String(10))
    source: Mapped[str] = mapped_column(String(300))
    entered_by: Mapped[str] = mapped_column(String(320))


class ChangedCircumstance(Base):
    __tablename__ = "disclosure_changed_circumstances"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    reason: Mapped[str] = mapped_column(String(30))
    detail: Mapped[str] = mapped_column(String(500))
    learned_on: Mapped[date] = mapped_column()
    redisclose_by: Mapped[date] = mapped_column()
    disclosure_id: Mapped[int | None] = mapped_column(Integer)   # the revised disclosure that answered it
    recorded_by: Mapped[str] = mapped_column(String(320))
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime)


class TexasNotice(Base):
    """The Texas home equity notice (50(g)), given at least 12 days before closing."""
    __tablename__ = "disclosure_texas_notices"
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    given_on: Mapped[date] = mapped_column()
    method: Mapped[str] = mapped_column(String(10))
    recorded_by: Mapped[str] = mapped_column(String(320))


class ClockState(Base):
    """The last earliest-closing date announced, so it is announced again only when it changes."""
    __tablename__ = "disclosure_clocks"
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), primary_key=True)
    earliest: Mapped[date | None] = mapped_column()
    announced_at: Mapped[datetime] = mapped_column(UTCDateTime)


class DisclosuresPod(Pod):
    name = "disclosures"
    emits = frozenset({"disclosure.issued", "disclosure.clock.cleared"})

    def consumes(self):
        return {"loan.application.received": self.on_application, "loan.priced": self.on_priced}

    # -- dates -------------------------------------------------------------------------------
    def local_date(self, session: Session, company_id: int, when: datetime) -> date:
        zone = get_setting(session, company_id, "timezone", DEFAULT_TZ) or DEFAULT_TZ
        return when.astimezone(ZoneInfo(zone)).date()

    def _due_at(self, session: Session, company_id: int, day: date) -> datetime:
        """End of the company's business day, in UTC, for task due times."""
        zone = ZoneInfo(get_setting(session, company_id, "timezone", DEFAULT_TZ) or DEFAULT_TZ)
        return datetime(day.year, day.month, day.day, 17, 0, tzinfo=zone).astimezone(ZoneInfo("UTC"))

    def _loan(self, session: Session, loan_id: int):
        from tmap.pods.intake.pod import LoanFile
        loan = session.get(LoanFile, loan_id)
        return loan if loan is not None and loan.section == "consumer" else None

    # -- the application ---------------------------------------------------------------------
    def application_date(self, session: Session, loan) -> date | None:
        return self.local_date(session, loan.company_id, loan.trid_application_at) if loan.trid_application_at else None

    def le_due(self, session: Session, loan) -> date | None:
        app = self.application_date(session, loan)
        return R.le_deadline(app) if app else None

    def on_application(self, session: Session, event) -> None:
        loan = self._loan(session, event.payload["loan_file_id"])
        if loan is None or self.history(session, loan.id):
            return
        due = self.le_due(session, loan)
        self._task(session, loan, "loan_estimate_due",
                   f"Loan Estimate due by {due:%a %b %d}: the application is complete under TRID", due)

    def _task(self, session: Session, loan, kind: str, title: str, due: date) -> None:
        open_ = session.scalar(select(Task).where(Task.kind == kind, Task.entity == "loan_file",
                                                  Task.entity_id == str(loan.id), Task.done_at.is_(None)))
        if open_ is None:
            session.add(Task(company_id=loan.company_id, pod=self.name, kind=kind, title=title[:300],
                             entity="loan_file", entity_id=str(loan.id), due_at=self._due_at(session, loan.company_id, due)))

    def _done(self, session: Session, loan_id: int, kind: str, now: datetime) -> None:
        for t in session.scalars(select(Task).where(Task.kind == kind, Task.entity == "loan_file",
                                                    Task.entity_id == str(loan_id), Task.done_at.is_(None))):
            t.done_at = now

    # -- recording disclosures ---------------------------------------------------------------
    def history(self, session: Session, loan_id: int) -> list[Disclosure]:
        return session.scalars(select(Disclosure).where(Disclosure.loan_file_id == loan_id)
                               .order_by(Disclosure.sent_on, Disclosure.id)).all()

    def record(self, session: Session, loan, *, kind: str, issued_by: str, method: str, sent_on: date,
               actor: str, figures: dict | None = None, fees: list[dict] | None = None,
               lender_name: str | None = None, template_key: str | None = None,
               acknowledged_on: date | None = None, receipt_evidence: str | None = None,
               changed_circumstance_id: int | None = None, now: datetime | None = None) -> Disclosure:
        now = now or utcnow()
        if loan.section != "consumer":
            raise ValueError("disclosures are for consumer loans")
        self.registry.get("compliance").require_consumer_licence(session, loan, sent_on)
        if kind not in KINDS or issued_by not in ISSUERS or method not in R.METHODS:
            raise ValueError("unknown kind, issuer or delivery method")
        if acknowledged_on is not None and not (receipt_evidence or "").strip():
            raise ValueError("an earlier receipt date needs its evidence (an e-sign record or signed acknowledgment)")
        fees = [self._fee(f) for f in (fees or [])]
        prior = self.history(session, loan.id)
        les = [d for d in prior if d.kind in ("le", "revised_le")]
        cds = [d for d in prior if d.kind in ("cd", "revised_cd")]
        if kind == "le" and les:
            raise ValueError("a Loan Estimate is already recorded; record a revised one")
        if kind == "revised_le":
            if not les:
                raise ValueError("record the first Loan Estimate before a revised one")
            if cds:
                raise ValueError("a revised Loan Estimate may not be given once a Closing Disclosure has been")
        if kind in ("cd", "revised_cd") and not les:
            raise ValueError("a Closing Disclosure needs a Loan Estimate before it")
        if kind == "cd" and cds:
            raise ValueError("a Closing Disclosure is already recorded; record a revised one")
        if kind == "revised_cd" and not cds:
            raise ValueError("record the first Closing Disclosure before a revised one")
        version = None
        if issued_by == "company":
            if not template_key:
                raise ValueError("a disclosure the company gives must come from an approved template")
            w = self.registry.get("compliance").wording(session, loan.company_id, template_key)
            if w is None:
                raise ValueError(f"no approved wording is published for {template_key}")
            version = w.version
        elif not (lender_name or "").strip():
            raise ValueError("name the lender that gave it")
        cc = None
        if changed_circumstance_id is not None:
            cc = session.get(ChangedCircumstance, changed_circumstance_id)
            if cc is None or cc.loan_file_id != loan.id:
                raise ValueError("that changed circumstance is not on this file")
        received = R.received_on(sent_on, method, acknowledged_on)
        late, waits = False, []
        if kind == "le":
            due = self.le_due(session, loan)
            late = due is not None and sent_on > due
        if kind == "revised_le" and cc is not None:
            late = sent_on > cc.redisclose_by
        if kind == "revised_cd":
            waits = R.cd_needs_new_wait(cds[-1].figures or {}, figures or {})
        d = Disclosure(company_id=loan.company_id, loan_file_id=loan.id, kind=kind, issued_by=issued_by,
                       lender_name=(lender_name or "").strip()[:200] or None, template_key=template_key,
                       template_version=version, method=method, sent_on=sent_on, received_on=received,
                       receipt_evidence=(receipt_evidence or "").strip()[:300] or None, figures=figures or {},
                       fees=fees, changed_circumstance_id=cc.id if cc else None,
                       resets_baseline=bool(kind == "revised_le" and cc is not None and not late),
                       late=late, new_wait_reasons=waits, recorded_by=actor[:320], recorded_at=now)
        session.add(d)
        session.flush()
        if cc is not None:
            cc.disclosure_id = d.id
            self._done(session, loan.id, "redisclose_due", now)
        if kind == "le":
            self._done(session, loan.id, "loan_estimate_due", now)
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action=f"disclosure_{kind}", after={"disclosure_id": d.id, "sent_on": sent_on.isoformat(),
                                                  "received_on": received.isoformat(), "late": late})
        self.emit(session, "disclosure.issued", {"loan_file_id": loan.id, "disclosure_id": d.id, "kind": kind,
                                                 "late": late}, loan.company_id)
        self._announce(session, loan, now)
        return d

    @staticmethod
    def _fee(f: dict) -> dict:
        from tmap.pods.intake.pod import cents
        name = str(f.get("name") or "").strip()
        if not name:
            raise ValueError("every fee needs a name")
        bucket = f.get("bucket")
        if bucket not in R.BUCKETS:
            raise ValueError(f"{name}: tolerance must be one of {', '.join(R.BUCKETS)}")
        amount = f["amount_cents"] if "amount_cents" in f else cents(f.get("amount"))
        if amount is None:
            raise ValueError(f"{name}: an amount is required")
        out = {"name": name[:120], "amount_cents": int(amount), "bucket": bucket}
        if f.get("tx_kind"):
            out["tx_kind"] = str(f["tx_kind"])[:30]
        if f.get("borrower_paid") is False:
            out["borrower_paid"] = False
        for flag in ("affiliate", "bona_fide", "financed"):   # points-and-fees treatment
            if f.get(flag):
                out[flag] = True
        return out

    # -- price tests: QM, HPML, high-cost ------------------------------------------------------
    def set_threshold(self, session: Session, company_id: int, *, key: str, year: int, amount, source: str,
                      actor: str, now: datetime | None = None) -> RegThreshold:
        from tmap.pods.disclosures import qm
        from tmap.pods.intake.pod import cents
        if key not in qm.THRESHOLD_KEYS:
            raise ValueError("unknown threshold")
        if len(source.strip()) < 10:
            raise ValueError("name the source checked (the Federal Register notice or CFPB page)")
        amount_c = cents(amount)
        if not amount_c or amount_c <= 0:
            raise ValueError("the amount must be more than zero")
        row = session.scalar(select(RegThreshold).where(RegThreshold.company_id == company_id,
                                                        RegThreshold.key == key, RegThreshold.year == int(year)))
        before = row.amount_cents if row else None
        row = row or RegThreshold(company_id=company_id, key=key, year=int(year))
        row.amount_cents, row.source, row.verified_by, row.verified_at = amount_c, source.strip()[:300], actor[:320], \
            now or utcnow()
        session.add(row)
        session.flush()
        audit(session, company_id=company_id, actor=actor, entity="company", entity_id=company_id,
              action="threshold_verified", after={"key": key, "year": int(year), "from": before, "to": amount_c})
        return row

    def thresholds(self, session: Session, company_id: int, year: int) -> dict[str, int]:
        return {r.key: r.amount_cents for r in session.scalars(select(RegThreshold).where(
            RegThreshold.company_id == company_id, RegThreshold.year == year))}

    @staticmethod
    def _apor_rate(rate_pct) -> str:
        from decimal import Decimal, InvalidOperation
        try:
            rate = Decimal(str(rate_pct).strip())
        except (InvalidOperation, ValueError):
            raise ValueError("the rate is not a number") from None
        if not rate.is_finite() or not (Decimal(0) < rate < Decimal(25)):
            raise ValueError("the rate must be between 0 and 25 percent")
        if rate != rate.quantize(Decimal("0.0001")):
            raise ValueError("the FFIEC publishes rates to at most four decimals")
        return str(rate.quantize(Decimal("0.0001")).normalize())

    def add_apor(self, session: Session, company_id: int, *, effective_on: date, product: str, term_years: int,
                 rate_pct, source: str, actor: str) -> Apor:
        if product not in ("fixed", "variable"):
            raise ValueError("product is fixed or variable")
        try:
            term = int(term_years)
        except (TypeError, ValueError):
            raise ValueError("the term is a whole number of years") from None
        if not 1 <= term <= 50:
            raise ValueError("term is 1 to 50 years")
        rate = self._apor_rate(rate_pct)
        if len(source.strip()) < 10:
            raise ValueError("name the source (the FFIEC rate spread table and its date)")
        if session.scalar(select(Apor.id).where(Apor.company_id == company_id, Apor.effective_on == effective_on,
                                                Apor.product == product, Apor.term_years == term)):
            raise ValueError("a rate for that week, product and term is already recorded; correct it instead")
        row = Apor(company_id=company_id, effective_on=effective_on, product=product, term_years=term,
                   rate_pct=rate, source=source.strip()[:300], entered_by=actor[:320])
        session.add(row)
        session.flush()
        audit(session, company_id=company_id, actor=actor, entity="apor", entity_id=row.id, action="add",
              after={"effective_on": effective_on.isoformat(), "product": product, "term_years": term, "rate": rate})
        return row

    def correct_apor(self, session: Session, row: Apor, *, rate_pct, source: str, actor: str) -> Apor:
        """Fix a mistyped rate. The old value stays in the audit log. Price tests are worked out live, so every
        open file uses the corrected rate the next time it is checked."""
        rate = self._apor_rate(rate_pct)
        if len(source.strip()) < 10:
            raise ValueError("say where the corrected rate comes from")
        before = row.rate_pct
        if rate == before:
            raise ValueError("that is the rate already recorded")
        row.rate_pct, row.source, row.entered_by = rate, source.strip()[:300], actor[:320]
        audit(session, company_id=row.company_id, actor=actor, entity="apor", entity_id=row.id, action="correct",
              before={"rate": before}, after={"rate": rate})
        return row

    def apor_for(self, session: Session, company_id: int, *, rate_set_on: date, product: str,
                 term_years: int):
        """The APOR in effect on the day the rate was set, for the nearest published term."""
        from decimal import Decimal
        week = session.scalar(select(Apor.effective_on).where(
            Apor.company_id == company_id, Apor.product == product, Apor.effective_on <= rate_set_on,
            Apor.effective_on > rate_set_on - timedelta(days=7)).order_by(Apor.effective_on.desc()))
        if week is None:
            return None
        rows = session.scalars(select(Apor).where(Apor.company_id == company_id, Apor.product == product,
                                                  Apor.effective_on == week)).all()
        best = min(rows, key=lambda r: (abs(r.term_years - term_years), -r.term_years))
        return Decimal(best.rate_pct)

    def price_test(self, session: Session, loan):
        """Runs the QM, HPML and high-cost tests on the latest disclosure's figures. None before any disclosure."""
        from decimal import Decimal
        from tmap.pods.disclosures import qm
        ds = self.history(session, loan.id)
        if not ds:
            return None
        d = ds[-1]
        fig = d.figures or {}
        amount = int(fig.get("loan_amount_cents") or loan.requested_amount_cents or 0)
        apr = Decimal(str(fig["apr"])) if fig.get("apr") not in (None, "") else None
        rate_set_on = date.fromisoformat(fig["rate_set_on"]) if fig.get("rate_set_on") else d.sent_on
        product = "variable" if fig.get("product") in ("arm", "variable") else "fixed"
        term_years = int(fig.get("initial_fixed_years") or round((loan.term_months or 360) / 12))
        apor = self.apor_for(session, loan.company_id, rate_set_on=rate_set_on, product=product,
                             term_years=term_years)
        consummation_year = (self.clock(session, loan).earliest or d.sent_on).year
        result = qm.run(
            amount_cents=amount, apr=apr, apor=apor, first_lien=fig.get("lien", "first") == "first",
            fees=d.fees or [], thresholds=self.thresholds(session, loan.company_id, consummation_year),
            originator_comp_cents=int(fig.get("originator_comp_cents") or 0),
            undiscounted_rate=Decimal(str(fig["undiscounted_rate_pct"])) if fig.get("undiscounted_rate_pct") else None,
            financed_cents=sum(f["amount_cents"] for f in (d.fees or []) if f.get("financed")),
            interest_only=bool(fig.get("interest_only")), negative_amortization=bool(fig.get("negative_amortization")),
            balloon=bool(fig.get("balloon")), term_months=loan.term_months,
            qm_only=bool(get_setting(session, loan.company_id, "consumer_qm_only", True)))
        if "originator_comp_cents" not in fig:
            result.findings.insert(0, qm.Finding("block", "Enter the loan originator compensation on the disclosure "
                                                          "(0 if none): it counts in points and fees"))
        return result

    def record_changed_circumstance(self, session: Session, loan, *, reason: str, detail: str, learned_on: date,
                                    actor: str, now: datetime | None = None) -> ChangedCircumstance:
        if reason not in R.CHANGED_CIRCUMSTANCES:
            raise ValueError(f"reason must be one of {', '.join(R.CHANGED_CIRCUMSTANCES)}")
        if not detail.strip():
            raise ValueError("say what changed")
        if any(d.kind in ("cd", "revised_cd") for d in self.history(session, loan.id)):
            raise ValueError("a Closing Disclosure has been given: a change now goes on a revised Closing Disclosure")
        by = R.redisclose_deadline(learned_on)
        cc = ChangedCircumstance(company_id=loan.company_id, loan_file_id=loan.id, reason=reason,
                                 detail=detail.strip()[:500], learned_on=learned_on, redisclose_by=by,
                                 recorded_by=actor[:320], recorded_at=now or utcnow())
        session.add(cc)
        session.flush()
        self._task(session, loan, "redisclose_due", f"Revised Loan Estimate due by {by:%a %b %d}: "
                   f"{R.CHANGED_CIRCUMSTANCES[reason].split(' (')[0].lower()}", by)
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="changed_circumstance", after={"id": cc.id, "reason": reason, "redisclose_by": by.isoformat()})
        return cc

    def record_texas_notice(self, session: Session, loan, *, given_on: date, method: str, actor: str,
                            now: datetime | None = None) -> TexasNotice:
        if method not in R.METHODS:
            raise ValueError("unknown delivery method")
        n = session.get(TexasNotice, loan.id) or TexasNotice(loan_file_id=loan.id, company_id=loan.company_id,
                                                             given_on=given_on, method=method, recorded_by="")
        n.given_on, n.method, n.recorded_by = given_on, method, actor[:320]
        session.add(n)
        session.flush()
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="texas_notice", after={"given_on": given_on.isoformat()})
        self._announce(session, loan, now or utcnow())
        return n

    # -- the answers -------------------------------------------------------------------------
    def texas_applies(self, session: Session, loan) -> bool:
        props = self.registry.get("intake").properties(session, loan)
        return any(R.texas_home_equity_applies(state=p.state, occupancy=p.occupancy, purpose=loan.purpose,
                                               cash_out_cents=loan.cash_out_cents) for p in props)

    def clock(self, session: Session, loan) -> R.Clock:
        ds = self.history(session, loan.id)
        les = [d for d in ds if d.kind == "le"]
        revised = [d for d in ds if d.kind == "revised_le"]
        cds = [d for d in ds if d.kind in ("cd", "revised_cd")]
        # The three-day wait runs from the first CD, or from the latest revised CD that changed APR, product
        # or prepayment penalty.
        anchor = None
        waits_again = False
        for d in cds:
            if d.kind == "cd" or d.new_wait_reasons:
                anchor, waits_again = d, d.kind == "revised_cd"
        tx = session.get(TexasNotice, loan.id)
        return R.earliest_consummation(
            first_le_sent=les[0].sent_on if les else None,
            last_revised_le_received=max((d.received_on for d in revised), default=None),
            cd_received=anchor.received_on if anchor else None, cd_waits_again=waits_again,
            tx_notice=tx.given_on if tx else None, tx_applies=self.texas_applies(session, loan))

    def can_close_on(self, session: Session, loan, day: date) -> list[str]:
        """Why the loan may not close on `day`; empty when it may."""
        c = self.clock(session, loan)
        out = list(c.blockers)
        if not c.blockers and day < c.earliest:
            out.append(f"The earliest closing date is {c.earliest:%a %b %d, %Y}: " + "; ".join(c.reasons))
        out += [f"{x.kind.replace('_', ' ')} of {x.sent_on}: {r}" for x in self.history(session, loan.id)
                for r in (x.new_wait_reasons or []) if x.received_on > day]
        open_cc = session.scalars(select(ChangedCircumstance).where(ChangedCircumstance.loan_file_id == loan.id,
                                                                    ChangedCircumstance.disclosure_id.is_(None))).all()
        out += [f"A changed circumstance of {cc.learned_on} ({cc.reason.replace('_', ' ')}) has not been re-disclosed"
                for cc in open_cc]
        return out

    def baseline(self, session: Session, loan) -> Disclosure | None:
        les = [d for d in self.history(session, loan.id) if d.kind in ("le", "revised_le")]
        valid = [d for d in les if d.kind == "le" or d.resets_baseline]
        return valid[-1] if valid else None

    def tolerance(self, session: Session, loan) -> R.Tolerance | None:
        base = self.baseline(session, loan)
        cds = [d for d in self.history(session, loan.id) if d.kind in ("cd", "revised_cd")]
        if base is None or not cds:
            return None
        return R.tolerance(base.fees or [], cds[-1].fees or [])

    def texas_findings(self, session: Session, loan) -> list[str]:
        """Problems with a Texas home equity loan's figures; empty when none, or when the rules do not apply."""
        if not self.texas_applies(session, loan):
            return []
        out = []
        ds = [d for d in self.history(session, loan.id) if d.kind in ("cd", "revised_cd")] or \
            [d for d in self.history(session, loan.id) if d.kind in ("le", "revised_le")]
        if ds:
            principal = int((ds[-1].figures or {}).get("loan_amount_cents") or loan.requested_amount_cents or 0)
            total, cap, names = R.texas_fee_cap(principal, ds[-1].fees or [])
            if total > cap:
                out.append(f"Fees of ${total / 100:,.2f} are over the Texas 2% limit of ${cap / 100:,.2f} "
                           f"({', '.join(names)})")
        props = self.registry.get("intake").properties(session, loan)
        for p in props:
            value = p.as_is_value_cents
            if value and loan.requested_amount_cents and loan.requested_amount_cents * 100 > value * R.TX_MAX_CLTV:
                out.append(f"The loan is over 80% of the home's value (${value / 100:,.0f}); Texas home equity "
                           "loans are limited to 80% including every lien")
        return out

    def _announce(self, session: Session, loan, now: datetime) -> None:
        c = self.clock(session, loan)
        state = session.get(ClockState, loan.id)
        if c.earliest is None or (state is not None and state.earliest == c.earliest):
            return
        state = state or ClockState(loan_file_id=loan.id, earliest=None, announced_at=now)
        state.earliest, state.announced_at = c.earliest, now
        session.add(state)
        self.emit(session, "disclosure.clock.cleared", {"loan_file_id": loan.id, "earliest": c.earliest.isoformat(),
                                                        "reasons": c.reasons}, loan.company_id)

    # -- reacting to price changes -----------------------------------------------------------
    def on_priced(self, session: Session, event) -> None:
        loan = self._loan(session, event.payload["loan_file_id"])
        if loan is None:
            return
        ds = self.history(session, loan.id)
        latest = next((d for d in reversed(ds) if d.kind in ("le", "revised_le")), None)
        if latest is None or any(d.kind in ("cd", "revised_cd") for d in ds):
            return
        results = self.registry.get("pricing").current_results(session, loan.id)
        best = next((r for r in results if r.outcome != "fail" and r.rate_pct), None)
        disclosed = (latest.figures or {}).get("rate_pct")
        if best is None or disclosed is None or str(best.rate_pct) == str(disclosed):
            return
        today = self.local_date(session, loan.company_id, utcnow())
        self._task(session, loan, "price_changed_since_le",
                   f"Price is now {best.rate_pct}% against {disclosed}% on the Loan Estimate: if the rate was locked "
                   f"or a changed circumstance occurred, record it; a revised estimate is due within 3 business days",
                   R.redisclose_deadline(today))

    # -- self-checks -------------------------------------------------------------------------
    def _le_at_risk(self, session: Session, now: datetime) -> list:
        from tmap.pods.intake.pod import LoanFile
        out = []
        for loan in session.scalars(select(LoanFile).where(LoanFile.section == "consumer",
                                                           LoanFile.trid_application_at.is_not(None),
                                                           LoanFile.status != "withdrawn")):
            if any(d.kind == "le" for d in self.history(session, loan.id)):
                continue
            due = self.le_due(session, loan)
            today = self.local_date(session, loan.company_id, now)
            if today >= previous_general(due):
                out.append((loan, due))
        return out

    def _cc_at_risk(self, session: Session, now: datetime) -> list:
        out = []
        for cc in session.scalars(select(ChangedCircumstance).where(ChangedCircumstance.disclosure_id.is_(None))):
            today = self.local_date(session, cc.company_id, now)
            if today >= previous_general(cc.redisclose_by):
                out.append(cc)
        return out

    def checks(self) -> list[Check]:
        def le(session, now):
            risky = self._le_at_risk(session, now)
            return CheckResult(not risky, f"{len(risky)} Loan Estimate(s) due within one business day or overdue"
                               + "".join(f"; file {l.id} due {d}" for l, d in risky))

        def le_task(session, now):
            for loan, due in self._le_at_risk(session, now):
                self._task(session, loan, "loan_estimate_due", f"URGENT: Loan Estimate due by {due:%a %b %d}", due)

        def cc(session, now):
            risky = self._cc_at_risk(session, now)
            return CheckResult(not risky, f"{len(risky)} changed circumstance(s) not re-disclosed with a day or less left")

        def cc_task(session, now):
            from tmap.pods.intake.pod import LoanFile
            for c in self._cc_at_risk(session, now):
                self._task(session, session.get(LoanFile, c.loan_file_id), "redisclose_due",
                           f"URGENT: revised Loan Estimate due by {c.redisclose_by:%a %b %d}", c.redisclose_by)

        return [Check("loan_estimates_on_time", le, remedy=le_task,
                      description="No Loan Estimate is within a business day of its deadline without being given"),
                Check("redisclosures_on_time", cc, remedy=cc_task,
                      description="Every changed circumstance is re-disclosed within three business days")]

    def optimize(self, session: Session, now: datetime) -> list[dict]:
        from tmap.pods.intake.pod import LoanFile
        since = now - timedelta(days=28)
        ds = session.scalars(select(Disclosure).where(Disclosure.recorded_at >= since)).all()
        les = [d for d in ds if d.kind == "le"]
        days = []
        for d in les:
            loan = session.get(LoanFile, d.loan_file_id)
            app = self.application_date(session, loan) if loan else None
            if app:
                days.append((d.sent_on - app).days)
        cures = []
        for loan_id in {d.loan_file_id for d in ds if d.kind in ("cd", "revised_cd")}:
            t = self.tolerance(session, session.get(LoanFile, loan_id))
            if t is not None and t.cure:
                cures.append(t.cure)
        return [{"kind": "disclosure_timing", "window_days": 28, "loan_estimates": len(les),
                 "late": sum(d.late for d in ds), "avg_days_application_to_le": round(sum(days) / len(days), 1) if days else None,
                 "tolerance_cures": len(cures), "cure_total_cents": sum(cures)},
                {"kind": "regulatory_review", "note": "Confirm the TRID timing and the Texas home equity figures with "
                 "counsel; record the review in compliance"}]
