"""Outreach pod: email and text sequences, with replies and opt-outs routed back.

Only a sandbox connector exists: it records what would be sent and sends nothing.
A live connector must refuse any template that has no named approver.
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String, Text, UniqueConstraint, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Company, Task, audit, get_setting, set_setting
from tmap.kernel.pod import Check, CheckResult, Pod

STOP_WORDS = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "OPTOUT", "REVOKE"}
MAX_SENDS_PER_TICK = 50
STUCK_AFTER = timedelta(hours=36)  # longer than any overnight or Sunday wait for contact hours
RETRY_AFTER = timedelta(minutes=30)
COMPLAINT_LIMIT, COMPLAINT_MIN_SENT = 0.05, 20
POSTAL_UNSET = "[postal address not set]"
URL_UNSET = "https://example.invalid"
# A message held for a fixable setting (address, web address) is dropped once it is this old: a welcome
# email that arrives weeks late does more harm than good.
HOLD_LIMIT = timedelta(days=3)


def public_base(session, company_id: int) -> str:
    """Where unsubscribe links point: the company setting, else the server's public address."""
    base = get_setting(session, company_id, "public_base_url") or os.environ.get("TMAP_PUBLIC_URL") or URL_UNSET
    return str(base).rstrip("/")


@dataclass(frozen=True)
class Step:
    after: timedelta  # wait after the previous step (or after enrolment for the first)
    template: str


# Which sequence a new pipeline lead joins, by loan section.
SEQUENCES: dict[str, list[Step]] = {
    "new_lead": [Step(timedelta(0), "lead_welcome"), Step(timedelta(days=1), "lead_checkin_sms"),
                 Step(timedelta(days=3), "lead_followup")],
}
SEQUENCE_FOR_SEGMENT = {"investor": "new_lead", "commercial": "new_lead", "consumer": "new_lead"}

# Draft wording, used in the sandbox only. approved_by stays empty until counsel signs off.
DEFAULT_TEMPLATES = [
    ("lead_welcome", "email", "We received your loan request",
     "Hi {first_name},\n\nThanks for reaching out to {company}. We have your request and will call you "
     "shortly to go over the property and the numbers.\n\nIf you would rather pick a time, reply to this "
     "email.\n\n{company}\n{postal_address}\nUnsubscribe: {unsubscribe_url}"),
    ("lead_checkin_sms", "sms", None,
     "{company}: Hi {first_name}, following up on your loan request. Is now a good time to talk? "
     "Reply STOP to opt out."),
    ("lead_followup", "email", "Still looking at financing?",
     "Hi {first_name},\n\nChecking in on the loan request you sent {company}. If the deal is still live, "
     "reply with the property address and we will run the numbers.\n\n{company}\n{postal_address}\n"
     "Unsubscribe: {unsubscribe_url}"),
]


