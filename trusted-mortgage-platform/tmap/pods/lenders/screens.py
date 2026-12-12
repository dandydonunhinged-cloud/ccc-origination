"""Staff screens for verifying lender data.

Built like the compensation screens (same session handling, CSRF, headers and escaping):
- Reading needs `leads.read` (owner, processor, viewer).
- Verifying a row, with or without corrected figures, and verifying a whole program need `settings.write` (owner
  only). A verified row becomes usable by pricing for 90 days, so only the owner may say a figure was checked.
- Everything a verifier types is recorded under their email by the pod's own methods, which write the audit log.
  Nothing here marks a row verified directly.
- A lender of another company is answered as "not found".
- Pod errors (ValueError) are shown on the page with a 400, never as a server error, and nothing is changed.
"""
from __future__ import annotations

import hmac
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Callable
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import ValidationError
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from tmap.kernel import bus
from tmap.kernel.db import utcnow
from tmap.kernel.models import AuditLog
from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import (MAX_BODY, Ctx, Raw, _first, back_link, e, redirect, shell, table, to_id)
from tmap.pods.intake.screens import text_field
from tmap.pods.lenders.carryover import ALL_STATES
from tmap.pods.lenders.pod import VERIFY_DAYS, GuidelineRules, GuidelineTier, Lender, Program, is_usable

MESSAGES = {"verified": "Row verified. Pricing may use it for 90 days.",
            "corrected": "Row verified with your corrected figures, saved as a new version. "
                         "The old version is retired.",
            "program": "Every row of the program that needed it was verified."}
FILTERS = (("all", "All"), ("unverified", "Has unverified rows"), ("stale", "Has stale rows"),
           ("verified", "Fully verified"))
PAGE_SIZE = 50
PANEL_DAYS = 14
MIN_SOURCE = 10
# (key in the rules, label, whole number or decimal)
FIGURES = [("min_fico", "Minimum credit score", "int"), ("max_ltv", "Maximum LTV (%)", "dec"),
           ("max_ltc", "Maximum LTC (%)", "dec"), ("max_arv_ltv", "Maximum ARV LTV (%)", "dec"),
           ("min_dscr", "Minimum DSCR", "dec"), ("loan_min", "Minimum loan amount ($)", "int"),
           ("loan_max", "Maximum loan amount ($)", "int"), ("reserves_months", "Reserves (months)", "dec"),
           ("min_units", "Minimum units", "int"), ("max_units", "Maximum units", "int")]
LABELS = dict((k, label) for k, label, _ in FIGURES) | {
    "property_types": "Property types", "occupancy": "Occupancy", "states": "States",
    "first_time_investor_ok": "First-time investors accepted", "cross_collateral_ok": "Cross-collateral accepted",
    "notes": "Notes"}
DISAGREE = "Old files disagreed, more conservative value kept. "


def day(value: datetime | None) -> str:
    return f"{value:%Y-%m-%d}" if value else "none"


def due_of(row: GuidelineTier) -> datetime | None:
    return row.verified_at + timedelta(days=VERIFY_DAYS) if row.verified_at else None


def row_state(row: GuidelineTier, now: datetime) -> str:
    """verified (usable now), stale (was verified, no longer usable) or unverified. Retired rows are never asked."""
    if row.status == "unverified":
        return "unverified"
    return "verified" if is_usable(row, now) else "stale"


def figure_text(value) -> str:
    if value is None:
        return ""
    return format(value.normalize(), "f") if isinstance(value, Decimal) else str(value)


def parse_figure(form: dict, key: str, label: str, kind: str):
    raw = form.get(key, "").strip().replace(",", "")
    raw = raw[1:] if raw.startswith("$") else raw
    if not raw:
        return None
    try:
        number = Decimal(raw)
    except InvalidOperation:
        raise ValueError(f"{label} must be a number.") from None
    if not number.is_finite():
        raise ValueError(f"{label} must be a number.")
    if kind == "int":
        if number != number.to_integral_value():
            raise ValueError(f"{label} must be a whole number.")
        return int(number)
    return number


