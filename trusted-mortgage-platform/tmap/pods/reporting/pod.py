"""Reporting: HMDA (Regulation C) data for every application the company decides as the lender.

A broker that sends the file to a lender for the credit decision does not report it; the lender does. Once the
company closes in its own name (the mini-correspondent channel) the application is the company's to report.
Every file starts as "pending channel"; funding settles it. Files that end without funding (denied, withdrawn,
incomplete, approved but not accepted) are reportable when the company made, or would have made, the decision:
staff record that with the action taken.

Applicant demographics are collected as the applicant gives them, with "I do not wish to provide" always
offered, and the method of collection recorded. They are never used in any decision and are kept apart from
the loan file: no other pod reads them.

Codes follow the FFIEC filing instructions. The export is a review file with field names, not the FFIEC
submission format; the filing itself is prepared from it once the company is a HMDA reporter.
"""
from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import JSON, ForeignKey, Integer, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Task, audit
from tmap.kernel.pod import Check, CheckResult, Pod

SOURCE = "12 CFR part 1003 (Regulation C) and the FFIEC Filing Instructions Guide"
ACTIONS = {1: "Loan originated", 2: "Application approved but not accepted", 3: "Application denied",
           4: "Application withdrawn by applicant", 5: "File closed for incompleteness", 6: "Purchased loan",
           7: "Preapproval request denied", 8: "Preapproval request approved but not accepted"}
DENIAL_REASONS = {1: "Debt-to-income ratio", 2: "Employment history", 3: "Credit history", 4: "Collateral",
                  5: "Insufficient cash", 6: "Unverifiable information", 7: "Credit application incomplete",
                  8: "Mortgage insurance denied", 9: "Other"}
ETHNICITY = {1: "Hispanic or Latino", 11: "Mexican", 12: "Puerto Rican", 13: "Cuban",
             14: "Other Hispanic or Latino", 2: "Not Hispanic or Latino",
             3: "Information not provided by applicant in mail, internet, or telephone application"}
RACE = {1: "American Indian or Alaska Native", 2: "Asian", 21: "Asian Indian", 22: "Chinese", 23: "Filipino",
        24: "Japanese", 25: "Korean", 26: "Vietnamese", 27: "Other Asian", 3: "Black or African American",
        4: "Native Hawaiian or Other Pacific Islander", 41: "Native Hawaiian", 42: "Guamanian or Chamorro",
        43: "Samoan", 44: "Other Pacific Islander", 5: "White",
        6: "Information not provided by applicant in mail, internet, or telephone application"}
SEX = {1: "Male", 2: "Female", 3: "Information not provided by applicant in mail, internet, or telephone application",
       6: "Applicant selected both male and female"}
NOT_PROVIDED = {"ethnicity": 3, "race": 6, "sex": 3}
METHODS = {1: "Collected on the basis of visual observation or surname", 2: "Not collected on that basis"}
LOAN_TYPE = {"conventional": 1, "fha": 2, "va": 3, "usda": 4}
PURPOSE = {"purchase": 1, "home_improvement": 2, "refinance": 31, "cash_out": 32, "construction": 4}
OCCUPANCY = {"primary": 1, "second_home": 2, "investment": 3}
FINAL_AFTER_DAYS = 30
APPLICANT_ROLES = ("borrower", "co_borrower")


class HmdaRecord(Base):
    __tablename__ = "reporting_hmda"
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    application_date: Mapped[date] = mapped_column()
    status: Mapped[str] = mapped_column(String(16), default="pending_channel", index=True)
    # pending_channel | reportable | not_reportable
    reason: Mapped[str | None] = mapped_column(String(200))
    action: Mapped[int | None] = mapped_column(Integer)
    action_date: Mapped[date | None] = mapped_column()
    denial_reasons: Mapped[Any] = mapped_column(JSON, default=list)
    denial_other: Mapped[str | None] = mapped_column(String(255))  # the free text HMDA requires for reason 9
    closed_on: Mapped[date | None] = mapped_column()
    purchaser_type: Mapped[int | None] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Demographics(Base):
    """One applicant's own answers. Separate from the loan file and read by no other pod."""
    __tablename__ = "reporting_demographics"
    id: Mapped[int] = mapped_column(primary_key=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("reporting_hmda.loan_file_id"), index=True)
    party_id: Mapped[int] = mapped_column(Integer)
    ethnicity: Mapped[Any] = mapped_column(JSON)
    ethnicity_other: Mapped[str | None] = mapped_column(String(100))
    race: Mapped[Any] = mapped_column(JSON)
    race_other: Mapped[str | None] = mapped_column(String(100))
    sex: Mapped[Any] = mapped_column(JSON)
    method_ethnicity: Mapped[int] = mapped_column(Integer)
    method_race: Mapped[int] = mapped_column(Integer)
    method_sex: Mapped[int] = mapped_column(Integer)
    recorded_by: Mapped[str] = mapped_column(String(320))
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime)


