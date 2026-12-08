"""Prospecting pod: turns lead lists and property searches into de-duplicated, scored prospects.

Only a sandbox property-data connector exists; file import (CSV) is the fallback and the
main path until a live connector is added. A prospect is announced ("prospect.identified")
only while it is "new". The compliance pod stays the single authority on suppression: this pod
asks it at import time and listens for "contact.suppressed" afterwards, but whoever contacts
a prospect later must still ask compliance again.
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import JSON, ForeignKey, Integer, String, Text, UniqueConstraint, func, or_, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import audit
from tmap.kernel.pod import Check, CheckResult, Pod
from tmap.pods.capture.pod import normalize_phone

BATCH_SIZE = 200
STALLED_AFTER = timedelta(minutes=15)
STALE_LIST_DAYS = 90
MAX_RESUME_ATTEMPTS = 5
SEGMENTS = ("investor", "commercial", "consumer")

# Scoring weights (points). Each segment's rules are independent; the total is capped at 100.
SCORE_WEIGHTS: dict[str, dict[str, int]] = {
    "investor": {"absentee_owner": 25, "equity_40_plus": 30, "owned_7_plus_years": 20, "multi_unit": 25},
    "commercial": {"units_5_plus": 50, "commercial_property_type": 50},
    "consumer": {"owner_occupied_with_equity_20_plus": 70},
}
COMMERCIAL_TYPES = ("commercial", "office", "retail", "industrial", "warehouse", "mixed use", "mixed-use")

FIELDS = ("full_name", "email", "phone", "mailing_address", "mailing_city", "mailing_state", "mailing_zip",
          "property_address", "property_city", "property_state", "property_zip",
          "est_value", "equity", "loan_balance", "owner_occupied", "absentee", "years_owned", "units",
          "property_type")
FACT_FIELDS = ("est_value", "equity_pct", "owner_occupied", "absentee", "years_owned", "units", "property_type")

# Normalised header (lower case, punctuation removed) -> field.
ALIASES: dict[str, str] = {
    **dict.fromkeys(("full name", "name", "owner name", "owner", "owner full name", "contact name"), "full_name"),
    **dict.fromkeys(("email", "email address", "e mail", "owner email"), "email"),
    **dict.fromkeys(("phone", "phone number", "mobile", "cell", "cell phone", "owner phone", "telephone"), "phone"),
    **dict.fromkeys(("mailing address", "owner mailing address", "mail address", "owner address"), "mailing_address"),
    **dict.fromkeys(("mailing city", "owner city", "mail city"), "mailing_city"),
    **dict.fromkeys(("mailing state", "owner state", "mail state"), "mailing_state"),
    **dict.fromkeys(("mailing zip", "mailing zip code", "owner zip", "mail zip"), "mailing_zip"),
    **dict.fromkeys(("property address", "site address", "situs address", "address", "street address"),
                    "property_address"),
    **dict.fromkeys(("property city", "site city", "city"), "property_city"),
    **dict.fromkeys(("property state", "site state", "state"), "property_state"),
    **dict.fromkeys(("property zip", "site zip", "zip", "zip code", "postal code"), "property_zip"),
    **dict.fromkeys(("est value", "estimated value", "est market value", "market value", "avm", "value"),
                    "est_value"),
    **dict.fromkeys(("equity", "est equity", "estimated equity", "equity percent", "equity pct"),
                    "equity"),
    **dict.fromkeys(("loan balance", "mortgage balance", "open loan balance", "est loan balance"), "loan_balance"),
    **dict.fromkeys(("owner occupied", "owner occupied flag", "occupied by owner"), "owner_occupied"),
    **dict.fromkeys(("absentee", "absentee owner", "absentee flag"), "absentee"),
    **dict.fromkeys(("years owned", "years of ownership", "ownership length", "length of ownership"), "years_owned"),
    **dict.fromkeys(("units", "unit count", "number of units", "total units"), "units"),
    **dict.fromkeys(("property type", "type", "land use", "use code"), "property_type"),
}


class ProspectList(Base):
    __tablename__ = "prospecting_lists"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    source: Mapped[str] = mapped_column(String(80))  # "file" | "connector:<name>"
    segment: Mapped[str] = mapped_column(String(12))
    filters: Mapped[Any] = mapped_column(JSON, default=dict)
    mapping: Mapped[Any] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(12), default="importing", index=True)  # importing|ready|failed
    rows_total: Mapped[int] = mapped_column(Integer, default=0)
    rows_done: Mapped[int] = mapped_column(Integer, default=0)
    rows_skipped: Mapped[int] = mapped_column(Integer, default=0)  # repeated inside the same file
    rows_invalid: Mapped[int] = mapped_column(Integer, default=0)  # nothing to identify the owner by
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(1000))
    raw_csv: Mapped[str | None] = mapped_column(Text)  # kept so an interrupted import can resume unaided
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)  # last progress


class Prospect(Base):
    __tablename__ = "prospecting_prospects"
    __table_args__ = (UniqueConstraint("company_id", "list_id", "dedupe_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    list_id: Mapped[int] = mapped_column(ForeignKey("prospecting_lists.id"), index=True)
    dedupe_key: Mapped[str] = mapped_column(String(400))
    full_name: Mapped[str | None] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(320), index=True)
    phone: Mapped[str | None] = mapped_column(String(20), index=True)
    mailing_address: Mapped[str | None] = mapped_column(String(300))
    mailing_city: Mapped[str | None] = mapped_column(String(100))
    mailing_state: Mapped[str | None] = mapped_column(String(2))
    mailing_zip: Mapped[str | None] = mapped_column(String(10))
    property_address: Mapped[str | None] = mapped_column(String(300))
    property_city: Mapped[str | None] = mapped_column(String(100))
    property_state: Mapped[str | None] = mapped_column(String(2))
    property_zip: Mapped[str | None] = mapped_column(String(10))
    facts: Mapped[Any] = mapped_column(JSON, default=dict)
    segment: Mapped[str] = mapped_column(String(12))
    score: Mapped[int] = mapped_column(Integer, default=0)
    score_detail: Mapped[Any] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(12), default="new", index=True)  # new|suppressed|duplicate|contacted
    duplicate_of_contact_id: Mapped[int | None] = mapped_column(Integer, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class PropertyDataConnector(Protocol):
    name: str
    live: bool

    def search(self, filters: dict) -> list[dict]: ...


class SandboxPropertyData:
    """Deterministic fake records. Names and addresses are invented; nothing leaves the process."""

    name = "sandbox"
    live = False
    STREETS = ("Oak Ln", "Elm St", "Cedar Dr", "Main St", "Ranch Rd")

    def search(self, filters: dict) -> list[dict]:
        state = (filters.get("state") or "TX").upper()
        limit = max(0, min(int(filters.get("limit", 25)), 500))
        ptype = filters.get("property_type")
        out = []
        for i in range(limit):
            units = 1 + (i % 6) if i % 3 == 0 else 1
            absentee = i % 2 == 0
            record = {
                "full_name": f"Sandbox Owner {i + 1}",
                "email": f"owner{i + 1}@sandbox.example",
                "phone": f"214555{i % 10000:04d}",
                "property_address": f"{100 + i} {self.STREETS[i % len(self.STREETS)]}",
                "property_city": "Dallas", "property_state": state, "property_zip": "75201",
                "mailing_address": f"PO Box {500 + i}" if absentee else f"{100 + i} {self.STREETS[i % 5]}",
                "mailing_city": "Austin" if absentee else "Dallas", "mailing_state": state,
                "mailing_zip": "78701" if absentee else "75201",
                "est_value": 200000 + 15000 * (i % 20), "equity_pct": 10 + 5 * (i % 15),
                "years_owned": 1 + (i % 15), "units": units, "absentee": absentee,
                "owner_occupied": not absentee,
                "property_type": ptype or ("commercial" if units >= 5 else "single family"),
            }
            out.append(record)
        return out


# -- parsing -------------------------------------------------------------------
def _norm_header(h: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (h or "").lower()).split())


def _num(raw) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    s = re.sub(r"[^0-9.\-]", "", str(raw))
    try:
        return float(s) if s not in ("", "-", ".") else None
    except ValueError:
        return None


def _bool(raw) -> bool | None:
    if isinstance(raw, bool):
        return raw
    s = str(raw if raw is not None else "").strip().lower()
    if s in ("y", "yes", "true", "1", "t", "x"):
        return True
    if s in ("n", "no", "false", "0", "f"):
        return False
    return None


def _text(raw, limit: int) -> str | None:
    s = " ".join(str(raw).split()) if raw is not None else ""
    return s[:limit] or None


def _state(raw) -> str | None:
    s = (_text(raw, 10) or "").upper()
    return s if re.fullmatch(r"[A-Z]{2}", s) else None


def _email(raw) -> str | None:
    s = (_text(raw, 320) or "").lower()
    return s if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", s) else None


def _street_key(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def column_map(headers: list[str], mapping: dict[str, str] | None) -> dict[str, str]:
    """CSV header -> field. An explicit mapping wins over the default aliases."""
    explicit = {_norm_header(k): v for k, v in (mapping or {}).items()}
    out = {}
    for h in headers:
        field = explicit.get(_norm_header(h)) or ALIASES.get(_norm_header(h))
        if field and (field in FIELDS or field == "equity_pct"):
            out[h] = field
    return out


def normalize_row(raw: dict, cols: dict[str, str]) -> dict:
    """Turns a raw row into prospect columns plus a facts dict."""
    f: dict[str, Any] = {}
    for header, field in cols.items():
        v = raw.get(header)
        if v not in (None, ""):
            f[field] = v
    out: dict[str, Any] = {
        "full_name": _text(f.get("full_name"), 200), "email": _email(f.get("email")),
        "phone": normalize_phone(str(f["phone"])) if f.get("phone") else None,
        "mailing_address": _text(f.get("mailing_address"), 300), "mailing_city": _text(f.get("mailing_city"), 100),
        "mailing_state": _state(f.get("mailing_state")), "mailing_zip": _text(f.get("mailing_zip"), 10),
        "property_address": _text(f.get("property_address"), 300),
        "property_city": _text(f.get("property_city"), 100),
        "property_state": _state(f.get("property_state")), "property_zip": _text(f.get("property_zip"), 10),
    }
    value, units = _num(f.get("est_value")), _num(f.get("units"))
    equity = _num(f.get("equity_pct"))
    if equity is None and (e := _num(f.get("equity"))) is not None:
        # "Equity" may be a fraction (0.45), a percent (45) or dollars (180000, needs a value).
        if e <= 1:
            equity = e * 100
        elif e <= 100:
            equity = e
        elif value:
            equity = e / value * 100
    if equity is None and value and (bal := _num(f.get("loan_balance"))) is not None:
        equity = (value - bal) / value * 100
    occupied, absentee = _bool(f.get("owner_occupied")), _bool(f.get("absentee"))
    if absentee is None and occupied is not None:
        absentee = not occupied
    if absentee is None and out["mailing_address"] and out["property_address"]:
        absentee = _street_key(out["mailing_address"]) != _street_key(out["property_address"])
    if occupied is None and absentee is not None:
        occupied = not absentee
    facts = {"est_value": value, "equity_pct": None if equity is None else round(equity, 1),
             "owner_occupied": occupied, "absentee": absentee, "years_owned": _num(f.get("years_owned")),
             "units": None if units is None else int(units), "property_type": _text(f.get("property_type"), 60)}
    out["facts"] = {k: v for k, v in facts.items() if v is not None}
    return out


def dedupe_key(r: dict) -> str | None:
    if r.get("email"):
        return "e:" + r["email"]
    if r.get("phone"):
        return "p:" + r["phone"]
    name, addr = _street_key(r.get("full_name")), _street_key(r.get("property_address"))
    return f"n:{name}|{addr}" if name and addr else None


def score(segment: str, facts: dict) -> tuple[int, dict]:
    w, hits = SCORE_WEIGHTS[segment], {}
    equity, units = facts.get("equity_pct"), facts.get("units") or 0
    if segment == "investor":
        if facts.get("absentee"):
            hits["absentee_owner"] = w["absentee_owner"]
        if equity is not None and equity >= 40:
            hits["equity_40_plus"] = w["equity_40_plus"]
        if (facts.get("years_owned") or 0) >= 7:
            hits["owned_7_plus_years"] = w["owned_7_plus_years"]
        if units >= 2:
            hits["multi_unit"] = w["multi_unit"]
    elif segment == "commercial":
        if units >= 5:
            hits["units_5_plus"] = w["units_5_plus"]
        if any(t in (facts.get("property_type") or "").lower() for t in COMMERCIAL_TYPES):
            hits["commercial_property_type"] = w["commercial_property_type"]
    elif segment == "consumer":
        if facts.get("owner_occupied") and equity is not None and equity >= 20:
            hits["owner_occupied_with_equity_20_plus"] = w["owner_occupied_with_equity_20_plus"]
    total = min(100, sum(hits.values()))
    return total, {"segment": segment, "matched": hits, "total": total}


def _records_to_csv(records: list[dict]) -> str:
    cols = list(dict.fromkeys(k for r in records for k in r))
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=cols)
    writer.writeheader()
    writer.writerows(records)
    return buf.getvalue()


class ProspectingPod(Pod):
    name = "prospecting"
    emits = frozenset({"prospect.identified"})

    def __init__(self, connector: PropertyDataConnector | None = None) -> None:
        super().__init__()
        self.connector = connector or SandboxPropertyData()

    def consumes(self):
        return {"contact.suppressed": self.on_suppressed}

    # -- import ------------------------------------------------------------
    def import_csv(self, session: Session, company_id: int, name: str, segment: str, csv_text: str,
                   mapping: dict[str, str] | None = None, now: datetime | None = None,
                   source: str = "file", filters: dict | None = None) -> ProspectList:
        if segment not in SEGMENTS:
            raise ValueError(f"unknown segment {segment}")
        now = now or utcnow()
        lst = ProspectList(company_id=company_id, name=name, source=source, segment=segment,
                           filters=filters or {}, mapping=mapping or {}, raw_csv=csv_text,
                           rows_total=len(self._rows(csv_text)[1]), created_at=now, updated_at=now)
        session.add(lst)
        session.commit()
        return self._run(session, lst, now, commit=True)

    def resume_import(self, session: Session, list_id: int, csv_text: str | None = None,
                      now: datetime | None = None, commit: bool = True) -> ProspectList:
        """Carries on from the last committed row. The stored copy is used unless text is given."""
        lst = session.get(ProspectList, list_id)
        if csv_text is not None:
            lst.raw_csv, lst.rows_total = csv_text, len(self._rows(csv_text)[1])
        return self._run(session, lst, now or utcnow(), commit=commit)

    @staticmethod
    def _rows(csv_text: str) -> tuple[list[str], list[dict]]:
        reader = csv.DictReader(io.StringIO(csv_text or ""))
        return list(reader.fieldnames or []), list(reader)

    def _run(self, session: Session, lst: ProspectList, now: datetime, commit: bool) -> ProspectList:
        save = session.commit if commit else session.flush
        if lst.status != "importing":
            return lst
        headers, rows = self._rows(lst.raw_csv)
        cols = column_map(headers, lst.mapping)
        lst.rows_total = len(rows)
        if not cols:
            lst.status, lst.last_error, lst.updated_at = "failed", "no recognisable columns", now
            save()
            return lst
        try:
            while lst.rows_done < len(rows):
                batch = rows[lst.rows_done:lst.rows_done + BATCH_SIZE]
                for raw in batch:
                    self._add_row(session, lst, normalize_row(raw, cols), now)
                lst.rows_done += len(batch)
                lst.updated_at, lst.last_error = now, None
                save()  # rows, events and progress land together, so a restart never repeats a batch
        except Exception as exc:  # noqa: BLE001 - leave it importing; the self-check resumes it
            if not commit:
                raise  # inside the sentinel's savepoint: it records the failed remedy
            session.rollback()
            lst = session.get(ProspectList, lst.id)
            lst.attempts += 1
            lst.last_error = repr(exc)[:1000]
            if lst.attempts >= MAX_RESUME_ATTEMPTS:
                lst.status = "failed"
            session.commit()
            return lst
        lst.status, lst.updated_at = "ready", now
        audit(session, company_id=lst.company_id, actor="prospecting", entity="prospect_list",
              entity_id=lst.id, action="import",
              after={"rows": lst.rows_total, "skipped": lst.rows_skipped, "invalid": lst.rows_invalid})
        save()
        return lst

    def _add_row(self, session: Session, lst: ProspectList, r: dict, now: datetime) -> None:
        key = dedupe_key(r)
        if key is None:
            lst.rows_invalid += 1
            return
        if session.scalar(select(func.count()).select_from(Prospect).where(
                Prospect.company_id == lst.company_id, Prospect.list_id == lst.id, Prospect.dedupe_key == key)):
            lst.rows_skipped += 1
            return
        facts = r.pop("facts")
        pts, detail = score(lst.segment, facts)
        p = Prospect(company_id=lst.company_id, list_id=lst.id, dedupe_key=key, facts=facts, segment=lst.segment,
                     score=pts, score_detail=detail, status="new", created_at=now, **r)
        self._classify(session, p)
        session.add(p)
        session.flush()
        if p.status == "new":
            self._announce(session, p)

    def _announce(self, session: Session, p: Prospect) -> None:
        self.emit(session, "prospect.identified", {"prospect_id": p.id, "list_id": p.list_id,
                                                   "segment": p.segment, "score": p.score}, p.company_id)

    # -- classification: suppressed beats duplicate beats new -----------------
    def _classify(self, session: Session, p: Prospect) -> str:
        crm, compliance = self.registry.get("crm"), self.registry.get("compliance")
        contact = None
        for address in (p.email, p.phone):
            if address and (contact := crm.find_contact(session, p.company_id, address)):
                break
        if contact:
            p.duplicate_of_contact_id = contact["id"]
        suppressed = any(compliance.is_suppressed(session, p.company_id, a,
                                                  contact["id"] if contact else None)
                         for a in (p.email, p.phone) if a) or (
            contact is not None and compliance.is_suppressed(session, p.company_id, None, contact["id"]))
        p.status = "suppressed" if suppressed else ("duplicate" if contact else p.status)
        return p.status

    # -- suppression events --------------------------------------------------
    def on_suppressed(self, session: Session, event) -> None:
        p = event.payload
        addresses = [a.lower() if "@" in a else a for a in (p.get("addresses") or []) if a]
        contact_id = p.get("contact_id")
        if contact_id is not None:
            card = self.registry.get("crm").contact_card(session, contact_id)
            if card:
                addresses += [a for a in (card["email"], card["phone"]) if a]
        clauses = [Prospect.email.in_(addresses), Prospect.phone.in_(addresses)] if addresses else []
        if contact_id is not None:
            clauses.append(Prospect.duplicate_of_contact_id == contact_id)
        if not clauses:
            return
        for prospect in session.scalars(select(Prospect).where(
                Prospect.company_id == event.company_id, Prospect.status != "suppressed", or_(*clauses))):
            prospect.status = "suppressed"

    # -- saved searches --------------------------------------------------------
    def run_saved_search(self, session: Session, company_id: int, name: str, segment: str, filters: dict,
                         now: datetime | None = None) -> ProspectList:
        records = self.connector.search(filters)
        return self.import_csv(session, company_id, name, segment, _records_to_csv(records), None, now,
                               source=f"connector:{self.connector.name}", filters=filters)

    # -- self-checks -----------------------------------------------------------
    def _stalled(self, session: Session, now: datetime) -> list[ProspectList]:
        return session.scalars(select(ProspectList).where(
            ProspectList.status == "importing", ProspectList.updated_at < now - STALLED_AFTER)).all()

    def _resume_stalled(self, session: Session, now: datetime) -> None:
        # The sentinel commits afterwards, so the resume must not commit inside its savepoint.
        for lst in self._stalled(session, now):
            self.resume_import(session, lst.id, now=now, commit=False)

    def _matching_contacts(self, session: Session) -> list[tuple[Prospect, int]]:
        """New prospects that belong to an existing contact: one query per company, not per prospect."""
        crm, out = self.registry.get("crm"), []
        new = session.scalars(select(Prospect).where(Prospect.status == "new")).all()
        by_company: dict[int, list[Prospect]] = {}
        for p in new:
            by_company.setdefault(p.company_id, []).append(p)
        for company_id, prospects in by_company.items():
            found = crm.match_addresses(session, company_id, {p.email for p in prospects if p.email},
                                        {p.phone for p in prospects if p.phone})
            for p in prospects:
                cid = found.get(p.email) or found.get(p.phone)
                if cid is not None:
                    out.append((p, cid))
        return out

    def _merge_into_contacts(self, session: Session, now: datetime) -> None:
        for p, _ in self._matching_contacts(session):
            self._classify(session, p)  # duplicate, or suppressed if that contact opted out

    def checks(self) -> list[Check]:
        def stopped(session, now):
            n = len(self._stalled(session, now))
            return CheckResult(n == 0, f"{n} import(s) have made no progress for {STALLED_AFTER}")

        def duplicating(session, now):
            n = len(self._matching_contacts(session))
            return CheckResult(n == 0, f"{n} new prospect(s) now match an existing contact")

        return [
            Check("imports_stopped", stopped, remedy=self._resume_stalled,
                  description="No import is stuck part-way"),
            Check("prospects_duplicating_contacts", duplicating, remedy=self._merge_into_contacts,
                  description="No new prospect is already a contact"),
        ]

    # -- weekly review -----------------------------------------------------------
    def optimize(self, session: Session, now: datetime) -> list[dict]:
        lists = session.scalars(select(ProspectList).order_by(ProspectList.id)).all()
        counts = {(lid, st): n for lid, st, n in session.execute(
            select(Prospect.list_id, Prospect.status, func.count()).group_by(Prospect.list_id, Prospect.status))}
        rows, fresh = [], []
        for lst in lists:
            c = {s: counts.get((lst.id, s), 0) for s in ("new", "duplicate", "suppressed", "contacted")}
            rows.append({"list_id": lst.id, "list": lst.name, "total": sum(c.values()), **{
                k: c[k] for k in ("new", "duplicate", "suppressed")}})
            fresh.append({"list_id": lst.id, "list": lst.name, "age_days": (now - lst.created_at).days})
        findings = [{"kind": "prospects_by_list", "rows": rows},
                    {"kind": "data_source_freshness", "rows": fresh}]
        for f in fresh:
            if f["age_days"] > STALE_LIST_DAYS:
                lst = next(x for x in lists if x.id == f["list_id"])
                findings.append({"kind": "proposal", "company_id": lst.company_id, "detail":
                                 f"List '{lst.name}' is {f['age_days']} days old (over {STALE_LIST_DAYS}). "
                                 "Refresh it from the source before using it for outreach."})
        return findings
