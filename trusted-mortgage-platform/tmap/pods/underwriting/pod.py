"""Underwriting for business-purpose (investor and commercial) loans.

A run checks the file against one lender program's verified guideline and the confirmed document facts,
and records findings, each with its source. It predicts the conditions that lender will set, from the
playbooks, and tracks each one until it is satisfied. The package is ready for a lender only when
nothing blocks, nothing needed is unknown, every exception is resolved by a person, and every
submission-stage condition is met.

Rules decide; nothing here is AI. A run is repeated only when its inputs change.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta

from sqlalchemy import Boolean, ForeignKey, Integer, String, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import audit
from tmap.kernel.pod import Check, CheckResult, Pod
from tmap.pods.underwriting import playbooks as investor_playbooks
from tmap.pods.underwriting.playbooks import Ctx
from tmap.pods.underwriting.playbook_text import TEXT

SECTIONS = ("investor", "commercial")
SEVERITY = ("blocker", "needs_info", "exception", "condition", "info")
GUARANTOR_MIN_PCT = 51        # owners guaranteeing less than a majority is a common lender condition
NEGATIVE_CASH_FLOW = 1        # DSCR below 1.00 means the rent does not cover the payment


class Run(Base):
    __tablename__ = "uw_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    current: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    lender_id: Mapped[int | None] = mapped_column(Integer)
    program_id: Mapped[int | None] = mapped_column(Integer)
    tier_id: Mapped[int | None] = mapped_column(Integer)
    tier_version: Mapped[int | None] = mapped_column(Integer)
    pricing_result_id: Mapped[int | None] = mapped_column(Integer)
    decision: Mapped[str] = mapped_column(String(12))  # ready | conditions | needs_info | ineligible
    inputs_hash: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(String(60))
    ran_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Finding(Base):
    __tablename__ = "uw_findings"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("uw_runs.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(Integer, index=True)
    key: Mapped[str] = mapped_column(String(80))       # stable across runs, e.g. "rule:ltv", "funds_to_close"
    severity: Mapped[str] = mapped_column(String(12))
    message: Mapped[str] = mapped_column(String(500))
    source: Mapped[str] = mapped_column(String(300))   # where the rule or the figure came from
    resolved_by: Mapped[str | None] = mapped_column(String(320))
    resolution: Mapped[str | None] = mapped_column(String(500))


class Condition(Base):
    __tablename__ = "uw_conditions"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    lender_id: Mapped[int | None] = mapped_column(Integer)
    code: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(200))
    reason: Mapped[str] = mapped_column(String(500))
    stage: Mapped[str] = mapped_column(String(12))     # submission | closing
    origin: Mapped[str] = mapped_column(String(10))    # predicted | lender | staff
    status: Mapped[str] = mapped_column(String(10), default="open", index=True)
    # open | satisfied | cleared | waived | withdrawn (prediction no longer applies)
    lender_asked: Mapped[bool] = mapped_column(Boolean, default=False)  # a prediction the lender confirmed
    missed: Mapped[bool] = mapped_column(Boolean, default=False)        # a lender condition we did not predict
    note: Mapped[str | None] = mapped_column(String(500))
    opened_at: Mapped[datetime] = mapped_column(UTCDateTime)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    closed_by: Mapped[str | None] = mapped_column(String(320))


class Target(Base):
    """The lender program a person chose for the file. Without one, the best current price is used."""
    __tablename__ = "uw_targets"
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), primary_key=True)
    lender_id: Mapped[int] = mapped_column(Integer)
    program_id: Mapped[int] = mapped_column(Integer)
    chosen_by: Mapped[str] = mapped_column(String(320))
    chosen_at: Mapped[datetime] = mapped_column(UTCDateTime)


OPEN = ("open",)
DONE = ("satisfied", "cleared", "waived", "withdrawn")


def money(cents: int | None) -> str:
    return "unknown" if cents is None else f"${cents / 100:,.2f}"


class UnderwritingInvestorPod(Pod):
    """Also the base of consumer underwriting, which overrides `sections`, `playbooks`, `text`
    and `_file_findings`; runs, findings and conditions share one set of tables."""
    name = "underwriting_investor"
    sections = SECTIONS
    playbooks = investor_playbooks.PLAYBOOKS
    text = TEXT
    emits = frozenset({"underwriting.findings.issued", "underwriting.condition.opened",
                       "underwriting.condition.cleared", "loan.package.ready"})

    def consumes(self):
        return {"loan.priced": self.on_change, "document.fact.verified": self.on_document,
                "document.checklist.complete": self.on_change,
                "lender.condition.received": self.on_lender_condition}

    def on_lender_condition(self, session: Session, event) -> None:
        from tmap.pods.intake.pod import LoanFile
        p = event.payload
        loan = session.get(LoanFile, p["loan_file_id"])
        if loan is not None and loan.section in self.sections:
            self.record_lender_condition(session, loan, code=p["code"], text=p["text"], actor=p.get("actor", "lender"),
                                         lender_id=p.get("lender_id"))

    def predict(self, ctx: Ctx):
        out = []
        for pb in self.playbooks.values():
            reason = pb.applies(ctx)
            if reason:
                out.append((pb, reason))
        return out

    # -- triggers ----------------------------------------------------------------------------
    def _loan(self, session: Session, loan_id: int):
        from tmap.pods.intake.pod import LoanFile
        loan = session.get(LoanFile, loan_id)
        return loan if loan is not None and loan.section in self.sections and loan.status == "completed" else None

    def on_change(self, session: Session, event) -> None:
        loan = self._loan(session, event.payload["loan_file_id"])
        if loan is not None:
            self.underwrite(session, loan, reason=event.type)

    def on_document(self, session: Session, event) -> None:
        documents = self.registry.get("documents")
        if any(f.status == "proposed" for f in documents.facts(session, event.payload["document_id"])):
            return  # wait until the whole document is decided
        self.on_change(session, event)

    # -- choosing the lender -----------------------------------------------------------------
    def _check_file(self, loan) -> None:
        if loan.section not in self.sections:
            raise ValueError(f"{loan.section} files are underwritten by another pod")
        if loan.status != "completed":
            raise ValueError("the application must be completed before it is underwritten")

    def choose(self, session: Session, loan, *, lender_id: int, program_id: int, actor: str,
               now: datetime | None = None) -> Run | None:
        from tmap.pods.lenders.pod import Lender, Program
        self._check_file(loan)
        program = session.get(Program, program_id)
        lender = session.get(Lender, lender_id)
        if lender is None or program is None or program.lender_id != lender.id or lender.company_id != loan.company_id:
            raise ValueError("that lender program is not available to this company")
        t = session.get(Target, loan.id) or Target(loan_file_id=loan.id, lender_id=0, program_id=0, chosen_by="",
                                                    chosen_at=now or utcnow())
        t.lender_id, t.program_id, t.chosen_by, t.chosen_at = lender.id, program.id, actor[:320], now or utcnow()
        session.add(t)
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="choose_lender", after={"lender_id": lender.id, "program_id": program.id})
        return self.underwrite(session, loan, reason="lender chosen", now=now)

    def _priced(self, session: Session, loan):
        """The pricing result to underwrite against: the chosen program's, else the best that is not a fail."""
        results = self.registry.get("pricing").current_results(session, loan.id)
        t = session.get(Target, loan.id)
        if t is not None:
            return next((r for r in results if r.program_id == t.program_id), None), True
        return next((r for r in results if r.outcome != "fail"), None), False

    # -- the run -----------------------------------------------------------------------------
    def underwrite(self, session: Session, loan, *, reason: str, now: datetime | None = None,
                   force: bool = False) -> Run | None:
        self._check_file(loan)
        now = now or utcnow()
        self._now = now  # time-dependent rules (waiting periods, document ages) read it
        intake, documents = self.registry.get("intake"), self.registry.get("documents")
        parties, props = intake.parties(session, loan), intake.properties(session, loan)
        verified = documents.verified_figures(session, loan.id)
        result, chosen = self._priced(session, loan)
        ctx = self._ctx(session, loan, parties, props, verified)
        # Conditions first: their state is part of what the findings depend on.
        self._sync_conditions(session, loan, ctx, result.lender_id if result else None, now)
        digest = self.inputs_hash(session, loan, result, verified, parties, props)
        last = self.current_run(session, loan.id)
        if last is not None and last.inputs_hash == digest and not force:
            return last
        findings = self._findings(session, loan, ctx, result, chosen)
        previous = {f.key: f for f in self.findings(session, last.id)} if last else {}
        session.execute(update(Run).where(Run.loan_file_id == loan.id, Run.current.is_(True)).values(current=False))
        run = Run(company_id=loan.company_id, loan_file_id=loan.id, lender_id=result.lender_id if result else None,
                  program_id=result.program_id if result else None, tier_id=result.tier_id if result else None,
                  tier_version=result.tier_version if result else None,
                  pricing_result_id=result.id if result else None, decision="", inputs_hash=digest,
                  reason=reason[:60], ran_at=now)
        session.add(run)
        session.flush()
        for key, severity, message, source in findings:
            f = Finding(run_id=run.id, loan_file_id=loan.id, key=key, severity=severity, message=message[:500],
                        source=source[:300])
            old = previous.get(key)
            if old is not None and old.resolved_by and old.message == f.message:
                f.resolved_by, f.resolution = old.resolved_by, old.resolution  # unchanged: the decision stands
            session.add(f)
        session.flush()
        run.decision = self._decide(session, run)
        audit(session, company_id=loan.company_id, actor="underwriting", entity="loan_file", entity_id=loan.id,
              action="underwrite", after={"run_id": run.id, "decision": run.decision, "reason": reason,
                                          "findings": len(findings)})
        self.emit(session, "underwriting.findings.issued",
                  {"loan_file_id": loan.id, "run_id": run.id, "decision": run.decision,
                   "lender_id": run.lender_id}, loan.company_id)
        was_ready = last is not None and last.decision == "ready"
        if run.decision == "ready" and not was_ready:
            self.emit(session, "loan.package.ready", {"loan_file_id": loan.id, "run_id": run.id,
                                                      "lender_id": run.lender_id, "program_id": run.program_id},
                      loan.company_id)
        return run

    def _ctx(self, session: Session, loan, parties, props, verified) -> Ctx:
        return Ctx(loan=loan, parties=parties, props=props, verified=verified)

    def _extra_inputs(self, session: Session, loan):
        """Anything else a subclass's findings depend on, so a change to it re-runs underwriting."""
        return None

    def inputs_hash(self, session: Session, loan, result, verified, parties, props) -> str:
        documents = self.registry.get("documents")
        from tmap.pods.documents.pod import Document
        docs = session.scalars(select(Document).where(Document.loan_file_id == loan.id).order_by(Document.id)).all()
        conds = self.conditions(session, loan.id)
        blob = {
            "loan": [loan.purpose, loan.loan_type, loan.requested_amount_cents, loan.term_months],
            "price": [result.id, result.outcome, result.rules] if result else None,
            "verified": verified,
            "docs": [[d.id, d.status, d.flags] for d in docs],
            "reqs": [[r.id, r.status] for r in documents.requirements(session, loan.id)],
            "conds": [[c.id, c.status] for c in conds],
            "parties": [[p.id, p.role, p.ownership_pct, p.experience, p.credit_score_estimate] for p in parties],
            "extra": self._extra_inputs(session, loan),
            "props": [[p.id, p.owned, p.purchase_price_cents, p.as_is_value_cents, p.rehab_budget_cents,
                       p.after_repair_value_cents, p.existing_liens_cents, p.monthly_rent_cents, p.occupancy]
                      for p in props],
        }
        return hashlib.sha256(json.dumps(blob, sort_keys=True, default=str).encode()).hexdigest()

    def _findings(self, session: Session, loan, ctx: Ctx, result, chosen: bool) -> list[tuple[str, str, str, str]]:
        from tmap.pods.lenders.pod import GuidelineTier, Lender, Program
        out: list[tuple[str, str, str, str]] = []
        if result is None:
            out.append(("lender", "blocker" if not chosen else "needs_info",
                        "No verified lender program fits this file yet" if not chosen else
                        "The chosen lender program has no current price for this file",
                        "pricing: current results"))
            return out + self._file_findings(session, loan, ctx, None)
        lender, program = session.get(Lender, result.lender_id), session.get(Program, result.program_id)
        tier = session.get(GuidelineTier, result.tier_id)
        src = (f"{lender.name} / {program.name}, guideline v{result.tier_version} "
               f"verified {tier.verified_at:%Y-%m-%d} by {tier.verified_by} ({tier.source})")
        sev = {"fail": "blocker", "unknown": "needs_info", "exception": "exception", "pass": "info"}
        for r in result.rules:
            out.append((f"rule:{r['rule']}", sev[r["result"]], r["reason"], f"{src}: {r['rule']}"))
        return out + self._file_findings(session, loan, ctx, result)

    def _file_findings(self, session: Session, loan, ctx: Ctx, result) -> list[tuple[str, str, str, str]]:
        """Checks of the file itself, whatever the lender."""
        from tmap.pods.documents.pod import Document
        out = []
        props, parties, verified = ctx.props, ctx.parties, ctx.verified
        stated = {p.id: p for p in props}
        # Funds to close: uses less the loan, against confirmed balances.
        uses = sum((p.purchase_price_cents or 0) for p in props if not p.owned) + \
            sum((p.rehab_budget_cents or 0) + (p.existing_liens_cents or 0) for p in props)
        need = max(0, uses - (loan.requested_amount_cents or 0))
        have = verified.get("liquid_assets")
        if need:
            if have is None:
                out.append(("funds_to_close", "needs_info", f"{money(need)} is needed to close (before costs); "
                            "no bank statement is confirmed yet", "intake figures; documents"))
            elif have < need:
                out.append(("funds_to_close", "blocker", f"{money(need)} is needed to close but only {money(have)} "
                            "is confirmed in bank statements", "confirmed bank statements"))
            else:
                out.append(("funds_to_close", "info", f"{money(have)} confirmed covers the {money(need)} needed to "
                            "close (before costs)", "confirmed bank statements"))
        # Guarantors of an entity borrower.
        if any(p.role == "entity" for p in parties):
            gs = [p for p in parties if p.role == "guarantor"]
            pcts = [p.ownership_pct for p in gs]
            if not gs:
                out.append(("guarantors", "blocker", "The entity borrower has no guarantor", "intake"))
            elif None in pcts:
                out.append(("guarantors", "needs_info", "A guarantor's share of the entity is not recorded",
                            "intake"))
            elif sum(pcts) < GUARANTOR_MIN_PCT:
                out.append(("guarantors", "condition", f"Guarantors own {sum(pcts)}% of the entity; lenders usually "
                            f"want owners of at least {GUARANTOR_MIN_PCT}% to guarantee", "intake; lender practice"))
        # Experience on rehab loans.
        if any(p.rehab_budget_cents for p in props):
            flips = [((p.experience or {}).get("flips_36mo")) for p in parties
                     if p.role in ("borrower", "co_borrower", "guarantor")]
            known = [f for f in flips if f is not None]
            if not known:
                out.append(("experience", "needs_info", "No one's rehab experience in the last 36 months is recorded",
                            "intake"))
            elif max(known) == 0:
                from tmap.pods.lenders.pod import GuidelineTier
                tier = session.get(GuidelineTier, result.tier_id) if result else None
                ok = (tier.rules or {}).get("first_time_investor_ok") if tier else None
                out.append(("experience", {True: "info", False: "blocker", None: "needs_info"}[ok],
                            "First-time investor: " + {True: "the guideline allows it",
                                                       False: "the guideline does not allow it",
                                                       None: "the guideline does not say whether that is allowed"}[ok],
                            "intake; guideline first_time_investor_ok"))
        # Cash flow on rent-sized loans.
        if result is not None and (result.metrics or {}).get("dscr") is not None:
            dscr = float(result.metrics["dscr"])
            if dscr < NEGATIVE_CASH_FLOW:
                out.append(("cash_flow", "info", f"DSCR {dscr:.2f}: the rent does not cover the payment",
                            "pricing metrics"))
        # Confirmed figures that differ from the application.
        for pid, fields in verified.get("properties", {}).items():
            p = stated.get(pid)
            for field, value in fields.items():
                before = getattr(p, f"{field}_cents", None) if p else None
                if before and abs(value - before) > 0.10 * before:
                    out.append((f"changed:{pid}:{field}", "info",
                                f"{(p.address or 'Property')}: {field.replace('_', ' ')} confirmed at {money(value)}, "
                                f"the application said {money(before)}; the confirmed figure is used",
                                "confirmed documents"))
        # Flags on accepted documents need an explanation in the package.
        for d in session.scalars(select(Document).where(Document.loan_file_id == loan.id,
                                                        Document.status == "accepted")):
            for i, flag in enumerate(d.flags or []):
                out.append((f"flag:{d.id}:{i}", "condition", f"Explain on {d.filename}: {flag}",
                            f"document {d.id} ({d.code})"))
        # Heavy rehab.
        for p in props:
            if p.rehab_budget_cents and p.as_is_value_cents and p.rehab_budget_cents > p.as_is_value_cents / 2:
                out.append((f"heavy_rehab:{p.id}", "info", f"{p.address or 'Property'}: rehab of "
                            f"{money(p.rehab_budget_cents)} is over half the as-is value", "intake"))
        return out

    def _decide(self, session: Session, run: Run) -> str:
        fs = self.findings(session, run.id)
        if any(f.severity == "blocker" for f in fs):
            return "ineligible"
        if any(f.severity == "needs_info" for f in fs):
            return "needs_info"
        open_findings = [f for f in fs if f.severity in ("exception", "condition") and not f.resolved_by]
        open_conds = [c for c in self.conditions(session, run.loan_file_id)
                      if c.stage == "submission" and c.status in OPEN]
        return "conditions" if open_findings or open_conds else "ready"

    # -- conditions --------------------------------------------------------------------------
    def _sync_conditions(self, session: Session, loan, ctx: Ctx, lender_id, now: datetime) -> None:
        documents = self.registry.get("documents")
        reqs = documents.requirements(session, loan.id)
        accepted = {r.code for r in reqs if r.status == "accepted"}
        have = {c.code: c for c in self.conditions(session, loan.id) if c.origin == "predicted"}
        expected = dict((pb.code, (pb, why)) for pb, why in self.predict(ctx))
        for code, (pb, why) in expected.items():
            c = have.get(code)
            if c is None:
                c = Condition(company_id=loan.company_id, loan_file_id=loan.id, lender_id=lender_id, code=code,
                              title=self.text[pb.code]["title"], reason=why[:500], stage=pb.stage, origin="predicted", opened_at=now)
                session.add(c)
                session.flush()
                self.emit(session, "underwriting.condition.opened",
                          {"loan_file_id": loan.id, "condition_id": c.id, "code": code, "origin": "predicted"},
                          loan.company_id)
            elif c.status == "withdrawn":
                c.status, c.closed_at, c.closed_by = "open", None, None
            c.reason, c.lender_id = why[:500], lender_id
            if pb.satisfied_by:
                met = (set(pb.satisfied_by) <= accepted) if pb.all_of else bool(set(pb.satisfied_by) & accepted)
                if c.status == "open" and met:
                    self._close(session, c, "satisfied", "documents", now, "the documents are accepted")
                elif c.status == "satisfied" and c.closed_by == "documents" and not met:
                    # The document that satisfied it was rejected or replaced: it is needed again.
                    c.status, c.closed_at, c.closed_by, c.note = "open", None, None, "the document is needed again"
        for code, c in have.items():
            if code not in expected and c.status == "open":
                c.status, c.closed_at, c.closed_by, c.note = "withdrawn", now, "underwriting", "no longer applies"
        session.flush()

    def _close(self, session: Session, c: Condition, status: str, actor: str, now: datetime, note: str) -> None:
        c.status, c.closed_at, c.closed_by, c.note = status, now, actor[:320], note[:500]
        audit(session, company_id=c.company_id, actor=actor, entity="loan_file", entity_id=c.loan_file_id,
              action=f"condition_{status}", after={"condition_id": c.id, "code": c.code})
        self.emit(session, "underwriting.condition.cleared",
                  {"loan_file_id": c.loan_file_id, "condition_id": c.id, "code": c.code, "status": status},
                  c.company_id)

    def mark(self, session: Session, c: Condition, *, status: str, actor: str, note: str,
             now: datetime | None = None) -> None:
        """A person records a third-party item received, a lender clearing a condition, or a waiver."""
        if status not in ("satisfied", "cleared", "waived"):
            raise ValueError("status must be satisfied, cleared or waived")
        if not note.strip():
            raise ValueError("say what was received, or why it is waived")
        allowed = {"open": ("satisfied", "cleared", "waived"), "satisfied": ("cleared", "waived")}
        if status not in allowed.get(c.status, ()):
            raise ValueError(f"a condition that is {c.status} cannot be marked {status}")
        self._close(session, c, status, actor, now or utcnow(), note.strip())
        self._rerun(session, c.loan_file_id, "condition changed", now)

    def resolve(self, session: Session, f: Finding, *, actor: str, note: str, now: datetime | None = None) -> None:
        """A person records how an exception or condition finding was dealt with."""
        if f.severity not in ("exception", "condition"):
            raise ValueError("only exceptions and conditions are resolved by a person")
        if not note.strip():
            raise ValueError("say how it was resolved")
        if f.resolved_by:
            raise ValueError("this finding is already resolved")
        if not session.get(Run, f.run_id).current:
            raise ValueError("this finding is from an earlier run; resolve the current one")
        f.resolved_by, f.resolution = actor[:320], note.strip()[:500]
        run = session.get(Run, f.run_id)
        audit(session, company_id=run.company_id, actor=actor, entity="loan_file", entity_id=f.loan_file_id,
              action="resolve_finding", after={"finding_id": f.id, "key": f.key})
        if run.current:
            new = self._decide(session, run)
            if new != run.decision:
                run.decision = new
                if new == "ready":
                    self.emit(session, "loan.package.ready", {"loan_file_id": run.loan_file_id, "run_id": run.id,
                                                              "lender_id": run.lender_id,
                                                              "program_id": run.program_id}, run.company_id)

    def record_lender_condition(self, session: Session, loan, *, code: str, text: str, actor: str,
                                lender_id: int | None = None, now: datetime | None = None) -> Condition:
        """A condition from the lender. Matching an open prediction is a hit; otherwise it is a miss."""
        code = code if code in self.text else "other"
        now = now or utcnow()
        predicted = next((c for c in self.conditions(session, loan.id)
                          if c.origin == "predicted" and c.code == code and c.status != "withdrawn"), None)
        if predicted is not None:
            predicted.lender_asked = True
            if predicted.status != "open":
                # The lender is asking, so it is open again whatever we had concluded.
                predicted.status, predicted.closed_at, predicted.closed_by = "open", None, None
            predicted.note = text.strip()[:500]
            c = predicted
        else:
            c = Condition(company_id=loan.company_id, loan_file_id=loan.id, lender_id=lender_id, code=code,
                          title=self.text[code]["title"], reason=text.strip()[:500], stage="closing", origin="lender",
                          missed=True, opened_at=now)
            session.add(c)
            session.flush()
            self.emit(session, "underwriting.condition.opened",
                      {"loan_file_id": loan.id, "condition_id": c.id, "code": code, "origin": "lender"},
                      loan.company_id)
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="lender_condition", after={"condition_id": c.id, "code": code, "predicted": not c.missed})
        self._rerun(session, loan.id, "lender condition", now)
        return c

    def _rerun(self, session: Session, loan_id: int, reason: str, now) -> None:
        loan = self._loan(session, loan_id)
        if loan is not None:
            self.underwrite(session, loan, reason=reason, now=now)

    # -- reads -------------------------------------------------------------------------------
    def current_run(self, session: Session, loan_id: int) -> Run | None:
        return session.scalar(select(Run).where(Run.loan_file_id == loan_id, Run.current.is_(True)))

    def findings(self, session: Session, run_id: int) -> list[Finding]:
        fs = session.scalars(select(Finding).where(Finding.run_id == run_id)).all()
        return sorted(fs, key=lambda f: (SEVERITY.index(f.severity), f.key))

    def conditions(self, session: Session, loan_id: int) -> list[Condition]:
        return session.scalars(select(Condition).where(Condition.loan_file_id == loan_id)
                               .order_by(Condition.id)).all()

    def package(self, session: Session, loan_id: int) -> dict:
        """What goes to the lender: the decision, every finding with its source, and the conditions."""
        run = self.current_run(session, loan_id)
        if run is None:
            return {"decision": None}
        return {"decision": run.decision, "run_id": run.id, "lender_id": run.lender_id,
                "program_id": run.program_id, "ran_at": run.ran_at.isoformat(),
                "findings": [{"severity": f.severity, "message": f.message, "source": f.source,
                              "resolution": f.resolution} for f in self.findings(session, run.id)],
                "conditions": [{"title": c.title, "reason": c.reason, "stage": c.stage, "status": c.status,
                                "origin": c.origin, "lender_asked": c.lender_asked, "note": c.note,
                                "what_they_want": self.text.get(c.code, self.text["other"])["what_they_want"]}
                               for c in self.conditions(session, loan_id) if c.status != "withdrawn"]}

    # -- self-checks -------------------------------------------------------------------------
    def _stale(self, session: Session) -> list:
        out = []
        for run in session.scalars(select(Run).where(Run.current.is_(True))):
            loan = self._loan(session, run.loan_file_id)
            if loan is None:
                continue
            intake, documents = self.registry.get("intake"), self.registry.get("documents")
            result, _ = self._priced(session, loan)
            digest = self.inputs_hash(session, loan, result, documents.verified_figures(session, loan.id),
                                      intake.parties(session, loan), intake.properties(session, loan))
            if digest != run.inputs_hash:
                out.append(loan)
        return out

    def _ready_but_open(self, session: Session) -> list[Run]:
        runs = session.scalars(select(Run).where(Run.current.is_(True), Run.decision == "ready")).all()
        return [r for r in runs if any(c.stage == "submission" and c.status in OPEN
                                       for c in self.conditions(session, r.loan_file_id))]

    def checks(self) -> list[Check]:
        def stale(session, now):
            n = len(self._stale(session))
            return CheckResult(n == 0, f"{n} file(s) with findings built on facts that have since changed")

        def rerun(session, now):
            for loan in self._stale(session):
                self.underwrite(session, loan, reason="facts changed", now=now)

        def ready_open(session, now):
            n = len(self._ready_but_open(session))
            return CheckResult(n == 0, f"{n} package(s) marked ready with a submission condition open")

        def reopen(session, now):
            for run in self._ready_but_open(session):
                loan = self._loan(session, run.loan_file_id)
                if loan is not None:
                    self.underwrite(session, loan, reason="ready with open condition", now=now, force=True)

        return [Check("findings_current", stale, remedy=rerun, description="Findings match the file's current facts"),
                Check("ready_means_ready", ready_open, remedy=reopen,
                      description="No package is ready while a submission condition is open")]

    def optimize(self, session: Session, now: datetime) -> list[dict]:
        since = now - timedelta(days=28)
        from tmap.pods.intake.pod import LoanFile
        conds = session.scalars(select(Condition).join(LoanFile, LoanFile.id == Condition.loan_file_id)
                                .where(Condition.opened_at >= since, LoanFile.section.in_(self.sections))).all()
        lender = [c for c in conds if c.origin == "lender" or c.lender_asked]
        misses: dict[str, int] = {}
        for c in conds:
            if c.missed:
                misses[c.code] = misses.get(c.code, 0) + 1
        hits = sum(c.lender_asked for c in conds)
        out = [{"kind": "condition_prediction", "sections": list(self.sections), "window_days": 28, "lender_conditions": len(lender),
                "predicted": hits, "missed": sum(misses.values()),
                "hit_rate_pct": round(100 * hits / len(lender)) if lender else None,
                "missed_by_type": dict(sorted(misses.items(), key=lambda kv: -kv[1]))}]
        for code, n in misses.items():
            if n >= 2:
                out.append({"kind": "proposal", "summary": f"Lenders asked for '{self.text[code]['title']}' {n} times "
                            "without a prediction. Review the playbook rule for when it applies."})
        return out