def problem(exc: ValueError) -> str:
    if isinstance(exc, ValidationError):
        parts = [f"{LABELS.get(str(err['loc'][0]), err['loc'][0]) if err['loc'] else 'Figures'}: "
                 f"{err['msg'].removeprefix('Value error, ')}" for err in exc.errors()[:3]]
        return "Those figures are not allowed. " + "; ".join(parts)
    return str(exc)


@dataclass
class Summary:
    lender: Lender
    programs: int = 0
    verified_programs: int = 0
    rows: int = 0
    verified_rows: int = 0
    stale_rows: int = 0
    unverified_rows: int = 0
    last_verified: datetime | None = None
    fresh_due: datetime | None = None   # earliest re-check among rows usable now
    lapsed_since: datetime | None = None  # earliest re-check date among rows no longer usable
    due_soon: int = 0  # rows usable now whose re-check falls inside the panel window
    _program_states: dict = field(default_factory=dict)

    @property
    def fully_verified(self) -> bool:
        return self.rows > 0 and self.verified_rows == self.rows and self.programs_without_rows == 0

    @property
    def programs_without_rows(self) -> int:
        return self.programs - len(self._program_states)

    @property
    def has_unverified(self) -> bool:
        return self.unverified_rows > 0 or self.rows == 0 or self.programs_without_rows > 0

    @property
    def label(self) -> str:
        if self.fully_verified:
            return "Verified"
        if self.stale_rows:
            return "Stale"
        return "Partly verified" if self.verified_rows else "Unverified"


