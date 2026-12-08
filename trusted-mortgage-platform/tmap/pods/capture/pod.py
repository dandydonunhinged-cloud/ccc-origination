"""Capture pod: takes inbound leads from any public channel and publishes them."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import JSON, Boolean, ForeignKey, String, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Event
from tmap.kernel.pod import Check, CheckResult, Pod

CONSENT_TEXT_VERSION = "2026-12-draft"  # wording is set and versioned by the compliance pod
DUPLICATE_WINDOW = timedelta(minutes=10)
Segment = Literal["investor", "commercial", "consumer"]
CreditRange = Literal["740+", "700-739", "660-699", "620-659", "below-620", "unknown"]


class LeadIn(BaseModel):
    full_name: str = Field(min_length=1, max_length=200)
    email: EmailStr
    phone: str | None = Field(default=None, max_length=40)
    state: str | None = Field(default=None, max_length=2)
    segment: Segment
    purpose: str | None = Field(default=None, max_length=60)
    credit_range: CreditRange = "unknown"
    message: str | None = Field(default=None, max_length=2000)
    source: str = Field(default="web", max_length=60)
    referral_code: str | None = Field(default=None, max_length=60)
    consent_email: bool = False
    consent_sms: bool = False
    website: str | None = None  # hidden field; people leave it empty, bots fill it

    @field_validator("state")
    @classmethod
    def _state(cls, v):
        if v is None or v == "":
            return None
        v = v.strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", v):
            raise ValueError("state must be a two-letter code")
        return v

    @field_validator("full_name")
    @classmethod
    def _name(cls, v):
        return " ".join(v.split())


def normalize_phone(raw: str | None) -> str | None:
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return f"+1{digits}" if len(digits) == 10 else None


class LeadSubmission(Base):
    __tablename__ = "capture_submissions"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    status: Mapped[str] = mapped_column(String(12))  # accepted | duplicate | rejected
    email: Mapped[str] = mapped_column(String(320), index=True)
    phone: Mapped[str | None] = mapped_column(String(20))
    source: Mapped[str] = mapped_column(String(60))
    ip: Mapped[str | None] = mapped_column(String(64))
    consent_email: Mapped[bool] = mapped_column(Boolean, default=False)
    consent_sms: Mapped[bool] = mapped_column(Boolean, default=False)
    consent_text_version: Mapped[str] = mapped_column(String(40))
    data: Mapped[Any] = mapped_column(JSON)
    event_id: Mapped[int | None] = mapped_column(ForeignKey("events.id"))


class CapturePod(Pod):
    name = "capture"
    emits = frozenset({"lead.captured"})

    def submit(self, session: Session, company_id: int, lead: LeadIn, ip: str | None = None,
               now: datetime | None = None, consent_text_version: str | None = None) -> LeadSubmission:
        """`consent_text_version` names the exact consent wording the person was shown."""
        now = now or utcnow()
        email = lead.email.lower()
        sub = LeadSubmission(
            company_id=company_id, received_at=now, email=email, phone=normalize_phone(lead.phone),
            source=lead.source, ip=ip, consent_email=lead.consent_email,
            consent_sms=lead.consent_sms, consent_text_version=(consent_text_version or CONSENT_TEXT_VERSION)[:40],
            data=lead.model_dump(exclude={"website"}), status="accepted",
        )
        if lead.website:
            sub.status = "rejected"
        elif session.scalar(
            select(func.count()).select_from(LeadSubmission).where(
                LeadSubmission.company_id == company_id, LeadSubmission.email == email,
                LeadSubmission.status == "accepted", LeadSubmission.received_at >= now - DUPLICATE_WINDOW)
        ):
            sub.status = "duplicate"
        session.add(sub)
        session.flush()
        if sub.status == "accepted":
            self._publish(session, sub)
        return sub

    def _publish(self, session: Session, sub: LeadSubmission) -> Event:
        payload = dict(sub.data, email=sub.email, phone=sub.phone, submission_id=sub.id,
                       consent_email=sub.consent_email, consent_sms=sub.consent_sms,
                       received_at=sub.received_at.isoformat())
        event = self.emit(session, "lead.captured", payload, sub.company_id)
        sub.event_id = event.id
        return event

    # -- self-checks -------------------------------------------------------
    @staticmethod
    def _unpublished(session, now):
        return session.scalars(select(LeadSubmission).where(
            LeadSubmission.status == "accepted", LeadSubmission.event_id.is_(None),
            LeadSubmission.received_at <= now - timedelta(minutes=1))).all()

    def checks(self) -> list[Check]:
        def check(session, now):
            n = len(self._unpublished(session, now))
            return CheckResult(n == 0, f"{n} accepted submissions were never published")

        def remedy(session, now):
            for sub in self._unpublished(session, now):
                self._publish(session, sub)

        return [Check("unpublished_submissions", check, remedy,
                      "Every accepted submission must have produced a lead.captured event.")]

    def optimize(self, session, now):
        since = now - timedelta(days=7)
        rows = session.execute(
            select(LeadSubmission.source, LeadSubmission.status, func.count())
            .where(LeadSubmission.received_at >= since)
            .group_by(LeadSubmission.source, LeadSubmission.status)).all()
        return [{"kind": "submissions_by_source", "rows": [list(r) for r in rows]}]
