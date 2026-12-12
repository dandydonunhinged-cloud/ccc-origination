"""Staff screens for the yearly QM / high-cost thresholds and the weekly average prime offer rates (APOR).

Built like the compensation screens (same session handling, CSRF, headers and escaping):
- Reading needs `leads.read`, the same as the rest of the compliance area (no role has a separate `settings.read`).
- Entering a threshold or a rate needs `settings.write` (owner only): these figures decide whether a loan passes
  the QM, HPML and high-cost tests, so the person who typed them in and the source they checked are kept.
- Numbers and dates are checked here first, so a typo is answered with a plain sentence and a 400, and nothing is
  written. Pod errors (ValueError) are shown the same way.
- The thresholds are per company; a figure typed for one company is never seen by another.
"""
from __future__ import annotations

import hmac
import re
from datetime import timedelta
from decimal import Decimal
from typing import Callable
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool

from tmap.kernel import bus
from tmap.kernel.db import utcnow
from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import MAX_BODY, Ctx, _first, back_link, e, redirect, shell, stamp, table
from tmap.pods.closing.screens import iso_date
from tmap.pods.disclosures.pod import Apor, RegThreshold
from tmap.pods.disclosures.qm import THRESHOLD_KEYS
from tmap.pods.intake.screens import choice_field, dollars, int_field, money_field, text_field

MESSAGES = {"threshold": "Threshold saved.", "apor": "Rate added."}
PAGE_SIZE = 50
FIRST_YEAR = 2014                      # the ability-to-repay rule took effect this year
FIRST_RATE_DAY_YEAR = 2010
RATE_SHAPE = re.compile(r"[0-9]{1,2}(\.[0-9]{1,4})?")
PRODUCT_LABELS = {"fixed": "Fixed rate", "variable": "Adjustable rate"}


def sentence(text: str) -> str:
    return text[:1].upper() + text[1:] + ("" if text.endswith((".", "?", "!")) else ".")


