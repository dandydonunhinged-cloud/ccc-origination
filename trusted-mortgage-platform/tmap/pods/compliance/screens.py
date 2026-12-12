"""Staff screens for the licence register (/admin/compliance/licences).

Built like the compensation screens (same session handling, CSRF, headers and escaping):
- Reading needs `leads.read`; recording or withdrawing a licence needs `settings.write` (owner only), because a
  licence is what opens consumer lending.
- Licence numbers appear on these staff pages only, never on a public or borrower page.
- Pod errors (ValueError) are shown on the page with a 400, never as a server error.
"""
from __future__ import annotations

import hmac
from datetime import date
from typing import Callable
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from starlette.concurrency import run_in_threadpool

from tmap.kernel import bus
from tmap.kernel.db import utcnow
from tmap.kernel.models import DEFAULT_MARKETS, get_setting
from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import MAX_BODY, Ctx, Raw, _first, back_link, e, redirect, shell, stamp, table, to_id
from tmap.pods.closing.screens import iso_date
from tmap.pods.compliance.pod import LICENCE_KINDS, Licence
from tmap.pods.intake.screens import text_field

MESSAGES = {"recorded": "Licence recorded.", "withdrawn": "Licence withdrawn."}
KIND_LABELS = {"company": "Company", "originator": "Loan originator"}


def licence_status(row: Licence, today: date) -> str:
    if row.revoked_at is not None:
        return "withdrawn"
    if row.effective_on > today:
        return "not yet in effect"
    if row.expires_on is not None and row.expires_on <= today:
        return "expired"
    return "active"


def build_licence_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, pod = registry.get("access"), registry.get("compliance")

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

    # -- the page ----------------------------------------------------------------------
    def summary(ctx: Ctx, rows: list[Licence], today: date) -> str:
        markets = get_setting(ctx.s, ctx.user.company_id, "enabled_markets", DEFAULT_MARKETS)
        states = sorted({r.state for r in rows} | {m["state"] for m in markets if m["segment"] == "consumer"})
        if not states:
            return '<p class="hint">No licences are recorded and no consumer market is switched on.</p>'
        out = "<ul>"
        for state in states:
            gap = pod.consumer_licence_gap(ctx.s, ctx.user.company_id, state, today)
            out += (f"<li>Consumer lending in {e(state)}: "
                    + ("<strong>open</strong>" if not gap else f"<strong>closed</strong> — {e(gap)}") + "</li>")
        return out + "</ul>"

    def withdraw_form(ctx: Ctx, row: Licence) -> Raw:
        return Raw(f'<form class="inline" method="post" action="/admin/compliance/licences/{row.id}/withdraw">'
                   f'{ctx.csrf()}<input name="reason" maxlength="300" required '
                   f'placeholder="Why withdraw? (5+ characters)" aria-label="Reason for withdrawing licence {row.id}">'
                   "<button>Withdraw</button></form>")

    def page(ctx: Ctx, request: Request, error: str = "", status: int = 200):
        today = utcnow().date()
        rows = pod.licences(ctx.s, ctx.user.company_id)
        msg = MESSAGES.get(request.query_params.get("msg", ""))
        body = f'<p class="ok" role="status">{e(msg)}</p>' if msg and not error else ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link("/admin/compliance", "Compliance")
        body += ('<p class="hint">Consumer lending opens in a state only while both the company licence and the '
                 "loan originator licence are active there. Licence numbers are shown on this page only.</p>")
        body += "<h2>Consumer lending by state</h2>" + summary(ctx, rows, today)
        owner = ctx.can("settings.write")
        table_rows = []
        for r in rows:
            status_text = licence_status(r, today)
            action = withdraw_form(ctx, r) if owner and status_text != "withdrawn" else ""
            if status_text == "withdrawn":
                action = f"Withdrawn: {r.revoked_reason or ''}"
            table_rows.append([r.state, KIND_LABELS.get(r.kind, r.kind), r.holder, r.number,
                               r.effective_on.isoformat(), r.expires_on.isoformat() if r.expires_on else "none",
                               status_text, r.source, f"{r.recorded_by}, {stamp(r.recorded_at)}", action])
        body += "<h2>Licences</h2>" + str(table(
            ["State", "Kind", "Holder", "Number", "Effective", "Expires", "Status", "Source", "Recorded by", ""],
            table_rows))
        if owner:
            kinds = "".join(f'<option value="{k}">{e(v)}</option>' for k, v in LICENCE_KINDS.items())
            body += ("<h2>Record a licence</h2>"
                     f'<form class="box" method="post" action="/admin/compliance/licences">{ctx.csrf()}'
                     '<label>State (two letters)<input name="state" maxlength="2" required autocomplete="off"></label>'
                     f'<label>Kind<select name="kind" required>{kinds}</select></label>'
                     '<label>Holder<input name="holder" maxlength="200" required></label>'
                     '<label>Licence number<input name="number" maxlength="40" required autocomplete="off"></label>'
                     '<label>Effective on<input type="date" name="effective_on" required></label>'
                     '<label>Expires on (leave blank if it does not expire)'
                     '<input type="date" name="expires_on"></label>'
                     '<label>Where it was checked (10+ characters)<input name="source" maxlength="300" required '
                     'placeholder="NMLS Consumer Access, checked 2026-12-07"></label>'
                     "<button>Record licence</button></form>")
        return shell("Licences", body, ctx, "Compliance", status)
    get_route("/compliance/licences", "leads.read", lambda ctx, request: page(ctx, request))

    def finish(ctx: Ctx, message: str):
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"/admin/compliance/licences?msg={message}")

    def record(ctx: Ctx, request: Request, form: dict):
        try:
            expires = iso_date(form, "expires_on", "Expires on") if form.get("expires_on", "").strip() else None
            pod.record_licence(
                ctx.s, ctx.user.company_id, state=text_field(form, "state", "State", 2, required=True),
                kind=form.get("kind", ""), holder=text_field(form, "holder", "Holder", 200, required=True),
                number=text_field(form, "number", "Licence number", 40, required=True),
                effective_on=iso_date(form, "effective_on", "Effective on"), expires_on=expires,
                source=text_field(form, "source", "Source", 300, required=True), actor=ctx.user.email)
        except ValueError as exc:
            ctx.s.rollback()
            return page(ctx, request, _sentence(str(exc)), 400)
        return finish(ctx, "recorded")
    post_route("/compliance/licences", "settings.write", record)

    def withdraw(ctx: Ctx, request: Request, form: dict):
        licence_id = to_id(request.path_params["licence_id"])
        row = ctx.s.get(Licence, licence_id) if licence_id is not None else None
        if row is None or row.company_id != ctx.user.company_id:
            return shell("Not found", '<p class="err" role="alert">No such licence.</p>'
                         + back_link("/admin/compliance/licences", "All licences"), ctx, "Compliance", 404)
        try:
            pod.revoke_licence(ctx.s, row, reason=form.get("reason", ""), actor=ctx.user.email)
        except ValueError as exc:
            ctx.s.rollback()
            return page(ctx, request, _sentence(str(exc)), 400)
        return finish(ctx, "withdrawn")
    post_route("/compliance/licences/{licence_id}/withdraw", "settings.write", withdraw)

    return router


def _sentence(text: str) -> str:
    """Pod messages are lower-case fragments; the field helpers already write full sentences."""
    return text[:1].upper() + text[1:] + ("" if text.endswith(".") else ".")
