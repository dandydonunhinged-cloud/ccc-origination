"""Go-live readiness page (/admin/readiness) and the company profile form.

- Reading needs `leads.read`. The server-settings section needs `system.read`, and even then shows
  setting names only, never values.
- Saving the company profile needs `settings.write` (owner): the postal address goes on every
  marketing email and on the site's disclosures, so it is an owner's statement.
"""
from __future__ import annotations

import hmac
from typing import Callable
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from starlette.concurrency import run_in_threadpool

from tmap.kernel import readiness
from tmap.kernel.models import get_setting, set_setting
from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import MAX_BODY, Ctx, _first, back_link, e, redirect, shell

LABELS = {readiness.BLOCKER: "Must fix", readiness.WARNING: "Should fix", readiness.OK: "Done"}
PROFILE = (("company_name", "Company legal name", 200),
           ("company_postal_address", "Postal address (shown on marketing email and the site)", 300),
           ("company_nmls_id", "Company NMLS ID (optional)", 20),
           ("timezone", "Time zone (for example America/Chicago)", 60))


def clean_profile(form: dict[str, str]) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for key, label, limit in PROFILE:
        value = " ".join(form.get(key, "").split())
        if len(value) > limit:
            raise ValueError(f"{label.split(' (')[0]} is longer than {limit} characters.")
        out[key] = value or None
    if not out["company_name"]:
        raise ValueError("Enter the company legal name.")
    address = out["company_postal_address"]
    if address is not None and (len(address) < 10 or not any(c.isdigit() for c in address)):
        raise ValueError("Enter a full postal address: street or PO box, city, state and ZIP.")
    nmls = out["company_nmls_id"]
    if nmls is not None and not (nmls.isdigit() and 1 <= len(nmls) <= 12):
        raise ValueError("The NMLS ID is digits only.")
    tz = out["timezone"]
    if tz is not None:
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"{tz} is not a time zone name.") from None
    return out


def build_readiness_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access = registry.get("access")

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
                if not hmac.compare_digest(form.get("csrf_token", "").encode(), ctx.staff.csrf_token.encode()):
                    return forbidden(ctx, "The form has expired or was not sent from this site. Reload and try again.")
                if not ctx.can(permission):
                    return forbidden(ctx)
                return fn(ctx, request, form)

        async def endpoint(request: Request):
            return await run_in_threadpool(run, request, await read_form(request))
        router.add_api_route(path, endpoint, methods=["POST"], response_class=HTMLResponse,
                             include_in_schema=False)

    def items_list(items: list[readiness.Item]) -> str:
        order = {readiness.BLOCKER: 0, readiness.WARNING: 1, readiness.OK: 2}
        out = '<ul class="readiness">'
        for item in sorted(items, key=lambda i: order[i.status]):
            out += f'<li><strong class="st-{item.status}">{e(LABELS[item.status])}</strong> — {e(item.title)}'
            if item.detail:
                out += f"<br>{e(item.detail)}"
                if item.where:
                    out += f' <a href="{e(item.where)}">Go there</a>'
            out += "</li>"
        return out + "</ul>"

    def profile_form(ctx: Ctx, draft: dict[str, str] | None = None) -> str:
        fields = ""
        for key, label, limit in PROFILE:
            value = draft.get(key, "") if draft is not None else (get_setting(ctx.s, ctx.user.company_id, key) or "")
            fields += (f'<label>{e(label)}<input name="{key}" maxlength="{limit}" value="{e(value)}"'
                       + (" required" if key == "company_name" else "") + "></label>")
        return (f'<form class="box" method="post" action="/admin/readiness/profile">{ctx.csrf()}'
                f"{fields}<button>Save company profile</button></form>")

    def page(ctx: Ctx, request: Request, error: str = "", draft: dict[str, str] | None = None, status: int = 200):
        business = readiness.business_items(ctx.s, registry, ctx.user.company_id)
        env_items = readiness.environment_items() if ctx.can("system.read") else []
        blockers = sum(i.status == readiness.BLOCKER for i in business + env_items)
        body = ""
        if request.query_params.get("msg") == "saved" and not error:
            body += '<p class="ok" role="status">Company profile saved.</p>'
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += ('<p class="hint">What still stands between this system and taking real investor and commercial '
                 "loans. Consumer loans also need the state licences, recorded under Compliance.</p>")
        body += (f"<p><strong>{blockers} item(s) must be fixed before going live.</strong></p>" if blockers
                 else "<p><strong>Nothing blocks going live.</strong></p>")
        body += "<h2>Business</h2>" + items_list(business)
        if env_items:
            mode = "production" if readiness.is_production() else "development"
            body += (f"<h2>Server settings</h2><p class=\"hint\">This server is running in {mode} mode. In "
                     "production mode it will not start while a server setting below is marked Must fix. "
                     "Setting values are never shown here.</p>" + items_list(env_items))
        body += '<h2 id="profile">Company profile</h2>'
        body += (profile_form(ctx, draft) if ctx.can("settings.write")
                 else '<p class="hint">Only an owner can change the company profile.</p>')
        return shell("Go-live readiness", body, ctx, "Readiness", status)
    get_route("/readiness", "leads.read", lambda ctx, request: page(ctx, request))

    def save_profile(ctx: Ctx, request: Request, form: dict):
        try:
            values = clean_profile(form)
        except ValueError as exc:
            return page(ctx, request, str(exc), draft={k: form.get(k, "") for k, _, _ in PROFILE}, status=400)
        for key, value in values.items():
            if get_setting(ctx.s, ctx.user.company_id, key) != value:
                set_setting(ctx.s, ctx.user.company_id, key, value, actor=ctx.user.email)
        ctx.s.commit()
        return redirect("/admin/readiness?msg=saved#profile")
    post_route("/readiness/profile", "settings.write", save_profile)

    return router