def build_lenders_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, pod = registry.get("access"), registry.get("lenders")

    def forbidden(ctx: Ctx, text: str = "Your role does not allow this.") -> HTMLResponse:
        return shell("Not allowed", f"<p>{e(text)}</p>" + back_link("/admin", "Back to the dashboard"),
                     ctx, status=403)

    def not_found(ctx: Ctx) -> HTMLResponse:
        return shell("Not found", '<p class="err" role="alert">No such lender.</p>'
                     + back_link("/admin/lenders", "All lenders"), ctx, "Lenders", 404)

    def authenticate(request: Request, s) -> Ctx | Response:
        found = access.authenticate(s, request.cookies.get(COOKIE))
        if found is None:
            return redirect("/admin/sign-in")
        ctx = Ctx(s, *found)
        if ctx.staff.must_enrol:
            return redirect("/admin/second-factor")
        return ctx

    def csrf_ok(ctx: Ctx, form: dict[str, str]) -> bool:
        return hmac.compare_digest(form.get("csrf_token", "").encode(), ctx.staff.csrf_token.encode())

    def get_route(path: str, permission: str, fn: Callable) -> None:
        def endpoint(request: Request):
            with session_factory() as s:
                ctx = authenticate(request, s)
                if isinstance(ctx, Response):
                    return ctx
                if not ctx.can(permission):
                    return forbidden(ctx)
                return fn(ctx, request)
        router.add_api_route(path, endpoint, methods=["GET"], response_class=HTMLResponse,
                             include_in_schema=False)

    async def read_form(request: Request, limit: int) -> dict[str, str]:
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            raise HTTPException(413, "request too large")
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > limit:
                raise HTTPException(413, "request too large")
        return _first(parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True))

    def post_route(path: str, permission: str, fn: Callable) -> None:
        def run(request: Request, form: dict[str, str]):
            with session_factory() as s:
                ctx = authenticate(request, s)
                if isinstance(ctx, Response):
                    return ctx
                if not csrf_ok(ctx, form):
                    return forbidden(ctx, "The form has expired or was not sent from this site. Reload and try again.")
                if not ctx.can(permission):
                    return forbidden(ctx)
                return fn(ctx, request, form)

        async def endpoint(request: Request):
            form = await read_form(request, MAX_BODY)
            return await run_in_threadpool(run, request, form)
        router.add_api_route(path, endpoint, methods=["POST"], response_class=HTMLResponse,
                             include_in_schema=False)

    # -- finding things, always inside the signed-in user's company --------------------------
    def find_lender(ctx: Ctx, raw_id: str) -> Lender | None:
        lender_id = to_id(raw_id)
        lender = ctx.s.get(Lender, lender_id) if lender_id is not None else None
        return lender if lender is not None and lender.company_id == ctx.user.company_id else None

    def find_program(ctx: Ctx, lender: Lender, raw_id: str) -> Program | None:
        program_id = to_id(raw_id)
        program = ctx.s.get(Program, program_id) if program_id is not None else None
        return program if program is not None and program.lender_id == lender.id else None

    def find_tier(ctx: Ctx, lender: Lender, raw_id: str) -> GuidelineTier | None:
        tier_id = to_id(raw_id)
        tier = ctx.s.get(GuidelineTier, tier_id) if tier_id is not None else None
        if tier is None or find_program(ctx, lender, str(tier.program_id)) is None:
            return None
        return tier

    # -- the queue ------------------------------------------------------------------------
    def summaries(ctx: Ctx, now: datetime) -> list[Summary]:
        cid = ctx.user.company_id
        out = {l.id: Summary(l) for l in ctx.s.scalars(select(Lender).where(Lender.company_id == cid))}
        program_owner = {}
        for p in ctx.s.scalars(select(Program).join(Lender, Lender.id == Program.lender_id)
                               .where(Lender.company_id == cid)):
            program_owner[p.id] = p.lender_id
            out[p.lender_id].programs += 1
        for t in ctx.s.scalars(select(GuidelineTier).join(Program, Program.id == GuidelineTier.program_id)
                               .join(Lender, Lender.id == Program.lender_id)
                               .where(Lender.company_id == cid, GuidelineTier.status != "retired")):
            sm = out[program_owner[t.program_id]]
            state = row_state(t, now)
            sm.rows += 1
            sm._program_states.setdefault(t.program_id, []).append(state)
            sm.verified_rows += state == "verified"
            sm.stale_rows += state == "stale"
            sm.unverified_rows += state == "unverified"
            if t.verified_at and (sm.last_verified is None or t.verified_at > sm.last_verified):
                sm.last_verified = t.verified_at
            due = due_of(t)
            if due and state == "verified":
                sm.fresh_due = min(sm.fresh_due or due, due)
                sm.due_soon += due <= now + timedelta(days=PANEL_DAYS)
            elif due:
                sm.lapsed_since = min(sm.lapsed_since or due, due)
        for sm in out.values():
            sm.verified_programs = sum(1 for v in sm._program_states.values() if all(x == "verified" for x in v))
        return list(out.values())

    def next_due_text(sm: Summary) -> str:
        if sm.lapsed_since:
            return f"Overdue since {day(sm.lapsed_since)}"
        return day(sm.fresh_due) if sm.fresh_due else "Not yet verified"

    def due_panel(items: list[Summary], now: datetime) -> str:
        soon = [sm for sm in items if sm.fresh_due and sm.fresh_due <= now + timedelta(days=PANEL_DAYS)]
        soon.sort(key=lambda sm: (sm.fresh_due, sm.lender.name.lower()))
        lapsed = sum(1 for sm in items if sm.stale_rows)
        out = (f"<h2>Re-check due in the next {PANEL_DAYS} days</h2>"
               "<p class=\"hint\">Rows verified about 90 days ago. Pricing stops using a row the day after its "
               "re-check date, so check these before they lapse.</p>")
        if lapsed:
            out += (f'<p class="err" role="alert">{lapsed} lender(s) already have stale rows that pricing cannot '
                    'use. <a href="/admin/lenders?status=stale">Show them</a>.</p>')
        rows = []
        for sm in soon[:25]:
            rows.append([Raw(f'<a href="/admin/lenders/{sm.lender.id}">{e(sm.lender.name)}</a>'),
                         day(sm.fresh_due), sm.due_soon])
        out += str(table(["Lender", "First re-check due", "Rows due in this window"], rows))
        if len(soon) > 25:
            out += f'<p class="hint">{len(soon) - 25} more not shown.</p>'
        return out

    def queue(ctx: Ctx, request: Request):
        now = utcnow()
        q = request.query_params
        chosen = q.get("status", "all")
        chosen = chosen if chosen in dict(FILTERS) else "all"
        search = q.get("q", "").strip()[:100]
        state = q.get("state", "").strip().upper()
        state = state if state in ALL_STATES else ""
        everyone = summaries(ctx, now)
        items = everyone
        if search:
            items = [sm for sm in items if search.lower() in sm.lender.name.lower()]
        if state:
            items = [sm for sm in items if state in (sm.lender.states or [])]
        if chosen == "unverified":
            items = [sm for sm in items if sm.has_unverified]
        elif chosen == "stale":
            items = [sm for sm in items if sm.stale_rows]
        elif chosen == "verified":
            items = [sm for sm in items if sm.fully_verified]
        items.sort(key=lambda sm: (sm.fully_verified, -sm.programs, sm.lender.name.lower()))
        pages = max(1, -(-len(items) // PAGE_SIZE))
        page = min(max(to_id(q.get("page", "1")) or 1, 1), pages)
        shown = items[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]

        body = due_panel(everyone, now)
        body += "<h2>Verification queue</h2>"
        body += ('<form class="box" method="get" action="/admin/lenders">'
                 '<label>Show<select name="status">'
                 + "".join(f'<option value="{k}"{" selected" if k == chosen else ""}>{e(v)}</option>'
                           for k, v in FILTERS) + "</select></label>"
                 f'<label>Lender name contains<input name="q" maxlength="100" value="{e(search)}"></label>'
                 '<label>State<select name="state"><option value="">Any state</option>'
                 + "".join(f'<option value="{s}"{" selected" if s == state else ""}>{s}</option>' for s in ALL_STATES)
                 + "</select></label><button>Filter</button></form>")
        done = sum(sm.fully_verified for sm in everyone)
        body += (f"<p>{len(items)} lender(s) match. {done} of {len(everyone)} lenders are fully verified. "
                 "Lenders that still need work, with the most programs, come first.</p>")
        rows = [[Raw(f'<a href="/admin/lenders/{sm.lender.id}">{e(sm.lender.name)}</a>'),
                 ", ".join(sm.lender.channels or []) or "none", sm.programs, sm.verified_programs,
                 f"{sm.verified_rows} of {sm.rows}", day(sm.last_verified), next_due_text(sm), sm.label]
                for sm in shown]
        body += str(table(["Lender", "Channels", "Programs", "Verified programs", "Guideline rows verified",
                           "Last verified", "Next re-check due", "Status"], rows,
                          row_class=lambda i: "overdue" if shown[i].stale_rows else ""))
        if pages > 1:
            def link(n: int, text: str) -> str:
                params = {k: v for k, v in (("status", chosen), ("q", search), ("state", state)) if v}
                return f'<a href="/admin/lenders?{e(urlencode({**params, "page": n}))}">{e(text)}</a>'
            nav = [f"Page {page} of {pages}"]
            if page > 1:
                nav.insert(0, link(page - 1, "Previous"))
            if page < pages:
                nav.append(link(page + 1, "Next"))
            body += "<p>" + " | ".join(nav) + "</p>"
        return shell("Lender verification", body, ctx, "Lenders")
    get_route("/lenders", "leads.read", queue)

    # -- one lender -----------------------------------------------------------------------
    def disagreements(rules: dict) -> list[list[str]]:
        """The pod keeps both old values in the tier's notes. Returns table rows, empty when there was no disagreement."""
        notes = (rules or {}).get("notes") or ""
        if not notes.startswith(DISAGREE):
            return []
        out = []
        for part in notes[len(DISAGREE):].split(" | "):
            head, _, rest = part.partition(": ")
            said, _, used = rest.partition("; used ")
            if head in LABELS and used and said:
                out.append([LABELS[head], said, used])
            else:
                out.append([part, "", ""])
        return out

    def gaps(ctx: Ctx, lender: Lender, programs: list[Program], tiers: dict[int, list[GuidelineTier]]) -> str:
        items = [("Done" if lender.states else "To do",
                  f"States are listed ({len(lender.states)})." if lender.states else
                  "No states are listed for this lender. Find where it lends and add them."),
                 ("Done" if programs else "To do",
                  f"{len(programs)} program(s) are mapped." if programs else
                  "No program is mapped to this lender. Add the programs it offers.")]
        bare = [p.name for p in programs if not tiers.get(p.id)]
        if programs:
            items.append(("Done" if not bare else "To do",
                          "Every program has guideline figures." if not bare else
                          "No guideline figures for: " + ", ".join(bare) + "."))
        split = [t for ts in tiers.values() for t in ts if disagreements(t.rules)]
        items.append(("Done" if not split else "To do",
                      "The old files agreed on every figure." if not split else
                      f"{len(split)} row(s) were figures the two old files disagreed on. Check those first."))
        last = ctx.s.scalar(select(AuditLog).where(
            AuditLog.company_id == ctx.user.company_id, AuditLog.entity == "lender_import",
            AuditLog.action == "import").order_by(AuditLog.id.desc()))
        unmapped = ((last.after or {}).get("unmapped_products") or {}) if last is not None else {}
        if unmapped:
            names = sorted(unmapped)
            shown = ", ".join(names[:15]) + (f" and {len(names) - 15} more" if len(names) > 15 else "")
            items.append(("Note", f"The import could not map {len(names)} product name(s) across all lenders: "
                          f"{shown}. It did not record which lender each belongs to; if this lender offers one, "
                          "add that program."))
        return ("<h2>Gaps from the import</h2><ul>"
                + "".join(f"<li><b>{e(tag)}:</b> {e(text)}</li>" for tag, text in items) + "</ul>")

    def figures_list(rules: dict) -> str:
        shown = GuidelineRules(**rules)
        rows = [(label, figure_text(getattr(shown, key))) for key, label, _ in FIGURES if getattr(shown, key) is not None]
        for key in ("property_types", "occupancy", "states"):
            value = getattr(shown, key)
            if value:
                rows.append((LABELS[key], ", ".join(value)))
        for key in ("first_time_investor_ok", "cross_collateral_ok"):
            value = getattr(shown, key)
            if value is not None:
                rows.append((LABELS[key], "yes" if value else "no"))
        if not rows:
            return '<p class="hint">No figures are recorded for this row.</p>'
        return '<dl class="facts">' + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in rows) + "</dl>"

    def verify_form(ctx: Ctx, lender: Lender, tier: GuidelineTier, sticky: dict | None) -> str:
        shown = GuidelineRules(**tier.rules)
        action = f"/admin/lenders/{lender.id}/guidelines/{tier.id}/verify"

        def value(key: str) -> str:
            return sticky[key] if sticky is not None and key in sticky else figure_text(getattr(shown, key))
        fields = "".join(
            f'<label>{e(label)}<input name="{key}" maxlength="14" inputmode="decimal" autocomplete="off" '
            f'value="{e(value(key))}"></label>' for key, label, _ in FIGURES)
        src = e(sticky.get("source", "")) if sticky is not None else ""
        return (f'<form class="box" method="post" action="{action}">{ctx.csrf()}'
                '<p class="hint">Check each figure against the lender\'s current material. Correct any that differ; '
                'leave a box empty if the lender does not state it. Other details of the row stay as imported.</p>'
                f"{fields}"
                f'<label>Source you checked (at least {MIN_SOURCE} characters)'
                f'<input name="source" maxlength="500" required autocomplete="off" value="{src}" '
                'placeholder="Rate sheet dated 2027-01-04, page 3"></label>'
                "<button>Verify this row</button></form>")

    def tier_block(ctx: Ctx, lender: Lender, tier: GuidelineTier, now: datetime, sticky) -> str:
        state = row_state(tier, now)
        out = f"<h4>Guideline row {tier.id}: {e(tier.name)}, version {tier.version}</h4>"
        facts = [("Status", {"verified": "Verified", "stale": "Stale, blocked until re-checked",
                             "unverified": "Unverified, not usable"}[state]),
                 ("Source", tier.source), ("Verified by", tier.verified_by or "nobody yet"),
                 ("Verified on", day(tier.verified_at))]
        if tier.verified_at:
            facts.append(("Re-check due", day(due_of(tier))))
        out += '<dl class="facts">' + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in facts) + "</dl>"
        split = disagreements(tier.rules)
        if split:
            out += ('<p class="err">The two old files disagreed here. The more conservative figure was imported; '
                    "decide from the lender's own material.</p>"
                    + str(table(["Figure", "What each old file said", "Imported value"], split)))
        elif (tier.rules or {}).get("notes"):
            out += f'<p class="hint">Notes: {e(tier.rules["notes"])}</p>'
        writable = ctx.can("settings.write")
        if state != "verified" and writable:
            return out + verify_form(ctx, lender, tier, sticky)
        return out + figures_list(tier.rules)

    def program_block(ctx: Ctx, lender: Lender, program: Program, tiers: list[GuidelineTier], now: datetime,
                      sticky: tuple[int, dict] | None) -> str:
        states = [row_state(t, now) for t in tiers]
        out = (f"<h3>{e(program.name)}</h3>"
               f'<p class="hint">{e(program.section)} section, product type {e(program.product_type)}. '
               f"{states.count('verified')} of {len(tiers)} guideline row(s) verified.</p>")
        if not tiers:
            return out + '<p class="hint">No guideline figures were imported for this program.</p>'
        todo = [t for t in latest_per_name(tiers) if row_state(t, now) != "verified"]
        if todo and ctx.can("settings.write"):
            out += (f'<form class="box" method="post" action="/admin/lenders/{lender.id}/programs/{program.id}/verify">'
                    f'{ctx.csrf()}<p><b>Verify all {len(todo)} row(s) of this program that need it</b>, keeping '
                    "the imported figures as they are. To correct a figure, use the row's own form below.</p>"
                    f'<label>Source you checked (at least {MIN_SOURCE} characters)'
                    '<input name="source" maxlength="500" required autocomplete="off" '
                    'placeholder="Rate sheet dated 2027-01-04, page 3"></label>'
                    '<label><span><input type="checkbox" name="confirm" value="yes" required> '
                    "I checked every figure against the source</span></label>"
                    "<button>Verify the whole program</button></form>")
        for t in tiers:
            out += tier_block(ctx, lender, t, now, sticky[1] if sticky and sticky[0] == t.id else None)
        return out

    def latest_per_name(tiers: list[GuidelineTier]) -> list[GuidelineTier]:
        best: dict[str, GuidelineTier] = {}
        for t in tiers:
            if t.name not in best or t.version > best[t.name].version:
                best[t.name] = t
        return list(best.values())

    def detail_page(ctx: Ctx, request: Request, lender: Lender, error: str = "", status: int = 200,
                    sticky: tuple[int, dict] | None = None):
        now = utcnow()
        msg = MESSAGES.get(request.query_params.get("msg", ""))
        body = f'<p class="ok" role="status">{e(msg)}</p>' if msg and not error else ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link("/admin/lenders", "All lenders")
        programs = list(ctx.s.scalars(select(Program).where(Program.lender_id == lender.id).order_by(Program.name)))
        tiers: dict[int, list[GuidelineTier]] = {p.id: [] for p in programs}
        for t in ctx.s.scalars(select(GuidelineTier).join(Program, Program.id == GuidelineTier.program_id)
                               .where(Program.lender_id == lender.id, GuidelineTier.status != "retired")
                               .order_by(GuidelineTier.name, GuidelineTier.version)):
            tiers[t.program_id].append(t)
        facts = [("Channels", ", ".join(lender.channels or []) or "none"),
                 ("States", ", ".join(lender.states or []) or "none listed"),
                 ("Website", lender.website or "none"), ("Status", lender.status), ("Slug", lender.slug)]
        if lender.notes:
            facts.append(("Notes", lender.notes))
        body += '<dl class="facts">' + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in facts) + "</dl>"
        body += gaps(ctx, lender, programs, tiers)
        body += '<p class="hint">Pricing may use a row only after a person checks it against the lender\'s current ' \
                f"material, and only for {VERIFY_DAYS} days after that.</p>"
        body += "<h2>Programs and guideline rows</h2>"
        if not programs:
            body += '<p class="hint">No programs are mapped to this lender.</p>'
        if not ctx.can("settings.write"):
            body += '<p class="hint">Your role can read this page but not verify rows.</p>'
        for p in programs:
            body += program_block(ctx, lender, p, tiers[p.id], now, sticky)
        return shell(lender.name, body, ctx, "Lenders", status)

    def detail(ctx: Ctx, request: Request):
        lender = find_lender(ctx, request.path_params["lender_id"])
        return not_found(ctx) if lender is None else detail_page(ctx, request, lender)
    get_route("/lenders/{lender_id}", "leads.read", detail)

    # -- verifying -----------------------------------------------------------------------------
    def source_of(form: dict) -> str:
        source = text_field(form, "source", "Source", 500, required=True)
        if len(source) < MIN_SOURCE:
            raise ValueError(f"Source must say what you checked, in at least {MIN_SOURCE} characters, "
                             "for example 'Rate sheet dated 2027-01-04, page 3'.")
        return source

    def rules_from(tier: GuidelineTier, form: dict) -> dict:
        rules = dict(tier.rules or {})
        for key, label, kind in FIGURES:
            value = parse_figure(form, key, label, kind)
            if value is None:
                rules.pop(key, None)
            else:
                rules[key] = value
        return rules

    def verify_row(ctx: Ctx, request: Request, form: dict):
        lender = find_lender(ctx, request.path_params["lender_id"])
        tier = find_tier(ctx, lender, request.path_params["tier_id"]) if lender is not None else None
        if lender is None or tier is None:
            return not_found(ctx)
        lender_id, tier_id = lender.id, tier.id
        try:
            done = pod.verify_guideline(ctx.s, tier_id, verified_by=ctx.user.email, source=source_of(form),
                                        rules=rules_from(tier, form), now=utcnow())
            message = "verified" if done.id == tier_id else "corrected"
        except ValueError as exc:
            ctx.s.rollback()
            return detail_page(ctx, request, ctx.s.get(Lender, lender_id), problem(exc), 400, (tier_id, form))
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"/admin/lenders/{lender_id}?msg={message}")
    post_route("/lenders/{lender_id}/guidelines/{tier_id}/verify", "settings.write", verify_row)

    def verify_program(ctx: Ctx, request: Request, form: dict):
        lender = find_lender(ctx, request.path_params["lender_id"])
        program = find_program(ctx, lender, request.path_params["program_id"]) if lender is not None else None
        if lender is None or program is None:
            return not_found(ctx)
        lender_id, now = lender.id, utcnow()
        try:
            source = source_of(form)
            if form.get("confirm") != "yes":
                raise ValueError("Tick the box to confirm you checked every figure against the source.")
            rows = ctx.s.scalars(select(GuidelineTier).where(GuidelineTier.program_id == program.id,
                                                             GuidelineTier.status != "retired")).all()
            todo = [t for t in latest_per_name(rows) if row_state(t, now) != "verified"]
            if not todo:
                raise ValueError("Every row of this program is already verified.")
            for t in todo:  # all or nothing: one failure rolls the others back
                pod.verify_guideline(ctx.s, t.id, verified_by=ctx.user.email, source=source, now=now)
        except ValueError as exc:
            ctx.s.rollback()
            return detail_page(ctx, request, ctx.s.get(Lender, lender_id), problem(exc), 400)
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"/admin/lenders/{lender_id}?msg=program")
    post_route("/lenders/{lender_id}/programs/{program_id}/verify", "settings.write", verify_program)

    return router