def build_threshold_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, pod = registry.get("access"), registry.get("disclosures")

    def forbidden(ctx: Ctx, text: str = "Your role does not allow this.") -> HTMLResponse:
        return shell("Not allowed", f"<p>{e(text)}</p>" + back_link("/admin", "Back to the dashboard"),
                     ctx, status=403)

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

    def banner(request: Request, error: str) -> str:
        msg = MESSAGES.get(request.query_params.get("msg", ""))
        if error:
            return f'<p class="err" role="alert">{e(error)}</p>'
        return f'<p class="ok" role="status">{e(msg)}</p>' if msg else ""

    def commit_and_go(ctx: Ctx, where: str, message: str):
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"{where}?msg={message}")

    # -- yearly thresholds -------------------------------------------------------------
    def thresholds_page(ctx: Ctx, request: Request, error: str = "", status: int = 200):
        cid, this_year = ctx.user.company_id, utcnow().year
        rows_in = list(ctx.s.scalars(select(RegThreshold).where(RegThreshold.company_id == cid)))
        have = {(r.year, r.key): r for r in rows_in}
        years = sorted({r.year for r in rows_in} | {this_year}, reverse=True)
        body = banner(request, error) + back_link("/admin/compliance", "Compliance")
        missing = [k for k in THRESHOLD_KEYS if (this_year, k) not in have]
        if missing:
            body += (f'<div class="tile warn" role="alert"><b>{len(missing)} not verified for {this_year}</b>'
                     "Loans consummated this year cannot pass the QM, HPML or high-cost tests until these are "
                     "entered: <ul>" + "".join(f"<li>{e(THRESHOLD_KEYS[k])}</li>" for k in missing) + "</ul></div>")
        else:
            body += f'<p class="ok" role="status">All {len(THRESHOLD_KEYS)} thresholds are verified for {this_year}.</p>'
        for year in years:
            rows = []
            for key, label in THRESHOLD_KEYS.items():
                r = have.get((year, key))
                rows.append([f"{label} ({key})", dollars(r.amount_cents) if r else "Not set",
                             r.source if r else "", f"{r.verified_by}, {stamp(r.verified_at)}" if r else ""])
            body += f"<h2>{year}</h2>" + str(table(
                ["Threshold", "Value", "Source", "Verified by"], rows,
                (lambda i, y=year: '"overdue"' if y == this_year and (y, list(THRESHOLD_KEYS)[i]) not in have else "")))
        if ctx.can("settings.write"):
            choices = "".join(f'<option value="{e(k)}">{e(v)} ({e(k)})</option>' for k, v in THRESHOLD_KEYS.items())
            body += ("<h2>Set a threshold</h2>"
                     '<p class="hint">Copy the figure from the Federal Register notice or the CFPB page, and name '
                     "where you read it. Setting a key and year that already exist replaces the value.</p>"
                     f'<form class="box" method="post" action="/admin/compliance/thresholds">{ctx.csrf()}'
                     f'<label>Threshold<select name="key" required>{choices}</select></label>'
                     f'<label>Year<input name="year" inputmode="numeric" maxlength="4" value="{this_year}" required>'
                     "</label>"
                     '<label>Dollar amount<input name="amount" inputmode="decimal" maxlength="24" '
                     'autocomplete="off" required placeholder="$130,461"></label>'
                     '<label>Source (10+ characters)<input name="source" maxlength="300" required '
                     'placeholder="CFPB final rule, 12 CFR 1026.43 annual adjustment, published ..."></label>'
                     "<button>Save threshold</button></form>")
        return shell("QM and high-cost thresholds", body, ctx, "Compliance", status)
    get_route("/compliance/thresholds", "leads.read", lambda ctx, request: thresholds_page(ctx, request))

    def save_threshold(ctx: Ctx, request: Request, form: dict):
        try:
            key = choice_field(form, "key", "Threshold", list(THRESHOLD_KEYS), required=True)
            year = int_field(form, "year", "Year", FIRST_YEAR, utcnow().year + 1)
            if year is None:
                raise ValueError("Year is required.")
            amount = money_field(form, "amount", "Dollar amount")
            if amount is None:
                raise ValueError("Dollar amount is required.")
            source = text_field(form, "source", "Source", 300, required=True)
            if len(source) < 10:
                raise ValueError("Source must be at least 10 characters. Name the Federal Register notice "
                                 "or CFPB page.")
            pod.set_threshold(ctx.s, ctx.user.company_id, key=key, year=year, amount=amount, source=source,
                              actor=ctx.user.email)
        except ValueError as exc:
            ctx.s.rollback()
            return thresholds_page(ctx, request, sentence(str(exc)), 400)
        return commit_and_go(ctx, "/admin/compliance/thresholds", "threshold")
    post_route("/compliance/thresholds", "settings.write", save_threshold)

    # -- average prime offer rates -----------------------------------------------------
    def apor_page(ctx: Ctx, request: Request, error: str = "", status: int = 200):
        cid = ctx.user.company_id
        total = ctx.s.scalar(select(func.count()).select_from(Apor).where(Apor.company_id == cid)) or 0
        pages = max(1, -(-total // PAGE_SIZE))
        raw = request.query_params.get("page", "1")
        page = min(max(int(raw), 1), pages) if raw.isascii() and raw.isdigit() and len(raw) < 9 else 1
        rows_in = ctx.s.scalars(select(Apor).where(Apor.company_id == cid).order_by(
            Apor.effective_on.desc(), Apor.product, Apor.term_years, Apor.id.desc())
            .limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)).all()
        body = banner(request, error) + back_link("/admin/compliance", "Compliance")
        body += (f"<p>{total} rate(s). Page {page} of {pages}.</p>"
                 + str(table(["Effective", "Product", "Term (years)", "Rate", "Source", "Entered by"],
                             [[f"{r.effective_on:%a %b %d, %Y}", PRODUCT_LABELS.get(r.product, r.product),
                               r.term_years, f"{r.rate_pct}%", r.source, r.entered_by] for r in rows_in])))
        nav = []
        if page > 1:
            nav.append(f'<a href="/admin/compliance/apor?page={page - 1}">Newer</a>')
        if page < pages:
            nav.append(f'<a href="/admin/compliance/apor?page={page + 1}">Older</a>')
        body += f"<p>{' | '.join(nav)}</p>" if nav else ""
        if ctx.can("settings.write"):
            products = "".join(f'<option value="{k}">{e(v)}</option>' for k, v in PRODUCT_LABELS.items())
            body += ("<h2>Add a rate</h2>"
                     '<p class="hint">One line from the FFIEC rate spread table. For an adjustable rate, the term '
                     "is the initial fixed period.</p>"
                     f'<form class="box" method="post" action="/admin/compliance/apor">{ctx.csrf()}'
                     f'<label>Effective on<input type="date" name="effective_on" required></label>'
                     f'<label>Product<select name="product" required>{products}</select></label>'
                     '<label>Term in years (1 to 50)<input name="term_years" inputmode="numeric" maxlength="2" '
                     'required></label>'
                     '<label>Rate, percent<input name="rate_pct" inputmode="decimal" maxlength="7" '
                     'autocomplete="off" required placeholder="6.375"></label>'
                     '<label>Source<input name="source" maxlength="300" required '
                     'placeholder="FFIEC rate spread table, week of ..."></label>'
                     "<button>Add rate</button></form>")
        return shell("Average prime offer rates", body, ctx, "Compliance", status)
    get_route("/compliance/apor", "leads.read", lambda ctx, request: apor_page(ctx, request))

    def add_apor(ctx: Ctx, request: Request, form: dict):
        try:
            effective_on = iso_date(form, "effective_on", "Effective date")
            if not (FIRST_RATE_DAY_YEAR <= effective_on.year and effective_on <= utcnow().date() + timedelta(days=30)):
                raise ValueError("Effective date is out of range: it cannot be before 2010 or more than "
                                 "30 days ahead.")
            product = choice_field(form, "product", "Product", list(PRODUCT_LABELS), required=True)
            term = int_field(form, "term_years", "Term", 1, 50)
            if term is None:
                raise ValueError("Term is required.")
            raw = form.get("rate_pct", "").strip()
            if not RATE_SHAPE.fullmatch(raw) or not Decimal(0) < Decimal(raw) < Decimal(25):
                raise ValueError("Rate must be a percent more than 0 and under 25, with at most four decimals, "
                                 "like 6.375.")
            source = text_field(form, "source", "Source", 300, required=True)
            same = ctx.s.scalar(select(Apor.id).where(
                Apor.company_id == ctx.user.company_id, Apor.effective_on == effective_on, Apor.product == product,
                Apor.term_years == term))
            if same is not None:
                raise ValueError("That product and term already has a rate for that date.")
            pod.add_apor(ctx.s, ctx.user.company_id, effective_on=effective_on, product=product, term_years=term,
                         rate_pct=raw, source=source, actor=ctx.user.email)
        except ValueError as exc:
            ctx.s.rollback()
            return apor_page(ctx, request, sentence(str(exc)), 400)
        return commit_and_go(ctx, "/admin/compliance/apor", "apor")
    post_route("/compliance/apor", "settings.write", add_apor)

    return router
