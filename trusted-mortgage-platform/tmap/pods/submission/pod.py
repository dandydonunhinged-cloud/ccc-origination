"""Lender submission: sends the package and tracks the lender through to clear to close.

A file can be submitted only when underwriting's current decision, re-checked at the moment of
submission, is "ready": nothing blocks, nothing is unknown, every exception is resolved and every
submission-stage condition is met. The package sent is kept exactly as sent. Lender responses,
approvals (with the actual terms, so pricing estimates can be checked) and conditions are recorded;
a lender condition goes to underwriting, which scores it against its prediction. Clear to close
needs an approval and every condition closed.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from statistics import median
from typing import Any

from sqlalchemy import JSON, ForeignKey, Integer, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Task, audit, get_setting
from tmap.kernel.pod import Check, CheckResult, Pod

DEFAULT_TURN_TIME_HOURS = 48
ACTIVE = ("submitted", "in_review", "approved", "suspended")
OPEN = (*ACTIVE, "clear_to_close")  # still live at the lender, so it can be withdrawn
CHANNELS = ("lender_portal", "email", "api")
RESPONSES = ("in_review", "approved", "suspended", "declined")


class Submission(Base):
    __tablename__ = "submission_submissions"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    lender_id: Mapped[int] = mapped_column(Integer, index=True)
    program_id: Mapped[int | None] = mapped_column(Integer)
    uw_run_id: Mapped[int] = mapped_column(Integer)
    package: Mapped[Any] = mapped_column(JSON)          # exactly what was sent
    status: Mapped[str] = mapped_column(String(16), index=True)
    # submitted | in_review | approved | suspended | declined | withdrawn | clear_to_close
    channel: Mapped[str] = mapped_column(String(16))
    lender_loan_number: Mapped[str | None] = mapped_column(String(60))
    submitted_by: Mapped[str] = mapped_column(String(320))
    submitted_at: Mapped[datetime] = mapped_column(UTCDateTime)
    last_lender_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    first_response_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    approved_terms: Mapped[Any] = mapped_column(JSON, default=dict)  # rate_pct, amount_cents, term_months, expires
    estimate: Mapped[Any] = mapped_column(JSON, default=dict)        # pricing's estimate at submission
    ctc_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    closed_reason: Mapped[str | None] = mapped_column(String(500))


class SubmissionLog(Base):
    __tablename__ = "submission_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    submission_id: Mapped[int] = mapped_column(ForeignKey("submission_submissions.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    note: Mapped[str | None] = mapped_column(String(1000))
    actor: Mapped[str] = mapped_column(String(320))
    at: Mapped[datetime] = mapped_column(UTCDateTime)


class SubmissionPod(Pod):
    name = "submission"
    emits = frozenset({"loan.submitted", "lender.condition.received", "loan.cleared_to_close"})

    def consumes(self):
        return {"loan.package.ready": self.on_package_ready, "loan.ended": self.on_loan_ended}

    def on_loan_ended(self, session: Session, event) -> None:
        sub = session.scalar(select(Submission).where(Submission.loan_file_id == event.payload["loan_file_id"],
                                                      Submission.status.in_(OPEN)))
        if sub is not None:
            self.withdraw(session, sub, actor="submission", now=event.created_at,
                          reason=f"Loan file {event.payload['outcome']}: {event.payload.get('reason') or ''}".strip())
            session.add(Task(company_id=event.company_id, pod=self.name, kind="tell_lender_withdrawn",
                             title=f"Tell the lender that loan file {event.payload['loan_file_id']} is "
                                   f"{event.payload['outcome']} so they close their file",
                             entity="loan_file", entity_id=str(event.payload["loan_file_id"]), due_at=event.created_at))

    def on_package_ready(self, session: Session, event) -> None:
        p = event.payload
        open_task = session.scalar(select(Task).where(Task.kind == "submit_package", Task.entity_id == str(p["loan_file_id"]),
                                                      Task.done_at.is_(None)))
        if open_task is None and self.active(session, p["loan_file_id"]) is None:
            session.add(Task(company_id=event.company_id, pod=self.name, kind="submit_package",
                             title=f"Loan file {p['loan_file_id']} is ready: submit it to the lender",
                             entity="loan_file", entity_id=str(p["loan_file_id"]), due_at=utcnow()))

    def _uw(self, loan_or_section):
        section = getattr(loan_or_section, "section", loan_or_section)
        return self.registry.get("underwriting_consumer" if section == "consumer" else "underwriting_investor")

    # -- submitting ---------------------------------------------------------------------------
    def blockers(self, session: Session, loan) -> list[str]:
        """Why this file cannot be submitted now; empty when it can. Re-checks underwriting first."""
        if loan.status != "completed":
            return ["The application is not completed"]
        uw = self._uw(loan)
        run = uw.underwrite(session, loan, reason="submission check")  # no new run unless inputs changed
        out = []
        if run is None or run.decision != "ready":
            out.append(f"Underwriting decision is {run.decision if run else 'missing'}, not ready")
        findings = uw.findings(session, run.id) if run else []
        out += [f"Unresolved {f.severity}: {f.message}" for f in findings
                if f.severity in ("exception", "condition") and not f.resolved_by]
        out += [f"Open condition: {c.title}" for c in uw.conditions(session, loan.id)
                if c.stage == "submission" and c.status == "open"]
        if self.active(session, loan.id) is not None:
            out.append("The file already has an active submission")
        return out

    def submit(self, session: Session, loan, *, actor: str, channel: str, lender_loan_number: str | None = None,
               now: datetime | None = None) -> Submission:
        if channel not in CHANNELS:
            raise ValueError(f"channel must be one of {', '.join(CHANNELS)}")
        problems = self.blockers(session, loan)
        if problems:
            raise ValueError("Cannot submit: " + "; ".join(problems))
        now = now or utcnow()
        self.registry.get("compliance").require_consumer_licence(session, loan, now.date())
        uw = self._uw(loan)
        run = uw.current_run(session, loan.id)
        estimate = {}
        if run.pricing_result_id:
            from tmap.pods.pricing.pod import PricingResult
            pr = session.get(PricingResult, run.pricing_result_id)
            if pr is not None:
                estimate = {"rate_pct": pr.rate_pct, "monthly_payment_cents": pr.monthly_payment_cents,
                            "compensation_cents": pr.compensation_cents, "amount_cents": loan.requested_amount_cents}
        sub = Submission(company_id=loan.company_id, loan_file_id=loan.id, lender_id=run.lender_id,
                         program_id=run.program_id, uw_run_id=run.id, package=uw.package(session, loan.id),
                         status="submitted", channel=channel,
                         lender_loan_number=(lender_loan_number or "").strip()[:60] or None,
                         submitted_by=actor[:320], submitted_at=now, estimate=estimate)
        session.add(sub)
        session.flush()
        self._log(session, sub, "submitted", f"via {channel}", actor, now)
        for t in session.scalars(select(Task).where(Task.kind == "submit_package", Task.entity_id == str(loan.id),
                                                    Task.done_at.is_(None))):
            t.done_at = now
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="submit", after={"submission_id": sub.id, "lender_id": sub.lender_id})
        self.emit(session, "loan.submitted", {"loan_file_id": loan.id, "submission_id": sub.id,
                                              "lender_id": sub.lender_id}, loan.company_id)
        return sub

    # -- the lender's side ------------------------------------------------------------------------
    def respond(self, session: Session, sub: Submission, *, kind: str, actor: str, note: str = "",
                terms: dict | None = None, now: datetime | None = None) -> Submission:
        if kind not in RESPONSES:
            raise ValueError(f"response must be one of {', '.join(RESPONSES)}")
        if sub.status not in ACTIVE:
            raise ValueError(f"the submission is {sub.status}")
        if kind in ("suspended", "declined") and not note.strip():
            raise ValueError("record the lender's reason")
        now = now or utcnow()
        if kind == "approved":
            sub.approved_terms, sub.approved_at = self._terms(terms or {}), now
        sub.status = kind
        if kind == "declined":
            sub.closed_reason = note.strip()[:500]
        self._touch(sub, now)
        self._log(session, sub, kind, note.strip()[:1000] or None, actor, now)
        audit(session, company_id=sub.company_id, actor=actor, entity="loan_file", entity_id=sub.loan_file_id,
              action=f"lender_{kind}", after={"submission_id": sub.id})
        return sub

    @staticmethod
    def _terms(raw: dict) -> dict:
        out = {}
        try:
            if raw.get("rate_pct") not in (None, ""):
                rate = Decimal(str(raw["rate_pct"]))
                if not 0 < rate < 30:
                    raise ValueError
                out["rate_pct"] = str(rate)
            if raw.get("amount_cents") not in (None, ""):
                out["amount_cents"] = int(raw["amount_cents"])
                if out["amount_cents"] <= 0:
                    raise ValueError
            if raw.get("term_months") not in (None, ""):
                out["term_months"] = int(raw["term_months"])
            if raw.get("expires") not in (None, ""):
                out["expires"] = datetime.fromisoformat(str(raw["expires"])).date().isoformat()
        except (InvalidOperation, ValueError, TypeError):
            raise ValueError("the approved terms are not valid numbers and dates") from None
        if "rate_pct" not in out or "amount_cents" not in out:
            raise ValueError("an approval needs the approved rate and amount")
        return out

    def lender_condition(self, session: Session, sub: Submission, *, code: str, text: str, actor: str,
                         now: datetime | None = None) -> None:
        if sub.status not in ACTIVE:
            raise ValueError(f"the submission is {sub.status}")
        if not text.strip():
            raise ValueError("record what the lender asked for")
        now = now or utcnow()
        self._touch(sub, now)
        self._log(session, sub, "condition", f"{code}: {text.strip()}"[:1000], actor, now)
        self.emit(session, "lender.condition.received",
                  {"loan_file_id": sub.loan_file_id, "submission_id": sub.id, "lender_id": sub.lender_id,
                   "code": code, "text": text.strip()[:500], "actor": actor[:320]}, sub.company_id)

    def clear_to_close(self, session: Session, sub: Submission, *, actor: str,
                       now: datetime | None = None) -> Submission:
        if sub.status != "approved":
            raise ValueError("only an approved submission can be cleared to close")
        from tmap.pods.intake.pod import LoanFile
        uw = self._uw(session.get(LoanFile, sub.loan_file_id))
        # The lender's conditions must be cleared by the lender (or waived); our own closing items
        # (appraisal, title, insurance...) must at least be in hand.
        open_ = [c.title for c in uw.conditions(session, sub.loan_file_id)
                 if ((c.origin == "lender" or c.lender_asked) and c.status in ("open", "satisfied"))
                 or (c.stage == "closing" and c.status == "open")]
        if open_:
            raise ValueError("Conditions still open: " + "; ".join(open_))
        expires = (sub.approved_terms or {}).get("expires")
        now = now or utcnow()
        if expires and expires < now.date().isoformat():
            raise ValueError(f"the approval expired on {expires}; ask the lender to extend it")
        sub.status, sub.ctc_at = "clear_to_close", now
        self._touch(sub, now)
        self._log(session, sub, "clear_to_close", None, actor, now)
        audit(session, company_id=sub.company_id, actor=actor, entity="loan_file", entity_id=sub.loan_file_id,
              action="clear_to_close", after={"submission_id": sub.id})
        self.emit(session, "loan.cleared_to_close", {"loan_file_id": sub.loan_file_id, "submission_id": sub.id,
                                                     "lender_id": sub.lender_id, "terms": sub.approved_terms,
                                                     "at": (now or utcnow()).isoformat()},
                  sub.company_id)
        return sub

    def withdraw(self, session: Session, sub: Submission, *, actor: str, reason: str,
                 now: datetime | None = None) -> None:
        if sub.status not in OPEN:
            raise ValueError(f"the submission is {sub.status}")
        if not reason.strip():
            raise ValueError("say why it is withdrawn")
        now = now or utcnow()
        sub.status, sub.closed_reason = "withdrawn", reason.strip()[:500]
        self._log(session, sub, "withdrawn", sub.closed_reason, actor, now)

    def _touch(self, sub: Submission, now: datetime) -> None:
        sub.last_lender_at = now
        sub.first_response_at = sub.first_response_at or now

    def _log(self, session, sub, kind, note, actor, now) -> None:
        session.add(SubmissionLog(submission_id=sub.id, kind=kind, note=note, actor=actor[:320], at=now))

    # -- reads ---------------------------------------------------------------------------------
    def active(self, session: Session, loan_id: int) -> Submission | None:
        return session.scalar(select(Submission).where(Submission.loan_file_id == loan_id,
                                                       Submission.status.in_(ACTIVE)))

    def submissions(self, session: Session, loan_id: int) -> list[Submission]:
        return session.scalars(select(Submission).where(Submission.loan_file_id == loan_id)
                               .order_by(Submission.id)).all()

    def log(self, session: Session, sub_id: int) -> list[SubmissionLog]:
        return session.scalars(select(SubmissionLog).where(SubmissionLog.submission_id == sub_id)
                               .order_by(SubmissionLog.id)).all()

    def turn_time(self, session: Session, sub: Submission) -> timedelta:
        times = get_setting(session, sub.company_id, "lender_turn_time_hours", {}) or {}
        return timedelta(hours=int(times.get(str(sub.lender_id), DEFAULT_TURN_TIME_HOURS)))

    # -- self-checks -------------------------------------------------------------------------------
    def _overdue(self, session: Session, now: datetime) -> list[Submission]:
        tasked = set(session.scalars(select(Task.entity_id).where(Task.kind == "lender_follow_up",
                                                                  Task.done_at.is_(None))))
        out = []
        for sub in session.scalars(select(Submission).where(Submission.status.in_(("submitted", "in_review",
                                                                                     "suspended")))):
            since = sub.last_lender_at or sub.submitted_at
            if since + self.turn_time(session, sub) <= now and str(sub.id) not in tasked:
                out.append(sub)
        return out

    def checks(self) -> list[Check]:
        def overdue(session, now):
            n = len(self._overdue(session, now))
            return CheckResult(n == 0, f"{n} submission(s) with no lender response past the lender's turn time")

        def follow_up(session, now):
            for sub in self._overdue(session, now):
                session.add(Task(company_id=sub.company_id, pod=self.name, kind="lender_follow_up",
                                 title=f"Follow up with the lender on submission {sub.id} (loan file {sub.loan_file_id})",
                                 entity="submission", entity_id=str(sub.id), due_at=now))

        return [Check("lender_turn_time", overdue, remedy=follow_up,
                      description="A lender silent past its turn time gets a follow-up task")]

    def optimize(self, session: Session, now: datetime) -> list[dict]:
        since = now - timedelta(days=90)
        subs = session.scalars(select(Submission).where(Submission.submitted_at >= since)).all()
        rows: dict[int, dict] = {}
        for s in subs:
            r = rows.setdefault(s.lender_id, {"lender_id": s.lender_id, "submitted": 0, "first_response": [],
                                              "to_approval": [], "to_ctc": [], "conditions": 0, "rate_gap": []})
            r["submitted"] += 1
            if s.first_response_at:
                r["first_response"].append((s.first_response_at - s.submitted_at).total_seconds() / 3600)
            if s.approved_at:
                r["to_approval"].append((s.approved_at - s.submitted_at).total_seconds() / 3600)
            if s.ctc_at:
                r["to_ctc"].append((s.ctc_at - s.submitted_at).total_seconds() / 3600)
            r["conditions"] += sum(1 for x in self.log(session, s.id) if x.kind == "condition")
            est, act = (s.estimate or {}).get("rate_pct"), (s.approved_terms or {}).get("rate_pct")
            if est and act:
                r["rate_gap"].append(float(Decimal(act) - Decimal(est)))
        out = []
        for r in rows.values():
            out.append({"lender_id": r["lender_id"], "submitted": r["submitted"],
                        "median_hours_to_first_response": _med(r["first_response"]),
                        "median_hours_to_approval": _med(r["to_approval"]),
                        "median_hours_to_ctc": _med(r["to_ctc"]),
                        "conditions_per_file": round(r["conditions"] / r["submitted"], 1),
                        "avg_rate_gap_pct": round(sum(r["rate_gap"]) / len(r["rate_gap"]), 3) if r["rate_gap"] else None})
        report = [{"kind": "lender_performance", "window_days": 90, "rows": sorted(out, key=lambda x: x["lender_id"])}]
        for r in out:
            if r["avg_rate_gap_pct"] is not None and abs(r["avg_rate_gap_pct"]) >= 0.25:
                report.append({"kind": "proposal", "summary": f"Lender {r['lender_id']}: approved rates differ from "
                               f"our estimates by {r['avg_rate_gap_pct']:+.3f}% on average. Re-verify its rate sheet."})
        return report


def _med(xs: list[float]) -> float | None:
    return round(median(xs), 1) if xs else None
