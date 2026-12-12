"""Lenders pod: the verified table of lenders, programs, guidelines, rate sheets and compensation.

The rule this pod exists to enforce: nothing reaches a lender-ready file unless a named
person verified it against a named source within the last VERIFY_DAYS days. Data carried
over from the old systems arrives as "unverified" and stays unusable until someone checks
it. No code path marks a row verified except `verify()`, which requires a person and a
source, and nothing here ever verifies automatically.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import JSON, ForeignKey, Integer, String, Text, UniqueConstraint, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Task, audit
from tmap.kernel.pod import Check, CheckResult, Pod

VERIFY_DAYS = 90
SECTIONS = ("investor", "commercial", "consumer")
CHANNELS = ("broker", "correspondent")
STATUSES = ("unverified", "verified", "stale", "retired")


class GuidelineRules(BaseModel):
    """What a guideline tier allows. Percent figures are whole percents (75 = 75%). Every field is
    optional because lenders publish different subsets; a missing limit means "not stated", which
    matching must treat as unknown, never as unlimited."""

    model_config = ConfigDict(extra="forbid")
    min_fico: int | None = Field(default=None, ge=300, le=850)
    max_ltv: Decimal | None = Field(default=None, gt=0, le=100)
    max_ltc: Decimal | None = Field(default=None, gt=0, le=100)
    max_arv_ltv: Decimal | None = Field(default=None, gt=0, le=100)
    min_dscr: Decimal | None = Field(default=None, ge=0, le=5)
    loan_min: int | None = Field(default=None, ge=0)
    loan_max: int | None = Field(default=None, ge=0)
    property_types: list[str] | None = None
    occupancy: list[Literal["investment", "primary", "second_home"]] | None = None
    states: list[str] | None = None  # overrides the lender's states when given
    reserves_months: Decimal | None = Field(default=None, ge=0, le=60)
    min_units: int | None = Field(default=None, ge=1)
    max_units: int | None = Field(default=None, ge=1)
    first_time_investor_ok: bool | None = None
    cross_collateral_ok: bool | None = None  # blanket loans over several properties
    notes: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def _ranges(self):
        if self.loan_min is not None and self.loan_max is not None and self.loan_min > self.loan_max:
            raise ValueError("loan_min is above loan_max")
        if self.min_units is not None and self.max_units is not None and self.min_units > self.max_units:
            raise ValueError("min_units is above max_units")
        if self.states is not None:
            self.states = sorted({s.upper() for s in self.states})
            if any(len(s) != 2 or not s.isalpha() for s in self.states):
                raise ValueError("states must be two-letter codes")
        return self


class Lender(Base):
    __tablename__ = "lenders_lenders"
    __table_args__ = (UniqueConstraint("company_id", "slug"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    slug: Mapped[str] = mapped_column(String(80))
    name: Mapped[str] = mapped_column(String(200))
    channels: Mapped[Any] = mapped_column(JSON, default=list)  # broker / correspondent
    states: Mapped[Any] = mapped_column(JSON, default=list)
    website: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(12), default="active")  # active | paused
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Program(Base):
    __tablename__ = "lenders_programs"
    __table_args__ = (UniqueConstraint("lender_id", "key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    lender_id: Mapped[int] = mapped_column(ForeignKey("lenders_lenders.id"), index=True)
    key: Mapped[str] = mapped_column(String(80))
    name: Mapped[str] = mapped_column(String(200))
    section: Mapped[str] = mapped_column(String(12))
    product_type: Mapped[str] = mapped_column(String(40))  # dscr, fix_flip, bridge, blanket, conventional, ...
    status: Mapped[str] = mapped_column(String(12), default="active")


class _Verified:
    """Columns shared by every row that must be verified before use."""

    status: Mapped[str] = mapped_column(String(12), default="unverified", index=True)
    source: Mapped[str] = mapped_column(String(500))  # a URL, document name or "carried over: <file>"
    verified_by: Mapped[str | None] = mapped_column(String(200))
    verified_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class GuidelineTier(_Verified, Base):
    __tablename__ = "lenders_guideline_tiers"
    id: Mapped[int] = mapped_column(primary_key=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("lenders_programs.id"), index=True)
    name: Mapped[str] = mapped_column(String(120), default="standard")
    rules: Mapped[Any] = mapped_column(JSON)
    version: Mapped[int] = mapped_column(Integer, default=1)


class RateSheet(_Verified, Base):
    __tablename__ = "lenders_rate_sheets"
    id: Mapped[int] = mapped_column(primary_key=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("lenders_programs.id"), index=True)
    effective_from: Mapped[datetime] = mapped_column(UTCDateTime)
    effective_to: Mapped[datetime] = mapped_column(UTCDateTime)
    data: Mapped[Any] = mapped_column(JSON)  # the sheet as published; the pricing pod interprets it


class Compensation(_Verified, Base):
    __tablename__ = "lenders_compensation"
    id: Mapped[int] = mapped_column(primary_key=True)
    lender_id: Mapped[int] = mapped_column(ForeignKey("lenders_lenders.id"), index=True)
    channel: Mapped[str] = mapped_column(String(14))
    bps: Mapped[int] = mapped_column(Integer)  # basis points of the loan amount
    min_amount_cents: Mapped[int | None] = mapped_column(Integer)
    max_amount_cents: Mapped[int | None] = mapped_column(Integer)
    effective_from: Mapped[datetime] = mapped_column(UTCDateTime)


VERIFIABLE = {"guideline": GuidelineTier, "rate_sheet": RateSheet, "compensation": Compensation}


def is_usable(row: _Verified, now: datetime) -> bool:
    """The one test for whether a row may be used in a lender-ready file."""
    if row.status != "verified" or row.verified_at is None or not row.verified_by:
        return False
    if row.verified_at < now - timedelta(days=VERIFY_DAYS):
        return False
    if isinstance(row, RateSheet) and not (row.effective_from <= now < row.effective_to):
        return False
    return True


class LendersPod(Pod):
    name = "lenders"
    emits = frozenset({"lenders.guideline.changed", "rates.published"})

    # -- writing -----------------------------------------------------------
    def add_lender(self, session: Session, company_id: int, *, slug: str, name: str, channels: list[str],
                   states: list[str], website: str | None = None, actor: str) -> Lender:
        bad = set(channels) - set(CHANNELS)
        if bad:
            raise ValueError(f"unknown channel {sorted(bad)}")
        lender = Lender(company_id=company_id, slug=slug, name=name, channels=sorted(set(channels)),
                        states=sorted({s.upper() for s in states}), website=website)
        session.add(lender)
        session.flush()
        audit(session, company_id=company_id, actor=actor, entity="lender", entity_id=lender.id, action="create",
              after={"name": name, "channels": lender.channels, "states": lender.states})
        return lender

    def add_program(self, session: Session, lender: Lender, *, key: str, name: str, section: str,
                    product_type: str) -> Program:
        if section not in SECTIONS:
            raise ValueError(f"unknown section {section}")
        program = Program(lender_id=lender.id, key=key, name=name, section=section, product_type=product_type)
        session.add(program)
        session.flush()
        return program

    def add_guideline(self, session: Session, program: Program, rules: dict, *, source: str, actor: str,
                      name: str = "standard") -> GuidelineTier:
        """Records a tier as unverified. A new version of an existing tier name retires nothing until
        it is itself verified; see verify()."""
        clean = GuidelineRules(**rules).model_dump(mode="json", exclude_none=True)
        if not source.strip():
            raise ValueError("every guideline needs a source")
        latest = session.scalar(select(func.max(GuidelineTier.version)).where(
            GuidelineTier.program_id == program.id, GuidelineTier.name == name)) or 0
        tier = GuidelineTier(program_id=program.id, name=name, rules=clean, version=latest + 1, source=source.strip())
        session.add(tier)
        session.flush()
        lender = session.get(Lender, program.lender_id)
        audit(session, company_id=lender.company_id, actor=actor, entity="guideline", entity_id=tier.id,
              action="add", after={"program": program.key, "version": tier.version, "rules": clean})
        return tier

    def add_rate_sheet(self, session: Session, program: Program, data: dict, *, effective_from: datetime,
                       effective_to: datetime, source: str, actor: str) -> RateSheet:
        if effective_to <= effective_from:
            raise ValueError("a rate sheet must end after it starts")
        sheet = RateSheet(program_id=program.id, data=data, effective_from=effective_from,
                          effective_to=effective_to, source=source.strip())
        session.add(sheet)
        session.flush()
        return sheet

    def add_compensation(self, session: Session, lender: Lender, *, channel: str, bps: int,
                         effective_from: datetime, source: str, actor: str, min_amount_cents: int | None = None,
                         max_amount_cents: int | None = None) -> Compensation:
        if channel not in CHANNELS or not 0 <= bps <= 500:
            raise ValueError("channel must be broker or correspondent and bps between 0 and 500")
        row = Compensation(lender_id=lender.id, channel=channel, bps=bps, effective_from=effective_from,
                           min_amount_cents=min_amount_cents, max_amount_cents=max_amount_cents, source=source.strip())
        session.add(row)
        session.flush()
        return row

    # -- verification: the only way a row becomes usable ------------------------
    def verify(self, session: Session, kind: str, row_id: int, *, verified_by: str, source: str,
               now: datetime | None = None) -> _Verified:
        """A named person confirms the row against a named source (a URL or document)."""
        if not (verified_by or "").strip() or not (source or "").strip():
            raise ValueError("verification needs the person's name and the source checked")
        if source.strip().lower().startswith("carried over"):
            raise ValueError("the old systems are not a source; check the lender's current material")
        now = now or utcnow()
        row = session.get(VERIFIABLE[kind], row_id)
        if row is None or row.status == "retired":
            raise ValueError("no such row, or it is retired")
        before = row.status
        row.status, row.verified_by, row.verified_at, row.source = "verified", verified_by.strip(), now, source.strip()
        company_id = self._company_of(session, row)
        if isinstance(row, GuidelineTier):  # older verified versions of the same tier stop being used
            for old in session.scalars(select(GuidelineTier).where(
                    GuidelineTier.program_id == row.program_id, GuidelineTier.name == row.name,
                    GuidelineTier.version < row.version, GuidelineTier.status != "retired")):
                old.status = "retired"
            self.emit(session, "lenders.guideline.changed",
                      {"tier_id": row.id, "program_id": row.program_id, "version": row.version}, company_id)
        if isinstance(row, RateSheet):
            self.emit(session, "rates.published", {"rate_sheet_id": row.id, "program_id": row.program_id,
                                                   "effective_from": row.effective_from.isoformat(),
                                                   "effective_to": row.effective_to.isoformat()}, company_id)
        audit(session, company_id=company_id, actor=verified_by.strip(), entity=kind, entity_id=row.id,
              action="verify", before=before, after={"status": "verified", "source": row.source})
        return row

    def verify_guideline(self, session: Session, tier_id: int, *, verified_by: str, source: str,
                         rules: dict | None = None, now: datetime | None = None) -> GuidelineTier:
        """Verifies a guideline tier, optionally with figures the person corrected while checking.

        With no `rules`, or rules equal to the stored ones, this is verify() with a stricter source (at least
        10 characters). With different rules, the stored row is left as it was: a new version carrying the
        corrected figures is recorded (and a correction entry written to the audit log with the old figures),
        then verified, which retires the old version. History is therefore never overwritten. `rules` is the
        full set of figures, not a patch. Returns the row that is now verified."""
        who, src = (verified_by or "").strip(), (source or "").strip()
        if not who or len(src) < 10:
            raise ValueError("verification needs the person's name and a source of at least 10 characters, "
                             "for example 'Rate sheet dated 2027-01-04, page 3'")
        tier = session.get(GuidelineTier, tier_id)
        if tier is None or tier.status == "retired":
            raise ValueError("no such row, or it is retired")
        if rules is not None and GuidelineRules(**rules) != GuidelineRules(**tier.rules):
            now = now or utcnow()
            program = session.get(Program, tier.program_id)
            old = GuidelineRules(**tier.rules).model_dump(mode="json", exclude_none=True)
            new = GuidelineRules(**rules).model_dump(mode="json", exclude_none=True)
            changed = sorted(k for k in set(old) | set(new) if k != "notes" and old.get(k) != new.get(k))
            line = (f"Corrected when verified by {who} on {now.date()}: "
                    + ", ".join(f"{k} {old.get(k, 'not stated')} -> {new.get(k, 'not stated')}" for k in changed))
            notes = (new["notes"] + " | " if new.get("notes") else "") + line
            new["notes"] = notes[-2000:]
            replacement = self.add_guideline(session, program, new, source=src, actor=who, name=tier.name)
            audit(session, company_id=self._company_of(session, replacement), actor=who, entity="guideline",
                  entity_id=replacement.id, action="correct_on_verify",
                  before={"replaces": tier.id, "rules": old}, after={"rules": replacement.rules, "changed": changed})
            tier = replacement
        return self.verify(session, "guideline", tier.id, verified_by=who, source=src, now=now)

    def _company_of(self, session: Session, row) -> int:
        lender_id = row.lender_id if isinstance(row, Compensation) else session.get(Program, row.program_id).lender_id
        return session.get(Lender, lender_id).company_id

    # -- reading: what other pods may use -------------------------------------
    def usable_tiers(self, session: Session, company_id: int, now: datetime | None = None,
                     section: str | None = None) -> list[tuple[Lender, Program, GuidelineTier]]:
        now = now or utcnow()
        q = (select(Lender, Program, GuidelineTier)
             .join(Program, Program.lender_id == Lender.id)
             .join(GuidelineTier, GuidelineTier.program_id == Program.id)
             .where(Lender.company_id == company_id, Lender.status == "active", Program.status == "active",
                    GuidelineTier.status == "verified"))
        if section:
            q = q.where(Program.section == section)
        return [(l, p, t) for l, p, t in session.execute(q) if is_usable(t, now)]

    def unusable_reasons(self, row: _Verified, now: datetime | None = None) -> list[str]:
        now = now or utcnow()
        out = []
        if row.status != "verified":
            out.append(f"status is {row.status}")
        elif row.verified_at < now - timedelta(days=VERIFY_DAYS):
            out.append(f"last verified {row.verified_at.date()}, over {VERIFY_DAYS} days ago")
        if isinstance(row, RateSheet) and not (row.effective_from <= now < row.effective_to):
            out.append("outside its effective dates")
        return out

    # -- self-checks -----------------------------------------------------------
    def _overdue(self, session: Session, now: datetime) -> list[_Verified]:
        cutoff = now - timedelta(days=VERIFY_DAYS)
        rows: list = []
        for model in VERIFIABLE.values():
            rows += session.scalars(select(model).where(model.status == "verified", model.verified_at < cutoff)).all()
        return rows

    def _finished_reverify_tasks(self, session: Session) -> list[Task]:
        """Open re-verification tasks for companies that have nothing stale left."""
        stale: set[int] = set()
        for model in VERIFIABLE.values():
            stale |= {self._company_of(session, r) for r in session.scalars(select(model).where(model.status == "stale"))}
        return [t for t in session.scalars(select(Task).where(Task.kind == "reverify_lenders", Task.done_at.is_(None)))
                if t.company_id not in stale]

    def _expired_sheets(self, session: Session, now: datetime) -> list[RateSheet]:
        return session.scalars(select(RateSheet).where(RateSheet.status == "verified",
                                                       RateSheet.effective_to <= now)).all()

    def checks(self) -> list[Check]:
        def overdue(session, now):
            n = len(self._overdue(session, now))
            return CheckResult(n == 0, f"{n} verified row(s) are past {VERIFY_DAYS} days without re-verification")

        def mark_stale(session, now):
            rows = self._overdue(session, now)
            for row in rows:
                row.status = "stale"  # blocked until a person verifies it again
            # A person still has to re-verify: leave one open task per company, not one per row.
            for company_id in {self._company_of(session, r) for r in rows}:
                exists = session.scalar(select(func.count()).select_from(Task).where(
                    Task.company_id == company_id, Task.kind == "reverify_lenders", Task.done_at.is_(None)))
                if not exists:
                    session.add(Task(company_id=company_id, pod=self.name, kind="reverify_lenders",
                                     title="Lender data is past its re-verification date and is blocked from "
                                           "loan files. Re-check it against the lenders' current material.",
                                     due_at=now))

        def task_current(session, now):
            n = len(self._finished_reverify_tasks(session))
            return CheckResult(n == 0, f"{n} re-verification task(s) open with nothing left to re-verify")

        def close_tasks(session, now):
            for task in self._finished_reverify_tasks(session):
                task.done_at = now

        def expired(session, now):
            n = len(self._expired_sheets(session, now))
            return CheckResult(n == 0, f"{n} rate sheet(s) are past their effective window")

        def retire_expired(session, now):
            for sheet in self._expired_sheets(session, now):
                sheet.status = "retired"

        return [
            Check("guidelines_past_verification", overdue, remedy=mark_stale,
                  description=f"Every verified row was checked in the last {VERIFY_DAYS} days"),
            Check("reverify_task_current", task_current, remedy=close_tasks,
                  description="The re-verification task closes once every stale row is verified again"),
            Check("rate_sheets_expired", expired, remedy=retire_expired,
                  description="No rate sheet is used past its effective window"),
        ]

    # -- weekly review -----------------------------------------------------------
    def optimize(self, session: Session, now: datetime) -> list[dict]:
        cutoff = now - timedelta(days=VERIFY_DAYS)
        soon = cutoff + timedelta(days=14)
        due = session.scalar(select(func.count()).select_from(GuidelineTier).where(
            GuidelineTier.status == "verified", GuidelineTier.verified_at >= cutoff, GuidelineTier.verified_at < soon))
        by_status = session.execute(select(GuidelineTier.status, func.count()).group_by(GuidelineTier.status)
                                    .order_by(GuidelineTier.status)).all()
        findings = [{"kind": "guidelines_by_status", "rows": [list(r) for r in by_status]},
                    {"kind": "due_for_reverification_in_14_days", "count": due}]
        unverified = dict(by_status).get("unverified", 0)
        if unverified:
            findings.append({"kind": "proposal", "detail": f"{unverified} guideline tier(s) are unverified and "
                             "cannot be used. Verify the lenders you expect to place loans with first."})
        return findings
