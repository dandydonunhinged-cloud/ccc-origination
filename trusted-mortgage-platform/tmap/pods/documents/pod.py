"""Documents pod: the checklist for each loan file, private storage of uploads, AI reading of facts,
and a person confirming each fact before it counts.

Flow: a completed application gets its checklist. An upload is checked (type by content, size,
no active content), encrypted and stored, and attached to a checklist item. The worker reads it:
text is pulled from the PDF, the AI layer proposes the document type's facts, and rules flag what
looks wrong (an old statement, a name that matches no one on the file, an expired ID, rent far from
what was stated). A person confirms or corrects each fact. Confirmed facts are published; pricing
uses them in place of stated figures. When every required item is accepted, the checklist is complete.
"""
from __future__ import annotations

import io
import re
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel import ai, storage
from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Task, audit
from tmap.kernel.pod import Check, CheckResult, Pod
from tmap.pods.documents.rules import DOC_TYPES, PROPERTY_TARGETS, Item, build_checklist, extraction_prompt

READ_STUCK_AFTER = timedelta(minutes=15)
CONFIRM_WITHIN = timedelta(days=1)
STATEMENT_MAX_AGE = timedelta(days=60)
RENT_TOLERANCE = 0.10
MIN_TEXT = 40  # below this a PDF is treated as a scan with no text layer


class Requirement(Base):
    __tablename__ = "documents_requirements"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    code: Mapped[str] = mapped_column(String(40))
    label: Mapped[str] = mapped_column(String(200))
    reason: Mapped[str] = mapped_column(String(200))
    party_id: Mapped[int | None] = mapped_column(Integer)
    property_id: Mapped[int | None] = mapped_column(Integer)
    required: Mapped[bool] = mapped_column(Boolean, default=True)
    count: Mapped[int] = mapped_column(Integer, default=1)
    source: Mapped[str] = mapped_column(String(80), default="rules")  # rules | lender:<name> | staff
    status: Mapped[str] = mapped_column(String(12), default="needed")  # needed|received|accepted|waived
    note: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Document(Base):
    __tablename__ = "documents_documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    requirement_id: Mapped[int | None] = mapped_column(ForeignKey("documents_requirements.id"), index=True)
    code: Mapped[str] = mapped_column(String(40))
    filename: Mapped[str] = mapped_column(String(120))
    content_type: Mapped[str] = mapped_column(String(100))
    size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    blob_key: Mapped[str] = mapped_column(String(64))
    wrapped_key: Mapped[str] = mapped_column(String(300))
    uploaded_by: Mapped[str] = mapped_column(String(320))
    uploaded_at: Mapped[datetime] = mapped_column(UTCDateTime)
    status: Mapped[str] = mapped_column(String(14), default="received", index=True)
    # received | reading | read | needs_review | accepted | rejected
    read_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    read_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    reader: Mapped[str | None] = mapped_column(String(100))  # e.g. "apex/minimax-m3"
    pages: Mapped[int | None] = mapped_column(Integer)
    flags: Mapped[Any] = mapped_column(JSON, default=list)
    review_note: Mapped[str | None] = mapped_column(String(500))
    decided_by: Mapped[str | None] = mapped_column(String(320))
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Fact(Base):
    __tablename__ = "documents_facts"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    loan_file_id: Mapped[int] = mapped_column(ForeignKey("intake_loan_files.id"), index=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents_documents.id"), index=True)
    code: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(60))
    kind: Mapped[str] = mapped_column(String(8))  # money | date | int | text
    proposed: Mapped[str | None] = mapped_column(String(300))
    quote: Mapped[str | None] = mapped_column(String(300))
    value: Mapped[str | None] = mapped_column(String(300))  # the confirmed value
    status: Mapped[str] = mapped_column(String(10), default="proposed", index=True)
    # proposed | confirmed | corrected | rejected
    proposed_at: Mapped[datetime] = mapped_column(UTCDateTime)
    confirmed_by: Mapped[str | None] = mapped_column(String(320))
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


