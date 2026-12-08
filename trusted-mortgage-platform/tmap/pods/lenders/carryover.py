"""Importer for the lender data carried over from the old systems.

Everything it writes is "unverified" with a source of "carried over: <file(s)>", so nothing it
creates can reach a lender-ready file until a person runs LendersPod.verify() on it. It never
calls verify(), never imports rate ranges or compensation, and only records numbers that are
present in the source files. Where the two files disagree it keeps the more conservative number
and writes both into the tier's notes.
"""
from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from tmap.kernel.models import audit
from tmap.pods.lenders.pod import GuidelineRules, GuidelineTier, Lender, LendersPod, Program

ALL_STATES = sorted(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK "
    "OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())
assert len(ALL_STATES) == 51

NAME_NOISE = {"mortgage", "lending", "capital", "funding", "llc", "inc", "corp", "ltd", "lp", "the"}

# Normalised product name (lowercase, runs of non-alphanumerics become one space) -> (key, section, product_type).
# Products not listed here are counted and reported, never guessed at.
PRODUCT_MAP: dict[str, tuple[str, str, str]] = {
    "dscr": ("dscr", "investor", "dscr"),
    "no dscr": ("no-ratio-dscr", "investor", "dscr"),
    "no ratio": ("no-ratio-dscr", "investor", "dscr"),
    "short term rental str": ("short-term-rental", "investor", "dscr"),
    "str rental": ("short-term-rental", "investor", "dscr"),
    "dscr second lien": ("dscr-second-lien", "investor", "second_lien"),
    "closed end second": ("closed-end-second", "investor", "second_lien"),
    "heloc investment": ("heloc-investment", "investor", "heloc"),
    "fix flip": ("fix-and-flip", "investor", "fix_flip"),
    "fix and flip": ("fix-and-flip", "investor", "fix_flip"),
    "bridge": ("bridge", "investor", "bridge"),
    "bridge residential": ("bridge", "investor", "bridge"),
    "hard money": ("hard-money", "investor", "hard_money"),
    "second lien hard money": ("hard-money", "investor", "hard_money"),
    "construction": ("construction", "investor", "construction"),
    "construction residential": ("construction", "investor", "construction"),
    "construction to perm": ("construction-to-perm", "investor", "construction"),
    "rental portfolio": ("rental-portfolio", "investor", "blanket"),
    "bank statement": ("bank-statement", "consumer", "non_qm"),
    "non qm": ("non-qm", "consumer", "non_qm"),
    "jumbo non qm": ("jumbo-non-qm", "consumer", "non_qm"),
    "asset qualifier": ("asset-qualifier", "consumer", "non_qm"),
    "asset depletion": ("asset-depletion", "consumer", "non_qm"),
    "asset based": ("asset-depletion", "consumer", "non_qm"),
    "p and l": ("pl-statement", "consumer", "non_qm"),
    "pl statement": ("pl-statement", "consumer", "non_qm"),
    "1099 loan": ("1099", "consumer", "non_qm"),
    "itin": ("itin", "consumer", "non_qm"),
    "foreign national": ("foreign-national", "investor", "foreign_national"),  # mostly DSCR-style investor loans
    "manual underwriting": ("manual-underwriting", "consumer", "non_qm"),
    "conventional": ("conventional", "consumer", "conventional"),
    "fha": ("fha", "consumer", "fha"),
    "va": ("va", "consumer", "va"),
    "jumbo": ("jumbo", "consumer", "jumbo"),
    "agency multifamily": ("multifamily", "commercial", "multifamily"),
    "fha hud multifamily": ("multifamily", "commercial", "multifamily"),
    "hud": ("multifamily", "commercial", "multifamily"),
    "bridge cre": ("bridge-cre", "commercial", "bridge"),
    "construction cre": ("construction-cre", "commercial", "construction"),
    "cmbs": ("cmbs", "commercial", "cmbs"),
    "mezzanine": ("mezzanine", "commercial", "mezzanine"),
    "sba 504": ("sba-504", "commercial", "sba"),
    "sba 7 a": ("sba-7a", "commercial", "sba"),
    "sba 7a": ("sba-7a", "commercial", "sba"),
    "life co loans": ("life-company", "commercial", "permanent"),
}

# Programs whose min_dscr is meaningful. "No-DSCR" programs have no ratio test, so a ratio is never applied.
NO_RATIO_KEYS = {"no-ratio-dscr"}

STRICT = {  # field -> "max" keeps the higher number, "min" the lower
    "min_fico": max, "min_dscr": max, "loan_min": max, "max_ltv": min, "loan_max": min,
}


def _norm_product(p: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", p.lower().replace("&", " and ")).strip()


def _norm_name(name: str) -> str:
    words = re.sub(r"[^a-z0-9 ]+", " ", name.lower().replace("&", " and ")).split()
    kept = [w for w in words if w not in NAME_NOISE]
    return "".join(kept or words)


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:80]


def _program_name(key: str) -> str:
    words = []
    for w in key.split("-"):
        words.append({"dscr": "DSCR", "qm": "QM", "str": "STR", "sba": "SBA", "cmbs": "CMBS", "cre": "CRE",
                      "pl": "P&L", "itin": "ITIN", "fha": "FHA", "va": "VA", "and": "and", "7a": "7(a)"}.get(w, w.capitalize()))
    return " ".join(words).replace("Non QM", "Non-QM").replace("No Ratio", "No-Ratio")


class _Rec:
    """One record from one file, with its numbers already cleaned."""

    def __init__(self, source: str, kind: str, raw: dict, products: list[str], counters: dict):
        self.source, self.kind, self.raw, self.products = source, kind, raw, products
        self.numbers: dict = {}
        self._clean(counters)

    def _num(self, field: str, value, counters: dict, *, lo, hi, as_int: bool, lo_open: bool = False):
        if value is None or value == "":
            return None
        try:
            d = Decimal(str(value))
        except InvalidOperation:
            d = None
        if d is None or not d.is_finite() or d < lo or d > hi or (lo_open and d == lo):
            counters["invalid_values"] += 1
            return None
        return int(d) if as_int else d

    def _clean(self, c: dict) -> None:
        r = self.raw
        credit = r.get("min_credit")
        if credit not in (None, 0, "0", ""):  # 0 means unknown in the old data
            self.numbers["min_fico"] = self._num("min_fico", credit, c, lo=300, hi=850, as_int=True)
        self.numbers["max_ltv"] = self._num("max_ltv", r.get("max_ltv"), c, lo=0, hi=100, as_int=False, lo_open=True)
        self.numbers["min_dscr"] = self._num("min_dscr", r.get("min_dscr"), c, lo=0, hi=5, as_int=False)
        self.numbers["loan_min"] = self._num("loan_min", r.get("min_loan"), c, lo=0, hi=10**12, as_int=True)
        self.numbers["loan_max"] = self._num("loan_max", r.get("max_loan"), c, lo=0, hi=10**12, as_int=True,
                                             lo_open=True)
        self.numbers = {k: v for k, v in self.numbers.items() if v is not None}


def _fmt(v) -> str:
    return format(v.normalize(), "f") if isinstance(v, Decimal) else str(v)


def _load(path, key: str):
    data = json.loads(Path(path).read_text())
    return data[key]


def import_carryover(session: Session, registry, company_id: int, wholesale_path, matrix_path, actor: str) -> dict:
    pod: LendersPod = registry.get("lenders")
    counts: dict = {k: 0 for k in (
        "wholesale_records", "matrix_records", "lenders_in_both_files", "lenders_created", "lenders_existing",
        "programs_created", "programs_existing", "tiers_created", "tiers_existing_identical", "tiers_rejected",
        "invalid_values", "lenders_states_unknown", "lenders_without_programs")}
    unmapped: dict[str, int] = {}
    wname, mname = Path(wholesale_path).name, Path(matrix_path).name

    # -- read and group by normalised name ---------------------------------------
    groups: dict[str, dict] = {}

    def group(name: str) -> dict:
        return groups.setdefault(_norm_name(name), {"name": name, "recs": [], "files": set(), "matrix": []})

    for raw in _load(wholesale_path, "lenders"):
        counts["wholesale_records"] += 1
        g = group(raw["name"])
        g["files"].add(wname)
        g["recs"].append(_Rec(wname, "wholesale", raw, list(raw.get("products") or []), counts))
    for _slug, raw in _load(matrix_path, "lenders").items():
        counts["matrix_records"] += 1
        g = group(raw["name"])
        g["files"].add(mname)
        rec = _Rec(mname, "matrix", raw, list(raw.get("products") or []), counts)
        g["recs"].append(rec)
        g["matrix"].append(rec)

    used_slugs: dict[str, str] = {}
    for norm, g in groups.items():
        slug = slugify(g["name"]) or norm
        base, n = slug, 2
        while used_slugs.get(slug, norm) != norm:
            slug, n = f"{base}-{n}", n + 1
        used_slugs[slug] = norm
        g["slug"] = slug

    # -- lenders ----------------------------------------------------------------------
    for norm, g in groups.items():
        if len(g["files"]) == 2:
            counts["lenders_in_both_files"] += 1
        states, note = _states(g["matrix"])
        lender = session.scalar(select(Lender).where(Lender.company_id == company_id, Lender.slug == g["slug"]))
        if lender is None:
            lender = pod.add_lender(session, company_id, slug=g["slug"], name=g["name"], channels=["broker"],
                                    states=states, website=_website(g["recs"]), actor=actor)
            if note:
                lender.notes = note
            counts["lenders_created"] += 1
        else:
            counts["lenders_existing"] += 1
        if not states:
            counts["lenders_states_unknown"] += 1

        # -- programs and one tier each ------------------------------------------------
        by_key: dict[str, dict] = {}
        for rec in g["recs"]:
            for product in rec.products:
                mapped = PRODUCT_MAP.get(_norm_product(product))
                if mapped is None:
                    unmapped[product] = unmapped.get(product, 0) + 1
                    continue
                entry = by_key.setdefault(mapped[0], {"map": mapped, "recs": []})
                if rec not in entry["recs"]:
                    entry["recs"].append(rec)
        if not by_key:
            counts["lenders_without_programs"] += 1
        for key, entry in by_key.items():
            _, section, product_type = entry["map"]
            program = session.scalar(select(Program).where(Program.lender_id == lender.id, Program.key == key))
            if program is None:
                program = pod.add_program(session, lender, key=key, name=_program_name(key), section=section,
                                          product_type=product_type)
                counts["programs_created"] += 1
            else:
                counts["programs_existing"] += 1
            _tier(session, pod, program, entry["recs"], product_type, key, counts, actor)

    result = dict(counts)
    result["unmapped_products"] = dict(sorted(unmapped.items()))
    result["unmapped_product_count"] = sum(unmapped.values())
    audit(session, company_id=company_id, actor=actor, entity="lender_import", entity_id="carryover",
          action="import", after={**result, "files": [wname, mname]})
    session.flush()
    return result


def _website(recs: list[_Rec]) -> str | None:
    for r in recs:
        site = r.raw.get("website") or r.raw.get("signup_url")
        if site:
            return str(site)[:300]
    return None


def _states(matrix_recs: list[_Rec]) -> tuple[list[str], str | None]:
    out: set[str] = set()
    for rec in matrix_recs:
        s = rec.raw.get("states")
        if isinstance(s, str) and s.strip().lower() == "nationwide":
            out |= set(ALL_STATES)
        elif isinstance(s, list):
            out |= {str(x).upper() for x in s if isinstance(x, str) and len(x) == 2 and x.isalpha()}
    if out:
        return sorted(out), None
    return [], "states unknown; verify"


def _tier(session, pod, program, recs, product_type, key, counts, actor) -> None:
    rules: dict = {}
    disagreements: list[str] = []
    fields = ["min_fico", "max_ltv", "loan_min", "loan_max"]
    if product_type == "dscr" and key not in NO_RATIO_KEYS:
        fields.append("min_dscr")
    for field in fields:
        per_file: dict[str, list] = {}
        for r in recs:
            if field in r.numbers:
                per_file.setdefault(r.source, []).append(r.numbers[field])
        if not per_file:
            continue
        pick = STRICT[field]
        chosen = pick(v for vals in per_file.values() for v in vals)
        rules[field] = chosen
        distinct = {v for vals in per_file.values() for v in vals}
        if len(distinct) > 1:
            parts = ", ".join(f"{src}={_fmt(pick(vals))}" for src, vals in sorted(per_file.items()))
            disagreements.append(f"{field}: {parts}; used {_fmt(chosen)}")
    prop_sets = [set(r.raw["property_types"]) for r in recs
                 if r.kind == "matrix" and isinstance(r.raw.get("property_types"), list) and r.raw["property_types"]]
    if prop_sets:
        common = set.intersection(*prop_sets)
        if common:
            rules["property_types"] = sorted(common)
    if disagreements:
        rules["notes"] = "Old files disagreed, more conservative value kept. " + " | ".join(disagreements)
    if not rules:
        return
    try:
        clean = GuidelineRules(**rules).model_dump(mode="json", exclude_none=True)
    except ValidationError:
        counts["tiers_rejected"] += 1
        return
    existing = session.scalars(select(GuidelineTier).where(GuidelineTier.program_id == program.id)).all()
    if any(t.rules == clean for t in existing):
        counts["tiers_existing_identical"] += 1
        return
    files = []
    for r in sorted(recs, key=lambda r: r.kind != "wholesale"):
        if r.source not in files:
            files.append(r.source)
    pod.add_guideline(session, program, rules, source="carried over: " + ", ".join(files), actor=actor)
    counts["tiers_created"] += 1