class Template(Base):
    __tablename__ = "outreach_templates"
    __table_args__ = (UniqueConstraint("company_id", "key", "version"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    key: Mapped[str] = mapped_column(String(60))
    version: Mapped[int] = mapped_column(Integer)
    channel: Mapped[str] = mapped_column(String(10))
    subject: Mapped[str | None] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    approved_by: Mapped[str | None] = mapped_column(String(200))


class Enrolment(Base):
    __tablename__ = "outreach_enrolments"
    __table_args__ = (UniqueConstraint("lead_id", "sequence"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    contact_id: Mapped[int] = mapped_column(Integer, index=True)
    lead_id: Mapped[int] = mapped_column(Integer)
    sequence: Mapped[str] = mapped_column(String(60))
    step_index: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(12), default="active")  # active | stopped | done
    stop_reason: Mapped[str | None] = mapped_column(String(60))
    next_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Message(Base):
    __tablename__ = "outreach_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    enrolment_id: Mapped[int | None] = mapped_column(Integer, index=True)
    contact_id: Mapped[int] = mapped_column(Integer, index=True)
    channel: Mapped[str] = mapped_column(String(10))
    to_address: Mapped[str] = mapped_column(String(320), index=True)
    template_key: Mapped[str] = mapped_column(String(60))
    template_version: Mapped[int] = mapped_column(Integer)
    subject: Mapped[str | None] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    headers: Mapped[Any] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(12), default="queued", index=True)
    status_reason: Mapped[str | None] = mapped_column(String(200))
    unsubscribe_token: Mapped[str] = mapped_column(String(64), unique=True)
    queued_at: Mapped[datetime] = mapped_column(UTCDateTime)
    send_after: Mapped[datetime] = mapped_column(UTCDateTime)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    provider_id: Mapped[str | None] = mapped_column(String(120))
    sandbox: Mapped[bool] = mapped_column(Boolean, default=True)


class SandboxConnector:
    """Sends nothing. The stored message is the record of what would have gone out."""

    live = False

    def send(self, message: Message) -> str:
        return f"sandbox-{message.id}"


def validate_template(channel: str, subject: str | None, body: str) -> None:
    if channel == "email":
        if not subject:
            raise ValueError("an email template needs a subject")
        for field in ("{unsubscribe_url}", "{postal_address}"):
            if field not in body:
                raise ValueError(f"an email template must include {field}")
    elif channel == "sms":
        if "STOP" not in body:
            raise ValueError("a text template must say how to opt out (Reply STOP)")
    else:
        raise ValueError(f"unknown channel {channel}")


class OutreachPod(Pod):
    name = "outreach"
    emits = frozenset({"outreach.sent", "outreach.replied", "outreach.unsubscribed"})

    def __init__(self, connector=None) -> None:
        super().__init__()
        self.connector = connector or SandboxConnector()

    def consumes(self):
        return {"lead.created": self.on_lead_created, "lead.stage.changed": self.on_stage_changed,
                "contact.suppressed": self.on_suppressed}

    # -- templates ---------------------------------------------------------
    def template(self, session: Session, company_id: int, key: str) -> Template:
        row = session.scalars(select(Template).where(Template.company_id == company_id, Template.key == key)
                              .order_by(Template.version.desc())).first()
        if row is None:
            default = {t[0]: t for t in DEFAULT_TEMPLATES}.get(key)
            if default is None:
                raise KeyError(f"no template {key}")
            row = self.save_template(session, company_id, key, default[1], default[2], default[3],
                                     approved_by=None, actor="system")
        return row

    def save_template(self, session: Session, company_id: int, key: str, channel: str, subject: str | None,
                      body: str, approved_by: str | None, actor: str) -> Template:
        validate_template(channel, subject, body)
        latest = session.scalar(select(func.max(Template.version)).where(
            Template.company_id == company_id, Template.key == key)) or 0
        row = Template(company_id=company_id, key=key, version=latest + 1, channel=channel, subject=subject,
                       body=body, approved_by=(approved_by or "").strip() or None)
        session.add(row)
        session.flush()
        audit(session, company_id=company_id, actor=actor, entity="template", entity_id=key,
              action="save", before=latest or None, after=row.version)
        return row

    # -- enrolment ---------------------------------------------------------
    def on_lead_created(self, session: Session, event) -> None:
        p = event.payload
        if p.get("route") != "pipeline" or p.get("source") in ("past_client", "partner"):
            return  # past clients and partner referrals are called by a person, not put through the sequence
        sequence = SEQUENCE_FOR_SEGMENT.get(p["segment"])
        if sequence is None or session.scalar(select(func.count()).select_from(Enrolment).where(
                Enrolment.lead_id == p["lead_id"], Enrolment.sequence == sequence)):
            return
        session.add(Enrolment(company_id=event.company_id, contact_id=p["contact_id"], lead_id=p["lead_id"],
                              sequence=sequence, next_at=event.created_at + SEQUENCES[sequence][0].after,
                              created_at=event.created_at))

    def _stop(self, session: Session, where, reason: str) -> int:
        rows = session.scalars(select(Enrolment).where(Enrolment.status == "active", where)).all()
        for e in rows:
            e.status, e.stop_reason, e.next_at = "stopped", reason, None
        return len(rows)

    def _cancel(self, session: Session, where, reason: str) -> int:
        rows = session.scalars(select(Message).where(Message.status == "queued", where)).all()
        for m in rows:
            m.status, m.status_reason = "cancelled", reason
        return len(rows)

    def on_stage_changed(self, session: Session, event) -> None:
        # Once a person has taken the lead on, the automatic sequence stands down.
        if event.payload["to"] != "new":
            lead_id = event.payload["lead_id"]
            ids = session.scalars(select(Enrolment.id).where(Enrolment.lead_id == lead_id)).all()
            self._stop(session, Enrolment.lead_id == lead_id, f"lead moved to {event.payload['to']}")
            if ids:
                self._cancel(session, Message.enrolment_id.in_(ids), "lead moved on")

    def on_suppressed(self, session: Session, event) -> None:
        p = event.payload
        if p.get("contact_id") is not None:
            self._stop(session, Enrolment.contact_id == p["contact_id"], "opted out")
            self._cancel(session, Message.contact_id == p["contact_id"], "opted out")
        if p.get("addresses"):
            self._cancel(session, Message.to_address.in_(p["addresses"]), "opted out")

    # -- sending -----------------------------------------------------------
    def tick(self, session: Session, now: datetime) -> dict:
        return {"queued": self._queue_due(session, now), **self._send_due(session, now)}

    def _paused(self, session: Session, company_id: int) -> list[str]:
        return get_setting(session, company_id, "outreach_paused_sequences", [])

    def _queue_due(self, session: Session, now: datetime) -> int:
        crm, n = self.registry.get("crm"), 0
        due = session.scalars(select(Enrolment).where(Enrolment.status == "active", Enrolment.next_at <= now)
                              .order_by(Enrolment.next_at)).all()
        for e in due:
            if e.sequence in self._paused(session, e.company_id):
                continue
            steps = SEQUENCES[e.sequence]
            contact = crm.contact_card(session, e.contact_id)
            template = self.template(session, e.company_id, steps[e.step_index].template)
            address = contact["email"] if template.channel == "email" else contact["phone"]
            if address:  # a step with nowhere to go is skipped, not failed
                self._queue(session, e, contact, template, address, now)
                n += 1
            e.step_index += 1
            if e.step_index >= len(steps):
                e.status, e.next_at = "done", None
            else:
                e.next_at = now + steps[e.step_index].after
        return n

    def _queue(self, session, enrolment, contact, template, address, now) -> Message:
        token = secrets.token_urlsafe(24)
        base = public_base(session, enrolment.company_id)
        company = session.get(Company, enrolment.company_id).name
        fields = {"first_name": contact["full_name"].split()[0], "company": company,
                  "postal_address": get_setting(session, enrolment.company_id, "company_postal_address",
                                                POSTAL_UNSET),
                  "unsubscribe_url": f"{base}/u/{token}"}
        headers = {}
        if template.channel == "email":
            headers = {"List-Unsubscribe": f"<{base}/api/unsubscribe/{token}>",
                       "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
        message = Message(
            company_id=enrolment.company_id, enrolment_id=enrolment.id, contact_id=contact["id"],
            channel=template.channel, to_address=address, template_key=template.key,
            template_version=template.version, subject=template.subject and template.subject.format(**fields),
            body=template.body.format(**fields), headers=headers, unsubscribe_token=token, queued_at=now,
            send_after=now, sandbox=not self.connector.live)
        session.add(message)
        return message

    def _send_due(self, session: Session, now: datetime) -> dict:
        from tmap.pods.compliance.pod import Decision
        crm, compliance = self.registry.get("crm"), self.registry.get("compliance")
        stats = {"sent": 0, "held": 0, "cancelled": 0}
        session.flush()
        for m in session.scalars(select(Message).where(Message.status == "queued", Message.send_after <= now)
                                 .order_by(Message.send_after, Message.id).limit(MAX_SENDS_PER_TICK)).all():
            contact = crm.contact_card(session, m.contact_id)
            decision = compliance.may_contact(
                session, m.company_id, channel=m.channel, address=m.to_address, contact_id=m.contact_id,
                consent=contact[f"consent_{m.channel}"], state=contact["state"], now=now)
            if decision.allowed and self.connector.live:
                decision = self._live_ready(session, m) or decision
            if not decision.allowed and decision.retry_later and now - m.queued_at > HOLD_LIMIT:
                decision = Decision(False, f"held over {HOLD_LIMIT.days} days: {decision.reason}"[:200])
            if not decision.allowed and decision.retry_later:
                m.send_after, m.status_reason = now + RETRY_AFTER, decision.reason
                stats["held"] += 1
            elif not decision.allowed:
                m.status, m.status_reason = "cancelled", decision.reason
                stats["cancelled"] += 1
            else:
                try:
                    m.provider_id = self.connector.send(m)
                except Exception as exc:  # the connector failed; try again later
                    # Only the error's type and our own SendError text: a library error can carry URLs.
                    from tmap.kernel.messaging import SendError
                    detail = str(exc) if isinstance(exc, SendError) else type(exc).__name__
                    m.send_after, m.status_reason = now + RETRY_AFTER, f"send failed: {detail}"[:200]
                    stats["held"] += 1
                    continue
                m.status, m.sent_at, m.status_reason = "sent", now, None
                stats["sent"] += 1
                self.emit(session, "outreach.sent", {"message_id": m.id, "contact_id": m.contact_id,
                                                     "channel": m.channel, "template": m.template_key},
                          m.company_id)
        return stats

    def _live_ready(self, session: Session, m: Message):
        """Extra conditions that apply only when messages really go out."""
        from tmap.pods.compliance.pod import Decision

        template = session.scalars(select(Template).where(
            Template.company_id == m.company_id, Template.key == m.template_key,
            Template.version == m.template_version)).one()
        if not template.approved_by:
            return Decision(False, "template has no named approver")
        # The address and web address can be fixed after the message was queued: fill them in now,
        # or hold the message (up to HOLD_LIMIT) until the owner sets them.
        postal = get_setting(session, m.company_id, "company_postal_address")
        base = public_base(session, m.company_id)
        if POSTAL_UNSET in m.body and postal:
            m.body = m.body.replace(POSTAL_UNSET, postal)
        if URL_UNSET in m.body + str(m.headers) and base != URL_UNSET:
            m.body = m.body.replace(URL_UNSET, base)
            m.headers = {k: v.replace(URL_UNSET, base) for k, v in (m.headers or {}).items()}
        if POSTAL_UNSET in m.body:
            return Decision(False, "company postal address is not set", retry_later=True)
        if URL_UNSET in m.body or not base.startswith("https://"):
            return Decision(False, "the public web address (https) is not set", retry_later=True)
        return None

    # -- inbound -----------------------------------------------------------
    def unsubscribe(self, session: Session, token: str) -> bool:
        """The link in every email. Opts the person out of every channel."""
        m = session.scalars(select(Message).where(Message.unsubscribe_token == token)).one_or_none()
        if m is None:
            return False
        self._opt_out(session, m.company_id, m.contact_id, "unsubscribe_link")
        return True

    def _opt_out(self, session: Session, company_id: int, contact_id: int, reason: str) -> None:
        contact = self.registry.get("crm").contact_card(session, contact_id)
        self.emit(session, "outreach.unsubscribed",
                  {"contact_id": contact_id, "reason": reason,
                   "addresses": [a for a in (contact["email"], contact["phone"]) if a]}, company_id)

    def record_reply(self, session: Session, company_id: int, from_address: str, text: str,
                     now: datetime | None = None) -> str:
        """An inbound email or text. Returns what was done with it."""
        now = now or utcnow()
        contact = self.registry.get("crm").find_contact(session, company_id, from_address)
        if contact is None:
            return "unknown_sender"
        if text.strip().upper().rstrip(".!") in STOP_WORDS:
            self._opt_out(session, company_id, contact["id"], "stop_keyword")
            return "opted_out"
        self._stop(session, Enrolment.contact_id == contact["id"], "replied")
        self._cancel(session, Message.contact_id == contact["id"], "replied")
        session.add(Task(company_id=company_id, pod=self.name, kind="reply",
                         title=f"Reply from {contact['full_name']}: {text.strip()[:120]}", entity="contact",
                         entity_id=str(contact["id"]), due_at=now + timedelta(minutes=15)))
        self.emit(session, "outreach.replied", {"contact_id": contact["id"], "from": from_address}, company_id)
        return "task_opened"

    def record_bounce(self, session: Session, message_id: int, kind: str) -> None:
        """kind: 'hard' (address does not exist) or 'complaint' (marked as spam)."""
        m = session.get(Message, message_id)
        if m is None or kind not in ("hard", "complaint"):
            raise ValueError("unknown message or bounce kind")
        m.status, m.status_reason = "bounced", kind
        if kind == "complaint":
            self._opt_out(session, m.company_id, m.contact_id, "complaint")
        else:  # only this address is dead; other channels stay open
            self.emit(session, "outreach.unsubscribed", {"contact_id": None, "reason": "hard_bounce",
                                                         "addresses": [m.to_address]}, m.company_id)

    # -- what the compliance pod may ask ----------------------------------
    def queued_to_suppressed(self, session: Session) -> list[Message]:
        from tmap.pods.compliance.pod import Suppression

        by_address = select(Suppression.address).where(Suppression.company_id == Message.company_id)
        by_contact = select(Suppression.contact_id).where(Suppression.company_id == Message.company_id,
                                                          Suppression.contact_id.is_not(None))
        return session.scalars(select(Message).where(
            Message.status == "queued",
            Message.to_address.in_(by_address) | Message.contact_id.in_(by_contact))).all()

    def cancel_queued_to_suppressed(self, session: Session, now: datetime) -> int:
        rows = self.queued_to_suppressed(session)
        for m in rows:
            m.status, m.status_reason = "cancelled", "opted out"
        return len(rows)

    def count_sent_after_opt_out(self, session: Session) -> int:
        from tmap.pods.compliance.pod import Suppression

        return session.scalar(select(func.count()).select_from(Message).join(
            Suppression, (Suppression.company_id == Message.company_id)
            & ((Suppression.address == Message.to_address) | (Suppression.contact_id == Message.contact_id)))
            .where(Message.sent_at > Suppression.created_at))

    # -- self-checks -------------------------------------------------------
    def _complaint_rates(self, session: Session, now: datetime) -> list[tuple[int, str, int, int]]:
        bad = func.sum(func.coalesce((Message.status == "bounced").cast(Integer), 0))
        rows = session.execute(
            select(Enrolment.company_id, Enrolment.sequence, func.count(), bad)
            .join(Message, Message.enrolment_id == Enrolment.id)
            .where(Message.sent_at >= now - timedelta(days=7))
            .group_by(Enrolment.company_id, Enrolment.sequence)).all()
        return [tuple(r) for r in rows]

    def _over_limit(self, session, now):
        return [(c, s) for c, s, sent, bad in self._complaint_rates(session, now)
                if sent >= COMPLAINT_MIN_SENT and bad / sent > COMPLAINT_LIMIT
                and s not in self._paused(session, c)]

    def checks(self) -> list[Check]:
        def stuck(session, now):
            n = session.scalar(select(func.count()).select_from(Message).where(
                Message.status == "queued", Message.queued_at <= now - STUCK_AFTER))
            return CheckResult(n == 0, f"{n} message(s) queued for more than {STUCK_AFTER}")

        def resend(session, now):
            for m in session.scalars(select(Message).where(Message.status == "queued",
                                                           Message.queued_at <= now - STUCK_AFTER)):
                m.send_after = now
            self._send_due(session, now)

        def complaints(session, now):
            over = self._over_limit(session, now)
            return CheckResult(not over, f"bounce or complaint rate over {COMPLAINT_LIMIT:.0%} for: "
                               + ", ".join(s for _, s in over))

        def pause(session, now):
            for company_id, sequence in self._over_limit(session, now):
                set_setting(session, company_id, "outreach_paused_sequences",
                            [*self._paused(session, company_id), sequence], actor="outreach")
                session.add(Task(company_id=company_id, pod=self.name, kind="sequence_paused",
                                 title=f"Sequence {sequence} was paused: too many bounces or complaints. "
                                       "Review the list and wording before resuming.", due_at=now))

        return [
            Check("messages_stuck", stuck, remedy=resend, description="Queued messages go out in time"),
            Check("complaint_rate", complaints, remedy=pause,
                  description="No sequence is over the bounce and complaint limit"),
        ]

    # -- weekly review -----------------------------------------------------
    def optimize(self, session: Session, now: datetime) -> list[dict]:
        rows = session.execute(
            select(Message.template_key, Message.template_version, Message.status, func.count())
            .where(Message.queued_at >= now - timedelta(days=7))
            .group_by(Message.template_key, Message.template_version, Message.status)
            .order_by(Message.template_key, Message.template_version, Message.status)).all()
        stops = session.execute(
            select(Enrolment.stop_reason, func.count()).where(Enrolment.status == "stopped")
            .group_by(Enrolment.stop_reason).order_by(Enrolment.stop_reason)).all()
        findings = [{"kind": "messages_by_template", "window_days": 7, "rows": [list(r) for r in rows]},
                    {"kind": "sequence_stops_by_reason", "rows": [list(r) for r in stops]}]
        unapproved = session.scalars(select(Template.key).where(Template.approved_by.is_(None)).distinct()).all()
        if unapproved:
            findings.append({"kind": "proposal", "detail": "Templates with no named approver cannot be sent "
                             "live: " + ", ".join(sorted(unapproved))})
        for company_id in session.scalars(select(Company.id)):
            if get_setting(session, company_id, "company_postal_address") is None:
                findings.append({"kind": "proposal", "company_id": company_id, "detail":
                                 "Company postal address is not set; live email will be refused until it is."})
        return findings