# -- parsing --------------------------------------------------------------------------------
def parse_value(kind: str, raw) -> str | None:
    """A fact value in canonical form, or None when it cannot be read as its kind."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        if kind == "money":
            from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
            from tmap.pods.intake.pod import MAX_CENTS
            text = str(raw).replace(",", "").replace("$", "").strip()
            try:
                amount = (Decimal(text) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
            except InvalidOperation:
                return None
            if not amount.is_finite() or abs(amount) > MAX_CENTS:
                return None
            return str(int(amount))  # may be negative: an overdrawn account is a fact too
        if kind == "date":
            return date.fromisoformat(str(raw).strip()[:10]).isoformat()
        if kind == "int":
            return str(int(str(raw).replace(",", "").strip()))
        return _mask(str(raw).strip())[:300]
    except (ValueError, TypeError):
        return None


def _mask(text: str) -> str:
    """Hide long digit runs (account numbers, SSNs) except the last four."""
    return re.sub(r"\d(?:[\d\- ]{3,})\d", lambda m: "•••" + re.sub(r"\D", "", m.group())[-4:]
                  if len(re.sub(r"\D", "", m.group())) >= 7 else m.group(), text)


def pdf_text(data: bytes) -> tuple[str, int]:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    pages = len(reader.pages)
    text = "\n".join((p.extract_text() or "") for p in reader.pages[:40])
    return text, pages


def _names_match(a: str, b: str) -> bool:
    ta = {t for t in re.findall(r"[a-z]+", a.lower()) if len(t) > 1}
    tb = {t for t in re.findall(r"[a-z]+", b.lower()) if len(t) > 1}
    return len(ta & tb) >= 2 or (bool(ta) and ta <= tb) or (bool(tb) and tb <= ta)


class DocumentsPod(Pod):
    name = "documents"
    background_only = True  # reading calls the AI layer
    emits = frozenset({"document.received", "document.fact.verified", "document.checklist.complete"})

    def __init__(self, store: storage.Store | None = None, router: ai.AIRouter | None = None):
        super().__init__()
        self._store, self._router = store, router

    @property
    def store(self) -> storage.Store:
        if self._store is None:
            self._store = storage.make_store()
        return self._store

    @property
    def router(self) -> ai.AIRouter:
        return self._router or ai.default_router()

    def consumes(self):
        return {"loan.application.completed": self.on_completed}

    # -- checklist -------------------------------------------------------------------------
    def on_completed(self, session: Session, event) -> None:
        from tmap.pods.intake.pod import LoanFile
        loan = session.get(LoanFile, event.payload["loan_file_id"])
        if loan is not None:
            self.build(session, loan)

    def build(self, session: Session, loan) -> list[Requirement]:
        """Adds what the file needs and is missing. Never removes an item a person touched."""
        intake = self.registry.get("intake")
        parties, props = intake.parties(session, loan), intake.properties(session, loan)
        items = build_checklist(section=loan.section, loan_type=loan.loan_type, purpose=loan.purpose,
                                parties=parties, properties=props)
        have = {(r.code, r.party_id, r.property_id): r for r in self.requirements(session, loan.id)}
        added = []
        for it in items:
            pid = parties[it.party_index].id if it.party_index is not None else None
            prid = props[it.property_index].id if it.property_index is not None else None
            if (it.code, pid, prid) in have:
                continue
            r = Requirement(company_id=loan.company_id, loan_file_id=loan.id, code=it.code, label=self._label(it, parties, props),
                            reason=it.reason, party_id=pid, property_id=prid, required=it.required, count=it.count)
            session.add(r)
            added.append(r)
        session.flush()
        if added:
            audit(session, company_id=loan.company_id, actor="documents", entity="loan_file", entity_id=loan.id,
                  action="checklist", after={"added": [r.code for r in added]})
        return added

    @staticmethod
    def _label(it: Item, parties, props) -> str:
        who = ""
        if it.party_index is not None:
            who = f" - {parties[it.party_index].full_name}"
        elif it.property_index is not None:
            who = f" - {props[it.property_index].address or f'property {it.property_index + 1}'}"
        return (it.label + who)[:200]

    def add_requirement(self, session: Session, loan, *, code: str, actor: str, source: str = "staff",
                        note: str | None = None, party_id: int | None = None, property_id: int | None = None) -> Requirement:
        if code not in DOC_TYPES:
            raise ValueError(f"unknown document type {code}")
        r = Requirement(company_id=loan.company_id, loan_file_id=loan.id, code=code, label=DOC_TYPES[code]["label"],
                        reason=note or f"requested by {source}", party_id=party_id, property_id=property_id,
                        count=DOC_TYPES[code].get("count", 1), source=source[:80], note=note)
        session.add(r)
        session.flush()
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="add_requirement", after={"requirement_id": r.id, "code": code, "source": source})
        return r

    def waive(self, session: Session, req: Requirement, *, actor: str, reason: str) -> None:
        if not reason.strip():
            raise ValueError("a reason is required to waive a document")
        if req.status in ("accepted", "waived"):
            raise ValueError(f"this item is already {req.status}")
        req.status, req.note = "waived", reason.strip()[:500]
        audit(session, company_id=req.company_id, actor=actor, entity="loan_file", entity_id=req.loan_file_id,
              action="waive", after={"requirement_id": req.id, "code": req.code, "reason": req.note})
        self._maybe_complete(session, req.loan_file_id, req.company_id)

    def requirements(self, session: Session, loan_id: int) -> list[Requirement]:
        return session.scalars(select(Requirement).where(Requirement.loan_file_id == loan_id)
                               .order_by(Requirement.id)).all()

    # -- uploads -----------------------------------------------------------------------------
    def upload(self, session: Session, loan, data: bytes, *, filename: str, actor: str,
               requirement: Requirement | None = None, code: str | None = None,
               now: datetime | None = None) -> Document:
        if requirement is not None and requirement.loan_file_id != loan.id:
            raise ValueError("that checklist item is not on this file")
        code = requirement.code if requirement is not None else code
        if code not in DOC_TYPES:
            raise ValueError("choose what kind of document this is")
        ctype, ext, digest = storage.check_upload(data)
        dup = session.scalar(select(Document).where(Document.loan_file_id == loan.id, Document.sha256 == digest,
                                                    Document.status != "rejected"))
        if dup is not None:
            raise storage.Rejected("This exact file is already on the loan.")
        stored = self.store.put(data)
        now = now or utcnow()
        safe = re.sub(r"[^A-Za-z0-9._ -]", "_", (filename or "upload").rsplit("/", 1)[-1].rsplit("\\", 1)[-1])[:80]
        if not safe.lower().endswith(ext):
            safe = safe.rsplit(".", 1)[0][:76] + ext
        doc = Document(company_id=loan.company_id, loan_file_id=loan.id,
                       requirement_id=requirement.id if requirement else None, code=code, filename=safe,
                       content_type=ctype, size=stored.size, sha256=stored.sha256, blob_key=stored.key,
                       wrapped_key=stored.wrapped_key, uploaded_by=actor[:320], uploaded_at=now)
        session.add(doc)
        session.flush()
        if requirement is not None and requirement.status in ("needed", "waived"):
            requirement.status = "received"  # a document sent for a waived item is still reviewed
        audit(session, company_id=loan.company_id, actor=actor, entity="loan_file", entity_id=loan.id,
              action="upload", after={"document_id": doc.id, "code": code, "size": doc.size})
        self.emit(session, "document.received", {"loan_file_id": loan.id, "document_id": doc.id, "code": code},
                  loan.company_id)
        return doc

    def file_bytes(self, doc: Document) -> bytes:
        return self.store.get(doc.blob_key, doc.wrapped_key, doc.sha256)

    # -- reading -----------------------------------------------------------------------------
    def tick(self, session: Session, now: datetime) -> None:
        for doc in session.scalars(select(Document).where(Document.status == "received").order_by(Document.id).limit(10)):
            self.read(session, doc, now=now)

    def read(self, session: Session, doc: Document, now: datetime | None = None) -> Document:
        now = now or utcnow()
        doc.status, doc.read_started_at = "reading", now
        session.flush()
        text = ""
        if doc.content_type == "application/pdf":
            try:
                text, doc.pages = pdf_text(self.file_bytes(doc))
            except Exception:
                return self._needs_review(session, doc, now, "The PDF could not be opened for reading.")
        if len(text.strip()) < MIN_TEXT:
            return self._needs_review(session, doc, now, "No text layer (a scan or photo): enter the facts by hand.")
        system, prompt = extraction_prompt(doc.code, text[:60_000])
        try:
            answer = self.router.ask(session, ai.AIRequest(task="extract", prompt=prompt, system=system,
                                                           want_json=True, max_tokens=1500),
                                     pod=self.name, company_id=doc.company_id)
            data = answer.json()
            if not isinstance(data, dict):
                raise ValueError("not an object")
        except (ai.AIUnavailable, ValueError) as exc:
            return self._needs_review(session, doc, now, f"Automatic reading failed ({type(exc).__name__}): enter the facts by hand.")
        spec = DOC_TYPES[doc.code]["facts"]
        for name, kind in spec.items():
            item = data.get(name)
            raw, quote = (item.get("value"), item.get("quote")) if isinstance(item, dict) else (item, None)
            session.add(Fact(company_id=doc.company_id, loan_file_id=doc.loan_file_id, document_id=doc.id,
                             code=doc.code, name=name, kind=kind, proposed=parse_value(kind, raw),
                             quote=_mask(str(quote))[:300] if quote else None, proposed_at=now))
        session.flush()
        doc.status, doc.read_at, doc.reader = "read", now, f"{answer.provider}/{answer.model}"
        doc.flags = self.flags(session, doc, now)
        return doc

    def _needs_review(self, session: Session, doc: Document, now: datetime, note: str) -> Document:
        """Nothing could be read: every fact of the type waits for a person, so the document cannot be
        accepted until each one is entered or marked as not on the document."""
        doc.status, doc.read_at, doc.review_note = "needs_review", now, note
        have = {f.name for f in self.facts(session, doc.id)}
        for name, kind in DOC_TYPES[doc.code]["facts"].items():
            if name not in have:
                session.add(Fact(company_id=doc.company_id, loan_file_id=doc.loan_file_id, document_id=doc.id,
                                 code=doc.code, name=name, kind=kind, proposed=None, proposed_at=now))
        session.flush()
        return doc

    def facts(self, session: Session, document_id: int) -> list[Fact]:
        return session.scalars(select(Fact).where(Fact.document_id == document_id).order_by(Fact.id)).all()

    def flags(self, session: Session, doc: Document, now: datetime) -> list[str]:
        """Rule checks on what was read. Advisory: shown to the person confirming."""
        from tmap.pods.intake.pod import LoanFile, Party, Property
        vals = {f.name: (f.value if f.status in ("confirmed", "corrected") else f.proposed)
                for f in self.facts(session, doc.id)}
        out = []
        loan = session.get(LoanFile, doc.loan_file_id)
        names = [p.full_name for p in session.scalars(select(Party).where(Party.loan_file_id == loan.id))]
        for key in ("account_holder", "full_name", "entity_name", "buyer_name"):
            if vals.get(key) and not any(_names_match(vals[key], n) for n in names):
                out.append(f"'{vals[key]}' does not match anyone on the file")
        for key, limit in (("statement_end_date", STATEMENT_MAX_AGE), ("issue_date", timedelta(days=90))):
            if vals.get(key) and date.fromisoformat(vals[key]) < (now - limit).date():
                out.append(f"{key.replace('_', ' ')} {vals[key]} is more than {limit.days} days old")
        for key in ("expiration_date",):
            if vals.get(key) and date.fromisoformat(vals[key]) < now.date():
                out.append(f"expired on {vals[key]}")
        req = session.get(Requirement, doc.requirement_id) if doc.requirement_id else None
        prop = session.get(Property, req.property_id) if req and req.property_id else None
        if prop is not None:
            for (code, fact), field in PROPERTY_TARGETS.items():
                stated = getattr(prop, f"{field}_cents", None)
                found = vals.get(fact) if code == doc.code else None
                if stated and found and abs(int(found) - stated) > RENT_TOLERANCE * stated:
                    out.append(f"{fact.replace('_', ' ')} ${int(found) / 100:,.2f} differs from the "
                               f"${stated / 100:,.2f} on the application by more than {int(RENT_TOLERANCE * 100)}%")
        return out

    # -- a person confirms ------------------------------------------------------------------
    def _open_for_decisions(self, session: Session, fact: Fact) -> Document:
        doc = session.get(Document, fact.document_id)
        if doc.status in ("rejected", "accepted"):
            raise ValueError(f"the document is {doc.status}; its facts can no longer change")
        return doc

    def confirm_fact(self, session: Session, fact: Fact, *, actor: str, value=None,
                     now: datetime | None = None) -> Fact:
        self._open_for_decisions(session, fact)
        if fact.status != "proposed":
            raise ValueError("this fact has already been decided")
        now = now or utcnow()
        if value is not None and str(value).strip() != "":
            parsed = parse_value(fact.kind, value)
            if parsed is None:
                raise ValueError(f"that is not a valid {fact.kind}")
            fact.status = "confirmed" if parsed == fact.proposed else "corrected"
            fact.value = parsed
        else:
            if fact.proposed is None:
                raise ValueError("nothing was read for this fact: enter the value")
            fact.status, fact.value = "confirmed", fact.proposed
        fact.confirmed_by, fact.confirmed_at = actor[:320], now
        audit(session, company_id=fact.company_id, actor=actor, entity="loan_file", entity_id=fact.loan_file_id,
              action="confirm_fact", after={"fact_id": fact.id, "name": fact.name, "status": fact.status})
        self.emit(session, "document.fact.verified",
                  {"loan_file_id": fact.loan_file_id, "document_id": fact.document_id, "code": fact.code,
                   "fact": fact.name, "kind": fact.kind}, fact.company_id)
        self._maybe_accept(session, session.get(Document, fact.document_id), actor, now)
        return fact

    def add_fact(self, session: Session, doc: Document, *, name: str, actor: str, value,
                 now: datetime | None = None) -> Fact:
        """A person enters a fact by hand (a scan, or something the reader missed)."""
        kind = DOC_TYPES[doc.code]["facts"].get(name)
        if kind is None:
            raise ValueError(f"{name} is not a fact of this document type")
        existing = session.scalar(select(Fact).where(Fact.document_id == doc.id, Fact.name == name))
        now = now or utcnow()
        if existing is None:
            existing = Fact(company_id=doc.company_id, loan_file_id=doc.loan_file_id, document_id=doc.id,
                            code=doc.code, name=name, kind=kind, proposed=None, proposed_at=now)
            session.add(existing)
            session.flush()
        return self.confirm_fact(session, existing, actor=actor, value=value, now=now)

    def reject_fact(self, session: Session, fact: Fact, *, actor: str, now: datetime | None = None) -> Fact:
        self._open_for_decisions(session, fact)
        if fact.status != "proposed":
            raise ValueError("this fact has already been decided")
        fact.status, fact.confirmed_by, fact.confirmed_at = "rejected", actor[:320], now or utcnow()
        audit(session, company_id=fact.company_id, actor=actor, entity="loan_file", entity_id=fact.loan_file_id,
              action="reject_fact", after={"fact_id": fact.id, "name": fact.name})
        self._maybe_accept(session, session.get(Document, fact.document_id), actor, fact.confirmed_at)
        return fact

    def reject_document(self, session: Session, doc: Document, *, actor: str, reason: str) -> None:
        if not reason.strip():
            raise ValueError("say why the document is rejected, so the borrower can fix it")
        if doc.status == "rejected":
            raise ValueError("this document is already rejected")
        doc.status, doc.review_note, doc.decided_by, doc.decided_at = "rejected", reason.strip()[:500], actor, utcnow()
        req = session.get(Requirement, doc.requirement_id) if doc.requirement_id else None
        if req is not None and req.status in ("received", "accepted"):
            req.status = "received" if self._accepted_count(session, req) or self._open_docs(session, req) else "needed"
        audit(session, company_id=doc.company_id, actor=actor, entity="loan_file", entity_id=doc.loan_file_id,
              action="reject_document", after={"document_id": doc.id, "reason": doc.review_note})

    def _open_docs(self, session, req) -> int:
        return session.scalar(select(func.count()).select_from(Document).where(
            Document.requirement_id == req.id, Document.status.in_(("received", "reading", "read", "needs_review")))) or 0

    def _accepted_count(self, session, req) -> int:
        return session.scalar(select(func.count()).select_from(Document).where(
            Document.requirement_id == req.id, Document.status == "accepted")) or 0

    def _maybe_accept(self, session: Session, doc: Document, actor: str, now: datetime) -> None:
        facts = self.facts(session, doc.id)
        if doc.status not in ("read", "needs_review") or not facts or any(f.status == "proposed" for f in facts):
            return
        if not any(f.status in ("confirmed", "corrected") for f in facts):
            # Nothing on it could be confirmed: it proves nothing, so a person must reject it or enter values.
            doc.status = "needs_review"
            doc.review_note = "No fact on this document was confirmed. Reject it, or enter the values it shows."
            return
        doc.status, doc.decided_by, doc.decided_at = "accepted", actor, now
        req = session.get(Requirement, doc.requirement_id) if doc.requirement_id else None
        if req is not None and self._accepted_count(session, req) >= req.count:
            req.status = "accepted"
        session.flush()
        self._maybe_complete(session, doc.loan_file_id, doc.company_id)

    def _maybe_complete(self, session: Session, loan_id: int, company_id: int) -> None:
        reqs = self.requirements(session, loan_id)
        # Emitted again only if items were added after the last completion.
        if reqs and all(r.status in ("accepted", "waived") for r in reqs if r.required):
            from tmap.kernel.models import Event
            done = session.scalars(select(Event).where(Event.type == "document.checklist.complete",
                                                       Event.company_id == company_id)).all()
            if not any(e.payload.get("loan_file_id") == loan_id and
                       e.payload.get("items") == len(reqs) for e in done):
                self.emit(session, "document.checklist.complete", {"loan_file_id": loan_id, "items": len(reqs)},
                          company_id)

    # -- what other pods may ask ------------------------------------------------------------
    def verified_figures(self, session: Session, loan_id: int) -> dict:
        """Confirmed facts that replace stated figures: {"properties": {property_id: {field: cents}},
        "liquid_assets": cents or None, "accounts": n}. Latest confirmed value wins."""
        out: dict = {"properties": {}, "liquid_assets": None, "accounts": 0}
        rows = session.execute(select(Fact, Document, Requirement)
                               .join(Document, Fact.document_id == Document.id)
                               .outerjoin(Requirement, Document.requirement_id == Requirement.id)
                               .where(Fact.loan_file_id == loan_id, Fact.status.in_(("confirmed", "corrected")),
                                      Document.status != "rejected")
                               .order_by(Fact.confirmed_at, Fact.id)).all()
        statements: dict[int, dict] = {}
        for fact, doc, req in rows:
            field = PROPERTY_TARGETS.get((fact.code, fact.name))
            if field and req is not None and req.property_id:
                out["properties"].setdefault(req.property_id, {})[field] = int(fact.value)
            if fact.code == "bank_statement":
                statements.setdefault(doc.id, {})[fact.name] = fact.value
        latest: dict[tuple, tuple] = {}
        for s in statements.values():
            if "ending_balance" not in s:
                continue
            account = (s.get("institution") or "?").lower(), s.get("account_last4") or "?"
            when = s.get("statement_end_date") or ""
            if account not in latest or when > latest[account][0]:
                latest[account] = (when, int(s["ending_balance"]))
        if latest:
            out["liquid_assets"] = sum(v for _, v in latest.values())
            out["accounts"] = len(latest)
        return out

    def confirmed_facts(self, session: Session, loan_id: int, codes: tuple[str, ...] | None = None) -> list[dict]:
        """Confirmed facts grouped by document: [{document_id, code, party_id, property_id, facts}].
        Rejected documents are left out. Values are canonical strings (cents, ISO dates)."""
        q = (select(Fact, Document, Requirement).join(Document, Fact.document_id == Document.id)
             .outerjoin(Requirement, Document.requirement_id == Requirement.id)
             .where(Fact.loan_file_id == loan_id, Fact.status.in_(("confirmed", "corrected")),
                    Document.status != "rejected"))
        if codes:
            q = q.where(Document.code.in_(codes))
        out: dict[int, dict] = {}
        for fact, doc, req in session.execute(q.order_by(Document.id, Fact.id)):
            row = out.setdefault(doc.id, {"document_id": doc.id, "code": doc.code,
                                          "party_id": req.party_id if req else None,
                                          "property_id": req.property_id if req else None, "facts": {}})
            row["facts"][fact.name] = fact.value
        return list(out.values())

    # -- self-checks --------------------------------------------------------------------------
    def checks(self) -> list[Check]:
        def unread(session, now):
            n = session.scalar(select(func.count()).select_from(Document).where(
                ((Document.status == "received") & (Document.uploaded_at <= now - READ_STUCK_AFTER)) |
                ((Document.status == "reading") & (Document.read_started_at <= now - READ_STUCK_AFTER)))) or 0
            return CheckResult(n == 0, f"{n} upload(s) not read within {READ_STUCK_AFTER.seconds // 60} minutes")

        def requeue(session, now):
            for doc in session.scalars(select(Document).where(Document.status.in_(("received", "reading")))):
                if (doc.read_started_at or doc.uploaded_at) <= now - READ_STUCK_AFTER:
                    self.read(session, doc, now=now)

        def waiting(session, now):
            n = len(self._waiting_without_task(session, now))
            return CheckResult(n == 0, f"{n} document(s) with facts waiting on a person for over a day and no task")

        def task(session, now):
            for doc in self._waiting_without_task(session, now):
                session.add(Task(company_id=doc.company_id, pod=self.name, kind="confirm_document_facts",
                                 title=f"Confirm the facts read from document {doc.id} ({DOC_TYPES[doc.code]['label']})",
                                 entity="document", entity_id=str(doc.id), due_at=now))

        def missing_blobs(session, now):
            # One listing of the store, not one lookup per document: on object storage each lookup is
            # a network request, and this check runs every few minutes.
            present = {k for k, _ in self.store.stored()}
            missing = [d_id for d_id, key in session.execute(
                select(Document.id, Document.blob_key).where(Document.status != "rejected")) if key not in present]
            return CheckResult(not missing, f"stored files missing for documents {missing[:20]}")

        def orphans(session, now):
            n = len(self._orphans(session, now))
            return CheckResult(n == 0, f"{n} stored file(s) older than a day that no document points to")

        def remove_orphans(session, now):
            for key in self._orphans(session, now):
                self.store.delete(key)

        return [
            Check("orphan_files", orphans, remedy=remove_orphans,
                  description="Encrypted files left by a failed upload are removed after a day"),
            Check("uploads_unread", unread, remedy=requeue, description="Every upload is read within 15 minutes"),
            Check("facts_waiting", waiting, remedy=task, description="Facts waiting over a day have a task"),
            # No remedy: a missing file has to be found or requested again by a person.
            Check("stored_files_present", missing_blobs, description="Every document's encrypted file exists"),
        ]

    def _orphans(self, session: Session, now: datetime) -> list[str]:
        cutoff = (now - timedelta(days=1)).timestamp()
        old = [k for k, mtime in self.store.stored() if mtime < cutoff]
        if not old:
            return []
        known = set(session.scalars(select(Document.blob_key).where(Document.blob_key.in_(old))))
        return [k for k in old if k not in known]

    def _waiting_without_task(self, session: Session, now: datetime) -> list[Document]:
        tasked = set(session.scalars(select(Task.entity_id).where(Task.kind == "confirm_document_facts",
                                                                  Task.done_at.is_(None))))
        docs = session.scalars(select(Document).where(Document.status.in_(("read", "needs_review")),
                                                      Document.read_at <= now - CONFIRM_WITHIN)).all()
        return [d for d in docs if str(d.id) not in tasked]

    def optimize(self, session: Session, now: datetime) -> list[dict]:
        since = now - timedelta(days=28)
        rows: dict[str, dict] = {}
        # Only facts the reader proposed: hand-entered scans say nothing about reading accuracy.
        for f in session.scalars(select(Fact).join(Document, Fact.document_id == Document.id)
                                 .where(Fact.confirmed_at >= since, Document.reader.is_not(None))):
            r = rows.setdefault(f.code, {"code": f.code, "confirmed": 0, "corrected": 0, "rejected": 0, "missed": 0})
            if f.status == "corrected" and f.proposed is None:
                r["missed"] += 1
            elif f.status in r:
                r[f.status] += 1
        for r in rows.values():
            decided = r["confirmed"] + r["corrected"] + r["rejected"] + r["missed"]
            r["accuracy_pct"] = round(100 * r["confirmed"] / decided) if decided else None
        scans = session.scalar(select(func.count()).select_from(Document).where(
            Document.uploaded_at >= since, Document.status == "needs_review")) or 0
        out = [{"kind": "extraction_accuracy_by_document_type", "window_days": 28, "rows": sorted(rows.values(), key=lambda r: r["code"])}]
        if scans:
            out.append({"kind": "proposal", "summary": f"{scans} upload(s) in 28 days had no text layer. "
                        "Reading scans with a vision model through APEX (qwen3.5 multimodal) would remove that manual entry."})
        return out