def _codes(values, allowed: dict, what: str, limit: int) -> list[int]:
    try:
        codes = [int(v) for v in values or []]
    except (TypeError, ValueError):
        raise ValueError(f"{what}: unknown answer") from None
    if not codes:
        raise ValueError(f"{what}: choose at least one answer, or 'not provided'")
    if len(codes) > limit or len(set(codes)) != len(codes):
        raise ValueError(f"{what}: at most {limit} different answers")
    bad = [c for c in codes if c not in allowed]
    if bad:
        raise ValueError(f"{what}: unknown answer {bad[0]}")
    return codes


class ReportingPod(Pod):
    name = "reporting"
    emits = frozenset()

    def consumes(self):
        return {"loan.application.started": self.on_started, "loan.closed": self.on_closed,
                "loan.funded": self.on_funded, "loan.ended": self.on_ended}

    # The HMDA action each way a file can end without funding.
    ENDED_ACTION = {"withdrawn": 4, "incomplete": 5, "denied": 3}

    def on_ended(self, session: Session, event) -> None:
        """Record what can be decided by rule; hand a person what cannot.

        A file withdrawn or closed as incomplete before any lender saw it was decided here, so the action is
        recorded. Once a lender was involved, who reports it depends on who would have made the decision, so a
        person records it. A denial always needs its reasons from a person, and starts the adverse action clock.
        """
        from tmap.pods.intake.pod import LoanFile
        p = event.payload
        loan = session.get(LoanFile, p["loan_file_id"])
        rec = self.get(session, loan.id) or self._ensure(session, loan)
        if rec.action is not None:
            return
        ended_on = date.fromisoformat(p["ended_on"])
        action = self.ENDED_ACTION[p["outcome"]]
        from tmap.pods.submission.pod import Submission
        submitted = session.scalar(select(Submission.id).where(Submission.loan_file_id == loan.id).limit(1))
        if action in (4, 5) and not submitted:
            self.record_action(session, loan, action=action, action_date=max(ended_on, rec.application_date),
                               actor="reporting", note=p.get("reason") or "")
            return
        name = {3: "denied", 4: "withdrawn", 5: "closed for incompleteness"}[action]
        self._task(session, rec, "hmda_action", f"Record the HMDA action for this {name} file"
                   + (" with its denial reasons" if action == 3 else " and whether we or the lender decided it"),
                   loan.ended_at or event.created_at)
        if action == 3:
            session.add(Task(company_id=loan.company_id, pod=self.name, kind="adverse_action_notice",
                             title="Send the adverse action notice (Regulation B: within 30 days of the decision), "
                                   "with the principal reasons and the ECOA notice",
                             entity="loan_file", entity_id=str(loan.id),
                             due_at=(loan.ended_at or event.created_at) + timedelta(days=30)))

    def get(self, session: Session, loan_id: int) -> HmdaRecord | None:
        return session.get(HmdaRecord, loan_id)

    def _dwelling_purpose(self, session: Session, loan) -> str | None:
        """Why the file is outside HMDA whatever the channel, or None if it is inside."""
        props = self.registry.get("intake").properties(session, loan)
        typed = [p.property_type for p in props if p.property_type]
        if typed and all(k in ("retail", "office", "industrial", "land", "mixed_use_commercial") for k in typed):
            return "not secured by a dwelling"
        return None

    def on_started(self, session: Session, event) -> None:
        from tmap.pods.intake.pod import LoanFile
        loan = session.get(LoanFile, event.payload["loan_file_id"])
        if loan is None or self.get(session, loan.id):
            return
        session.add(HmdaRecord(loan_file_id=loan.id, company_id=loan.company_id,
                               application_date=event.created_at.date(), updated_at=utcnow()))

    def _ensure(self, session: Session, loan) -> HmdaRecord:
        rec = self.get(session, loan.id)
        if rec is None:
            rec = HmdaRecord(loan_file_id=loan.id, company_id=loan.company_id,
                             application_date=loan.created_at.date(), updated_at=utcnow())
            session.add(rec)
            session.flush()
        return rec

    def on_closed(self, session: Session, event) -> None:
        from tmap.pods.intake.pod import LoanFile
        loan = session.get(LoanFile, event.payload["loan_file_id"])
        if loan is not None:
            self._ensure(session, loan).closed_on = date.fromisoformat(event.payload["closed_on"])

    def on_funded(self, session: Session, event) -> None:
        from tmap.pods.intake.pod import LoanFile
        p = event.payload
        loan = session.get(LoanFile, p["loan_file_id"])
        if loan is None:
            return
        rec = self._ensure(session, loan)
        outside = self._dwelling_purpose(session, loan)
        if outside:
            rec.status, rec.reason = "not_reportable", outside
        elif p["channel"] == "brokered":
            rec.status, rec.reason = "not_reportable", "brokered: the lender made the credit decision and reports it"
        else:
            rec.status, rec.reason = "reportable", f"closed in the company's name ({p['channel']})"
            rec.action, rec.action_date = 1, rec.closed_on or date.fromisoformat(p["funded_on"])
        rec.updated_at = utcnow()

    # -- staff ------------------------------------------------------------------------------------
    def record_action(self, session: Session, loan, *, action: int, action_date: date, actor: str,
                      denial_reasons: list[int] | None = None, company_decided: bool = True,
                      note: str = "") -> HmdaRecord:
        """The final action on a file that did not fund through us. `company_decided` is whether the company made
        (or would have made) the credit decision; if not, the lender reports it."""
        rec = self._ensure(session, loan)
        if rec.action == 1:
            raise ValueError("the loan was originated; its action is settled")
        if action not in ACTIONS or action in (1, 6):
            raise ValueError("choose the final action for a file that did not fund")
        if action_date < rec.application_date:
            raise ValueError("the action date cannot be before the application")
        reasons = [int(r) for r in (denial_reasons or [])]
        if action in (3, 7):
            if not 1 <= len(reasons) <= 4 or any(r not in DENIAL_REASONS for r in reasons):
                raise ValueError("a denial needs one to four reasons")
            if 9 in reasons and len(note.strip()) < 5:
                raise ValueError("describe the 'other' denial reason")
        elif reasons:
            raise ValueError("denial reasons are given only for a denial")
        rec.action, rec.action_date, rec.denial_reasons = action, action_date, reasons
        rec.denial_other = note.strip()[:255] if 9 in reasons else None
        outside = self._dwelling_purpose(session, loan)
        if outside:
            rec.status, rec.reason = "not_reportable", outside
        elif company_decided:
            rec.status, rec.reason = "reportable", "the company made the credit decision"
        else:
            rec.status, rec.reason = "not_reportable", "the lender made the credit decision and reports it"
        rec.updated_at = utcnow()
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="hmda_action", after={"action": action, "status": rec.status})
        for t in session.scalars(select(Task).where(Task.kind == "hmda_action", Task.entity_id == str(loan.id),
                                                    Task.done_at.is_(None))):
            t.done_at = utcnow()
        return rec

    def record_demographics(self, session: Session, loan, *, party_id: int, ethnicity: list, race: list, sex: list,
                            method_ethnicity: int, method_race: int, method_sex: int, actor: str,
                            ethnicity_other: str = "", race_other: str = "", now: datetime | None = None
                            ) -> Demographics:
        """As the applicant answered. 'Not provided' cannot be combined with another answer."""
        party = next((p for p in self.registry.get("intake").parties(session, loan) if p.id == party_id), None)
        if party is None or party.role not in APPLICANT_ROLES:
            raise ValueError("demographics are recorded for the borrower and co-borrower only")
        eth = _codes(ethnicity, ETHNICITY, "Ethnicity", 5)
        rac = _codes(race, RACE, "Race", 5)
        sx = _codes(sex, SEX, "Sex", 1)  # one code; 6 already means "selected both male and female"
        for what, codes in (("ethnicity", eth), ("race", rac), ("sex", sx)):
            if NOT_PROVIDED[what] in codes and len(codes) > 1:
                raise ValueError(f"{what.title()}: 'not provided' cannot be combined with another answer")
        for m in (method_ethnicity, method_race, method_sex):
            if m not in METHODS:
                raise ValueError("say how the answers were collected")
        if 1 in (method_ethnicity, method_race, method_sex) and any(
                NOT_PROVIDED[w] in c for w, c in (("ethnicity", eth), ("race", rac), ("sex", sx))):
            raise ValueError("answers collected by visual observation are recorded, not 'not provided'")
        self._ensure(session, loan)
        row = session.scalar(select(Demographics).where(Demographics.loan_file_id == loan.id,
                                                        Demographics.party_id == party_id))
        row = row or Demographics(loan_file_id=loan.id, party_id=party_id)
        row.ethnicity, row.race, row.sex = eth, rac, sx
        row.ethnicity_other = ethnicity_other.strip()[:100] or None
        row.race_other = race_other.strip()[:100] or None
        row.method_ethnicity, row.method_race, row.method_sex = method_ethnicity, method_race, method_sex
        row.recorded_by, row.recorded_at = actor[:320], now or utcnow()
        session.add(row)
        session.flush()
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="hmda_demographics", after={"party_id": party_id})   # the answers are not copied to the log
        return row

    def missing(self, session: Session, loan) -> list[str]:
        """What a reportable record still lacks."""
        rec = self.get(session, loan.id)
        if rec is None or rec.status != "reportable":
            return []
        out = []
        if rec.action is None:
            out.append("Action taken")
        intake = self.registry.get("intake")
        have = {d.party_id for d in session.scalars(select(Demographics).where(Demographics.loan_file_id == loan.id))}
        for p in intake.parties(session, loan):
            if p.role in APPLICANT_ROLES and p.id not in have:
                out.append(f"Ethnicity, race and sex for {p.full_name}")
        props = intake.properties(session, loan)
        if not any(p.state and p.zip for p in props):
            out.append("Property state and ZIP code")
        if loan.purpose not in PURPOSE:
            out.append("Loan purpose")
        return out

    def export(self, session: Session, company_id: int, year: int) -> str:
        """Review file of reportable records whose action date falls in the year."""
        from tmap.pods.intake.pod import LoanFile
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["loan_file_id", "application_date", "loan_type", "loan_purpose", "occupancy", "loan_amount",
                    "action_taken", "action_taken_date", "state", "zip", "units", "applicant_ethnicity",
                    "applicant_race", "applicant_sex", "co_applicant_ethnicity", "co_applicant_race",
                    "co_applicant_sex", "denial_reasons", "denial_other", "business_purpose"])
        rows = session.scalars(select(HmdaRecord).where(HmdaRecord.company_id == company_id,
                                                        HmdaRecord.status == "reportable")).all()
        intake = self.registry.get("intake")
        for rec in rows:
            if rec.action_date is None or rec.action_date.year != year:
                continue
            loan = session.get(LoanFile, rec.loan_file_id)
            props = intake.properties(session, loan)
            prop = props[0] if props else None
            demo = {d.party_id: d for d in session.scalars(select(Demographics).where(
                Demographics.loan_file_id == loan.id))}
            applicants = [p for p in intake.parties(session, loan) if p.role in APPLICANT_ROLES]

            def cols(i):
                d = demo.get(applicants[i].id) if i < len(applicants) else None
                if d is None:
                    return ["", "", ""] if i < len(applicants) else ["4", "7", "4"]   # 4/7/4: no co-applicant
                return [";".join(map(str, d.ethnicity)), ";".join(map(str, d.race)), ";".join(map(str, d.sex))]

            loan_type = (loan.loan_type or "").lower()
            w.writerow([loan.id, rec.application_date.isoformat(), LOAN_TYPE.get(loan_type, 1),
                        PURPOSE.get(loan.purpose or "", ""), OCCUPANCY.get(prop.occupancy if prop else "", ""),
                        (loan.requested_amount_cents or 0) // 100, rec.action, rec.action_date.isoformat(),
                        prop.state if prop else "", prop.zip if prop else "", prop.units if prop else "",
                        *cols(0), *cols(1), ";".join(map(str, rec.denial_reasons or [])) or "10",
                        rec.denial_other or "", 2 if loan.section == "consumer" else 1])
        return buf.getvalue()

    # -- self-checks ------------------------------------------------------------------------------
    def _undecided(self, session: Session, today: date) -> list[HmdaRecord]:
        """Files withdrawn in intake more than 30 days ago with no action recorded."""
        from tmap.pods.intake.pod import LoanFile
        rows = session.scalars(select(HmdaRecord).where(HmdaRecord.action.is_(None))).all()
        out = []
        for rec in rows:
            loan = session.get(LoanFile, rec.loan_file_id)
            if loan.status in ("withdrawn", "denied", "incomplete") and \
                    loan.last_activity_at.date() <= today - timedelta(days=FINAL_AFTER_DAYS):
                out.append(rec)
        return out

    def _incomplete(self, session: Session) -> list[tuple[HmdaRecord, list[str]]]:
        from tmap.pods.intake.pod import LoanFile
        out = []
        for rec in session.scalars(select(HmdaRecord).where(HmdaRecord.status == "reportable")):
            gaps = self.missing(session, session.get(LoanFile, rec.loan_file_id))
            if gaps:
                out.append((rec, gaps))
        return out

    def checks(self) -> list[Check]:
        def undecided(session, now):
            n = len(self._undecided(session, now.date()))
            return CheckResult(n == 0, f"{n} ended file(s) with no HMDA action recorded")

        def undecided_tasks(session, now):
            for rec in self._undecided(session, now.date()):
                self._task(session, rec, "hmda_action", "Record the final action taken for HMDA (withdrawn, "
                           "denied, incomplete, or approved but not accepted)", now)

        def complete(session, now):
            n = len(self._incomplete(session))
            return CheckResult(n == 0, f"{n} reportable record(s) missing data")

        def complete_tasks(session, now):
            for rec, gaps in self._incomplete(session):
                self._task(session, rec, "hmda_missing", "HMDA data missing: " + "; ".join(gaps)[:250], now)

        return [Check("hmda_actions_recorded", undecided, remedy=undecided_tasks,
                      description="Every file that ended has its final action recorded within 30 days"),
                Check("hmda_complete", complete, remedy=complete_tasks,
                      description="Every reportable record has its required data")]

    def _task(self, session: Session, rec: HmdaRecord, kind: str, title: str, now: datetime) -> None:
        if session.scalar(select(Task).where(Task.kind == kind, Task.entity_id == str(rec.loan_file_id),
                                             Task.done_at.is_(None))) is None:
            session.add(Task(company_id=rec.company_id, pod=self.name, kind=kind, title=title[:300],
                             entity="loan_file", entity_id=str(rec.loan_file_id), due_at=now))

    def optimize(self, session: Session, now: datetime) -> list[dict]:
        rows = session.scalars(select(HmdaRecord).where(HmdaRecord.status == "reportable",
                                                        HmdaRecord.action_date >= (now - timedelta(days=28)).date())
                               ).all()
        by_action: dict[str, int] = {}
        for r in rows:
            by_action[ACTIONS.get(r.action, "none")] = by_action.get(ACTIONS.get(r.action, "none"), 0) + 1
        demo = session.scalars(select(Demographics)).all()
        not_given = sum(1 for d in demo if NOT_PROVIDED["race"] in (d.race or []))
        return [{"kind": "hmda", "window_days": 28, "by_action": by_action,
                 "race_not_provided_pct": round(100 * not_given / len(demo), 1) if demo else None}]
