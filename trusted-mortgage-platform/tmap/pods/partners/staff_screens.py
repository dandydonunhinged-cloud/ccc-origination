"""Staff screens for partners under /admin/partners, built like the funding screens.

- Reading needs `leads.read`; recording that a borrower agreed to share a loan's stage with the partner needs
  `leads.write`; adding, suspending and reactivating a partner needs `settings.write` (owner only), as the other
  company-wide settings do.
- A partner or referral of another company, or one that belongs to a different partner than the URL names, is
  answered as "not found".
- Pod errors (ValueError) are shown on the page with a 400, never as a server error.
"""
from __future__ import annotations

import hmac
from typing import Callable
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool

from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import (MAX_BODY, Ctx, Raw, _first, back_link, e, redirect, shell, stamp,
                                      table, to_id)
from tmap.pods.intake.screens import choice_field, text_field
from tmap.pods.partners.pod import KINDS, MILESTONES, Partner, Referral

MESSAGES = {"added": "Partner added.", "suspended": "Partner suspended and signed out.",
            "reactivated": "Partner reactivated.", "sharing": "Sharing choice recorded."}
SOURCES = {"partner": "Entered by the partner", "code": "Web form with the partner's code"}


def build_partner_staff_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, pod = registry.get("access"), registry.get("partners")

    def banner(request: Request) -> str:
        text = MESSAGES.get(request.query_params.get("msg", ""))
        return f'<p class="ok" role="status">{e(text)}</p>' if text else ""

    def forbidden(ctx: Ctx, text: str = "Your role does not allow this.") -> HTMLResponse:
        return shell("Not allowed", f"<p>{e(text)}</p>" + back_link("/admin", "Back to the dashboard"),
                     ctx, status=403)

    def not_found(ctx: Ctx, what: str = "partner") -> HTMLResponse:
        return shell("Not found", f'<p class="err" role="alert">No such {e(what)}.</p>'
                     + back_link("/admin/partners", "All partners"), ctx, "Partners", 404)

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
        router.add_api_route(path, endpoint, methods=["GET"], response_class=HTMLResponse, include_in_schema=False)

    async def read_form(request: Request) -> dict[str, str]:
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_BODY:
            raise HTTPException(413, "request too large")
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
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
            form = await read_form(request)
            return await run_in_threadpool(run, request, form)
        router.add_api_route(path, endpoint, methods=["POST"], response_class=HTMLResponse, include_in_schema=False)

    def find_partner(ctx: Ctx, raw_id: str) -> Partner | None:
        pid = to_id(raw_id)
        p = ctx.s.get(Partner, pid) if pid is not None else None
        return p if p is not None and p.company_id == ctx.user.company_id else None

    # -- the list ----------------------------------------------------------------------------
    def counts(ctx: Ctx) -> tuple[dict, dict]:
        total = dict(ctx.s.execute(select(Referral.partner_id, func.count()).where(
            Referral.company_id == ctx.user.company_id).group_by(Referral.partner_id)).all())
        funded = dict(ctx.s.execute(select(Referral.partner_id, func.count()).where(
            Referral.company_id == ctx.user.company_id, Referral.milestone == "loan.funded")
            .group_by(Referral.partner_id)).all())
        return total, funded

    def list_page(ctx: Ctx, request: Request, error: str = "", draft: dict | None = None, status: int = 200):
        body = banner(request) + (f'<p class="err" role="alert">{e(error)}</p>' if error else "")
        total, funded = counts(ctx)
        owner = ctx.can("settings.write")
        rows = []
        for p in ctx.s.scalars(select(Partner).where(Partner.company_id == ctx.user.company_id)
                               .order_by(Partner.full_name, Partner.id)):
            act = ""
            if owner:
                act = Raw(f'<form class="inline" method="post" action="/admin/partners/{p.id}/active">{ctx.csrf()}'
                          f'<input type="hidden" name="active" value="{"0" if p.active else "1"}">'
                          f'<button class="act">{"Suspend" if p.active else "Reactivate"}</button></form>')
            rows.append([Raw(f'<a href="/admin/partners/{p.id}">{e(p.full_name)}</a>'), p.kind, p.business or "",
                         p.code, "Active" if p.active else "Suspended", total.get(p.id, 0), funded.get(p.id, 0), act])
        body += str(table(["Name", "Kind", "Business", "Code", "Status", "Referrals", "Funded", ""], rows))
        if owner:
            d = (draft or {}).get
            kinds = "".join(f'<option value="{k}"{" selected" if k == d("kind", "agent") else ""}>{e(k)}</option>'
                            for k in KINDS)
            body += ("<h2>Add a partner</h2>"
                     f'<form class="box" method="post" action="/admin/partners">{ctx.csrf()}'
                     f'<label>Kind<select name="kind" required>{kinds}</select></label>'
                     f'<label>Name<input name="full_name" required maxlength="200" value="{e(d("full_name", ""))}"></label>'
                     f'<label>Email<input name="email" type="email" required maxlength="320" '
                     f'value="{e(d("email", ""))}"></label>'
                     f'<label>Phone<input name="phone" maxlength="30" value="{e(d("phone", ""))}"></label>'
                     f'<label>Business<input name="business" maxlength="200" value="{e(d("business", ""))}"></label>'
                     f'<label>License number<input name="license_no" maxlength="40" '
                     f'value="{e(d("license_no", ""))}"></label>'
                     f'<label>State (two letters)<input name="state" maxlength="2" value="{e(d("state", ""))}"></label>'
                     "<button>Add partner</button></form>")
        return shell("Partners", body, ctx, "Partners", status)
    get_route("/partners", "leads.read", list_page)

    def add(ctx: Ctx, request: Request, form: dict):
        try:
            pod.add_partner(
                ctx.s, ctx.user.company_id, kind=choice_field(form, "kind", "Kind", KINDS, required=True),
                full_name=text_field(form, "full_name", "Name", 200, required=True) or "",
                email=text_field(form, "email", "Email", 320, required=True) or "",
                phone=text_field(form, "phone", "Phone", 30), business=text_field(form, "business", "Business", 200),
                license_no=text_field(form, "license_no", "License number", 40),
                state=text_field(form, "state", "State", 2), actor=ctx.user.email)
        except ValueError as exc:
            ctx.s.rollback()
            return list_page(ctx, request, str(exc), form, 400)
        ctx.s.commit()
        return redirect("/admin/partners?msg=added")
    post_route("/partners", "settings.write", add)

    def set_active(ctx: Ctx, request: Request, form: dict):
        p = find_partner(ctx, request.path_params["partner_id"])
        if p is None:
            return not_found(ctx)
        on = form.get("active") == "1"
        pod.set_active(ctx.s, p, active=on, actor=ctx.user.email)
        ctx.s.commit()
        return redirect(f"/admin/partners?msg={'reactivated' if on else 'suspended'}")
    post_route("/partners/{partner_id}/active", "settings.write", set_active)

    # -- one partner -------------------------------------------------------------------------------
    def detail(ctx: Ctx, request: Request, error: str = "", status: int = 200):
        p = find_partner(ctx, request.path_params["partner_id"])
        if p is None:
            return not_found(ctx)
        body = banner(request) + (f'<p class="err" role="alert">{e(error)}</p>' if error else "")
        body += back_link("/admin/partners", "All partners")
        facts = (("Kind", p.kind), ("Email", p.email), ("Phone", p.phone or "none"), ("Business", p.business or "none"),
                 ("License", p.license_no or "none"), ("State", p.state or "none"), ("Code", p.code),
                 ("Status", "Active" if p.active else "Suspended"), ("Added by", p.created_by))
        body += ('<dl class="facts">' + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in facts) + "</dl>")
        body += "<h2>Referrals</h2>"
        can_write = ctx.can("leads.write")
        refs = ctx.s.scalars(select(Referral).where(Referral.partner_id == p.id, Referral.company_id == p.company_id)
                             .order_by(Referral.created_at.desc(), Referral.id.desc())).all()
        rows = []
        for r in refs:
            share = ("Allowed" + (f" (recorded by {r.share_recorded_by})" if r.share_recorded_by else "")
                     if r.share_status else "Not allowed")
            form = ""
            if can_write:
                form = Raw(f'<form class="box" method="post" action="/admin/partners/{p.id}/referrals/{r.id}/sharing">'
                           f'{ctx.csrf()}<label><span><input type="checkbox" name="allowed" value="1"'
                           f'{" checked" if r.share_status else ""}> The borrower agreed to share the loan stage'
                           '</span></label><label>How the borrower agreed<input name="note" maxlength="200"></label>'
                           '<button>Record</button></form>')
            rows.append([stamp(r.created_at), r.full_name, r.email or "", r.segment, SOURCES.get(r.source, r.source),
                         MILESTONES.get(r.milestone, r.milestone), share, form])
        body += str(table(["Referred", "Name", "Email", "Kind", "Source", "Stage", "Sharing with partner", ""], rows))
        return shell(f"Partner: {p.full_name}", body, ctx, "Partners", status)
    get_route("/partners/{partner_id}", "leads.read", detail)

    def sharing(ctx: Ctx, request: Request, form: dict):
        p = find_partner(ctx, request.path_params["partner_id"])
        rid = to_id(request.path_params["referral_id"])
        r = ctx.s.get(Referral, rid) if rid is not None else None
        if p is None or r is None or r.partner_id != p.id or r.company_id != p.company_id:
            return not_found(ctx, "referral")
        try:
            pod.record_sharing(ctx.s, r, allowed=form.get("allowed") == "1", actor=ctx.user.email,
                               note=text_field(form, "note", "Note", 200) or "")
        except ValueError as exc:
            ctx.s.rollback()
            return detail(ctx, request, str(exc), 400)
        ctx.s.commit()
        return redirect(f"/admin/partners/{p.id}?msg=sharing")
    post_route("/partners/{partner_id}/referrals/{referral_id}/sharing", "leads.write", sharing)

    return router
