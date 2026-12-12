"""Public website routes: pages, calculators, the lead form and the files search engines read."""
from __future__ import annotations

import json
from html import escape
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool

from tmap.kernel.web import client_ip
from tmap.kernel import bus
from tmap.kernel.models import get_setting
from tmap.pods.capture.pod import LeadIn
from tmap.pods.compliance.pod import Wording
from tmap.pods.site import calc, content, render
from tmap.pods.site.pod import SiteView

MAX_BODY = 64 * 1024
LEAD_TEXT_FIELDS = ("full_name", "email", "phone", "state", "segment", "purpose", "credit_range", "message")


def _first(parsed: dict[str, list[str]]) -> dict[str, str]:
    return {k: v[0] for k, v in parsed.items() if v}


def build_router(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter()
    pod = registry.get("site")

    async def read_form(request: Request) -> dict[str, str]:
        body = await request.body()
        if len(body) > MAX_BODY:
            raise HTTPException(413, "request too large")
        return _first(parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True))

    def html(ctx: render.Ctx, text: str, status: int = 200) -> HTMLResponse:
        response = HTMLResponse(text, status_code=status)
        if ctx.mode == "preview":
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    def serve(path: str) -> HTMLResponse:
        with session_factory() as s:
            ctx = render.make_ctx(s, registry, company_id)
            text = render.render_page(ctx, path)
            if text is None:
                raise HTTPException(404, "page not found")
            try:  # a failed count must never stop a page from loading
                s.add(SiteView(company_id=company_id, path=path))
                s.commit()
            except Exception:  # noqa: BLE001
                s.rollback()
            return html(ctx, text)

    def static_page(path: str):
        def handler():
            return serve(path)
        return handler

    for path in ["/"] + [s.path for s in content.SECTIONS] + ["/calculators", render.THANK_YOU]:
        router.add_api_route(path, static_page(path), methods=["GET"], response_class=HTMLResponse,
                             include_in_schema=False)

    @router.get("/programs/{key}", response_class=HTMLResponse, include_in_schema=False)
    def program(key: str):
        return serve(f"/programs/{key}")

    @router.get("/calculators/{name}", response_class=HTMLResponse, include_in_schema=False)
    def calculator(name: str):
        return serve(f"/calculators/{name}")

    @router.post("/calculators/{name}", response_class=HTMLResponse, include_in_schema=False)
    async def calculator_result(name: str, request: Request):
        if name not in calc.CALCULATORS:
            raise HTTPException(404, "page not found")
        values = await read_form(request)

        def work():
            with session_factory() as s:
                ctx = render.make_ctx(s, registry, company_id)
                try:
                    return html(ctx, render.calculator_page(ctx, name, values, result=calc.run(name, values)))
                except ValueError as exc:
                    return html(ctx, render.calculator_page(ctx, name, values, error=str(exc)), 422)

        return await run_in_threadpool(work)

    @router.post("/api/calc/{name}")
    async def calc_api(name: str, request: Request):
        if name not in calc.CALCULATORS:
            raise HTTPException(404, "unknown calculator")
        try:
            raw = json.loads((await request.body()) or b"{}")
            if not isinstance(raw, dict):
                raise ValueError("send a JSON object of numbers")
            result = calc.run(name, raw)
        except (ValueError, json.JSONDecodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return {"calculator": name, "result": {k: str(v) for k, v in result.items()}}

    # -- the lead form -----------------------------------------------------------------------------
    def lead_from_form(form: dict[str, str]) -> LeadIn:
        data: dict = {k: form[k].strip() for k in LEAD_TEXT_FIELDS if form.get(k, "").strip()}
        data["source"] = render.SOURCE_PREFIX + source_path(form)
        data["consent_email"] = "consent_email" in form
        data["consent_sms"] = "consent_sms" in form
        data["website"] = form.get("website") or None
        return LeadIn(**data)

    def source_path(form: dict[str, str]) -> str:
        path = form.get("source", "")[len(render.SOURCE_PREFIX):] if form.get("source", "").startswith(
            render.SOURCE_PREFIX) else ""
        return path if path in render.form_page_paths() else "/"

    def shown_consent_version(s, form: dict[str, str]) -> str:
        """The consent wording version the form displayed. The value comes from the browser, so it is
        accepted only if it names wording that exists (or the built-in draft); otherwise the version
        current now is recorded, which is what a form rendered moments ago would have shown."""
        parts = dict(p.split(":", 1) for p in form.get("consent_version", "").split(";") if ":" in p)

        def ok(channel: str) -> str | None:
            v = parts.get(channel, "")
            if v == "draft":  # the built-in text always exists, even after counsel publishes a version
                return v
            if v.isdigit() and s.scalar(select(func.count()).select_from(Wording).where(
                    Wording.company_id == company_id, Wording.key == f"consent_{channel}",
                    Wording.version == int(v))):
                return v
            return None

        email_v, sms_v = ok("email"), ok("sms")
        if email_v is None or sms_v is None:
            return render.make_ctx(s, registry, company_id).consent_version
        return render.consent_version_label(email_v, sms_v)

    def field_errors(exc: ValidationError) -> dict[str, str]:
        errors = {}
        for e in exc.errors():
            name = str(e["loc"][0]) if e["loc"] else ""
            errors.setdefault(name, render.FIELD_ERRORS.get(name, "Please check this field."))
        return errors

    def take(form: dict[str, str], ip: str | None):
        """Returns a redirect when the request is done, or the re-rendered form with errors."""
        try:
            lead = lead_from_form(form)
        except ValidationError as exc:
            if form.get("website"):  # a bot: no lead, no clue
                return RedirectResponse(render.THANK_YOU, status_code=303)
            errors = field_errors(exc)
            with session_factory() as s:
                ctx = render.make_ctx(s, registry, company_id)
                path = source_path(form)
                state = render.FormState(values=form, errors=errors)
                if path in render.form_page_paths():
                    return html(ctx, render.render_page(ctx, path, state), 422)
                return html(ctx, render.plain_apply_error(ctx, state), 422)
        with session_factory() as s:
            registry.get("capture").submit(s, company_id, lead, ip=ip,
                                           consent_text_version=shown_consent_version(s, form))
            s.commit()
            bus.run_cycle(s, registry, in_request=True)
        return RedirectResponse(render.THANK_YOU, status_code=303)

    @router.post("/apply", include_in_schema=False)
    async def apply(request: Request):
        form = await read_form(request)
        return await run_in_threadpool(take, form, client_ip(request))

    # -- files for search engines ------------------------------------------------------------------
    def base_url(s, request: Request) -> str:
        return str(get_setting(s, company_id, "public_base_url", "") or str(request.base_url)).rstrip("/")

    @router.get("/robots.txt", include_in_schema=False)
    def robots(request: Request):
        with session_factory() as s:
            if render.make_ctx(s, registry, company_id).mode == "preview":
                return PlainTextResponse("User-agent: *\nDisallow: /\n")
            return PlainTextResponse(f"User-agent: *\nDisallow: /api/\nDisallow: /apply\n\n"
                                     f"Sitemap: {base_url(s, request)}/sitemap.xml\n")

    @router.get("/sitemap.xml", include_in_schema=False)
    def sitemap(request: Request):
        with session_factory() as s:
            if render.make_ctx(s, registry, company_id).mode == "preview":
                raise HTTPException(404, "not found")
            base = base_url(s, request)
        urls = "".join(f"<url><loc>{escape(base + p)}</loc></url>" for p in render.page_paths()
                       if p != render.THANK_YOU)
        return Response('<?xml version="1.0" encoding="UTF-8"?>'
                        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>',
                        media_type="application/xml")

    pod.known_routes = frozenset((m, r.path) for r in router.routes for m in getattr(r, "methods", ()))
    return router
