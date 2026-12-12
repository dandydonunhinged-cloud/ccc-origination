"""Staff admin screens: server-rendered HTML on top of the access pod.

Private pages, so none of the public site's layout or disclosures. Rules every screen follows:
- no scripts and no external requests; everything is escaped on the way out (`Raw` marks the few
  strings that are already safe HTML, anything else a table or template is given is escaped);
- not signed in -> 303 to sign-in; signed in but second factor not set up -> 303 to set it up;
- every POST carries a `csrf_token` field that must equal the session's token (403 otherwise);
  the sign-in POST has no session yet, so it must come from the same origin instead;
- the role is checked with `can()`; write controls are only drawn for roles that may use them;
- after a write: commit, then run the event cycle, as the API does.
"""
from __future__ import annotations

import csv
import hmac
import json
import os
from dataclasses import dataclass
from datetime import timedelta
from html import escape
from typing import Callable
from urllib.parse import parse_qs, quote, urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool

from tmap.kernel.web import client_ip
from tmap.kernel import bus, crypto
from tmap.kernel.db import utcnow
from tmap.kernel.models import AuditLog, Company, Delivery, Fault, OptimizationRun, Task, audit, get_setting
from tmap.pods.access.pod import SESSION_HOURS, Credential, SignInError, can
from tmap.pods.access.routes import COOKIE
from tmap.pods.capture.pod import normalize_phone
from tmap.pods.compliance.pod import Suppression, Wording
from tmap.pods.crm.pod import STAGES, Contact, Lead
from tmap.pods.outreach.pod import Message, Template
from tmap.pods.prospecting.pod import SEGMENTS, Prospect, ProspectList

MAX_BODY = 64 * 1024
MAX_IMPORT_BODY = 2 * 1024 * 1024
ROUTES = ("pipeline", "refer_out", "hold")

MESSAGES = {
    "stage": "Stage changed.", "task": "Task marked done.", "import": "Import finished.",
    "suppress": "Address added to the do-not-contact list.", "markets": "Markets saved.",
    "wording": "Wording published.", "review": "Rules review recorded.",
}

OUTCOME_LABELS = {"funded": "Funded", "withdrawn": "Withdrawn by the borrower", "denied": "Denied",
                  "incomplete": "Closed as incomplete"}

CSS = """
*{box-sizing:border-box}
body{margin:0;font:1rem/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:#1d2733;background:#f4f6f8}
a{color:#0b4f8a}
header.top{background:#12304d;color:#fff;padding:.6rem 1rem}
header.top .bar{max-width:72rem;margin:0 auto;display:flex;flex-wrap:wrap;gap:.5rem 1rem;align-items:center;justify-content:space-between}
header.top form{display:inline;margin:0}
header.top .who{font-size:.9rem}
header.top button{font:inherit;font-size:.85rem;padding:.25rem .6rem;border:1px solid #fff;background:transparent;color:#fff;border-radius:.3rem;cursor:pointer}
nav{background:#fff;border-bottom:1px solid #d9e0e7}
nav ul{max-width:72rem;margin:0 auto;padding:.4rem 1rem;list-style:none;display:flex;flex-wrap:wrap;gap:.25rem 1.1rem}
nav a[aria-current]{font-weight:700;text-decoration:none;color:#12304d}
main{max-width:72rem;margin:0 auto;padding:1rem 1rem 3rem}
h1{font-size:1.6rem;margin:.4rem 0 .8rem}
h2{font-size:1.2rem;margin:1.8rem 0 .5rem}
.tiles{display:grid;gap:.8rem;grid-template-columns:repeat(auto-fit,minmax(11rem,1fr))}
.tile{background:#fff;border:1px solid #d9e0e7;border-radius:.5rem;padding:.8rem 1rem}
.tile b{display:block;font-size:1.8rem;line-height:1.1}
.tile.warn{border-color:#b42318;background:#fff1f0}
table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #d9e0e7}
th,td{text-align:left;padding:.4rem .6rem;border-bottom:1px solid #e3e8ee;vertical-align:top;font-size:.93rem}
th{background:#eef2f6}
tr.overdue td{background:#fff1f0;color:#7a1410}
.wrap{overflow-x:auto}
form.box{background:#fff;border:1px solid #d9e0e7;border-radius:.5rem;padding:1rem;display:grid;gap:.7rem;max-width:36rem;margin:.6rem 0}
form label{display:grid;gap:.2rem;font-weight:600}
form input,form select,form textarea{font:inherit;padding:.5rem;border:1px solid #8a97a5;border-radius:.3rem;min-height:2.4rem;width:100%}
button.act,form.box button{font:inherit;font-weight:700;padding:.5rem .9rem;border:0;border-radius:.3rem;background:#0b4f8a;color:#fff;cursor:pointer}
form.inline{display:inline;margin:0 .3rem .3rem 0}
.hint{font-weight:400;color:#53616f;font-size:.88rem}
.err{color:#9b1c1c;font-weight:700}
.readiness li{margin:.5rem 0}.st-blocker{color:#9b1c1c}.st-warning{color:#8a5a00}.st-ok{color:#1a7f37}
.ok{background:#e7f6ec;border:1px solid #9bd3ae;padding:.5rem .8rem;border-radius:.3rem}
dl.facts{display:grid;grid-template-columns:max-content 1fr;gap:.2rem 1rem}
dl.facts dt{font-weight:600}
dl.facts dd{margin:0}
code,pre{background:#eef2f6;padding:.1rem .3rem;border-radius:.2rem;word-break:break-all}
pre{padding:.5rem;white-space:pre-wrap}
@media(max-width:40rem){main{padding:.8rem .7rem 3rem}}
"""

HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                                "base-uri 'none'; frame-ancestors 'none'"),
}


class Raw(str):
    """Text that is already safe HTML. Everything else is escaped."""


def e(value) -> str:
    return escape("" if value is None else str(value), quote=True)


def cell(value) -> str:
    return value if isinstance(value, Raw) else e(value)


def stamp(dt) -> str:
    return dt.strftime("%Y-%m-%d %H:%M UTC") if dt else ""


def table(headers: list[str], rows: list[list], row_class: Callable[[int], str] | None = None) -> Raw:
    if not rows:
        return Raw('<p class="hint">Nothing to show.</p>')
    head = "".join(f"<th scope=\"col\">{e(h)}</th>" for h in headers)
    body = "".join(
        f'<tr{" class=%s" % row_class(i) if row_class and row_class(i) else ""}>'
        + "".join(f"<td>{cell(c)}</td>" for c in row) + "</tr>" for i, row in enumerate(rows))
    return Raw(f'<div class="wrap"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>')


@dataclass
class Ctx:
    s: object
    user: object
    staff: object

    def csrf(self) -> Raw:
        return Raw(f'<input type="hidden" name="csrf_token" value="{e(self.staff.csrf_token)}">')

    def can(self, permission: str) -> bool:
        return can(self.user, permission)


NAV = [("Dashboard", "/admin", None), ("Leads", "/admin/leads", "leads.read"),
       ("Loans", "/admin/loans", "leads.read"), ("Tasks", "/admin/tasks", "tasks.read"), ("Prospects", "/admin/prospects", "leads.read"),
       ("Outreach", "/admin/outreach", "leads.read"), ("Compliance", "/admin/compliance", "leads.read"),
       ("Partners", "/admin/partners", "leads.read"), ("Lenders", "/admin/lenders", "leads.read"),
       ("Readiness", "/admin/readiness", "leads.read"), ("System", "/admin/system", "system.read")]


def respond(text: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(text, status_code=status, headers=HEADERS)


def redirect(url: str, cookie: tuple[str, str, bool] | None = None, clear: bool = False) -> RedirectResponse:
    r = RedirectResponse(url, status_code=303, headers=HEADERS)
    if cookie:
        raw, _, secure = cookie
        r.set_cookie(COOKIE, raw, max_age=SESSION_HOURS * 3600, httponly=True, secure=secure,
                     samesite="strict", path="/")
    if clear:
        r.delete_cookie(COOKIE, path="/")
    return r


def shell(title: str, body: str, ctx: Ctx | None = None, active: str = "", status: int = 200) -> HTMLResponse:
    who = nav = ""
    if ctx is not None:
        who = (f'<span class="who">{e(ctx.user.email)} ({e(ctx.user.role)})</span>'
               f'<form method="post" action="/admin/sign-out">{ctx.csrf()}<button>Sign out</button></form>')
        if not ctx.staff.must_enrol:
            links = "".join(
                f'<li><a href="{href}"{" aria-current=\"page\"" if label == active else ""}>{label}</a></li>'
                for label, href, perm in NAV if perm is None or ctx.can(perm))
            nav = f'<nav aria-label="Admin"><ul>{links}</ul></nav>'
    return respond(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="robots" content="noindex, nofollow">'
        f'<title>{e(title)} - Staff</title><style>{CSS}</style></head><body>'
        f'<header class="top"><div class="bar"><strong>Staff console</strong>{who}</div></header>{nav}'
        f'<main><h1>{e(title)}</h1>{body}</main></body></html>', status)


def banner(request: Request) -> str:
    text = MESSAGES.get(request.query_params.get("msg", ""))
    return f'<p class="ok" role="status">{e(text)}</p>' if text else ""


def back_link(href: str, label: str) -> str:
    return f'<p><a href="{href}">{e(label)}</a></p>'


def button_form(ctx: Ctx, action: str, label: str, fields: dict[str, str] | None = None) -> str:
    hidden = "".join(f'<input type="hidden" name="{e(k)}" value="{e(v)}">' for k, v in (fields or {}).items())
    return (f'<form class="inline" method="post" action="{e(action)}">{ctx.csrf()}{hidden}'
            f'<button class="act">{e(label)}</button></form>')


def to_id(raw: str) -> int | None:
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) < 12 else None


def _first(parsed: dict[str, list[str]]) -> dict[str, str]:
    return {k: v[0] for k, v in parsed.items() if v}


def same_origin(request: Request) -> bool:
    """Origin and Referer, when the browser sends them, must name this host.

    Behind a proxy that rewrites Host, list the public host names in TMAP_ALLOWED_HOSTS
    (comma separated). Forwarded-host headers are not trusted: a client can set them.
    """
    allowed = {(request.headers.get("host") or "").lower()}
    allowed |= {h.strip().lower() for h in os.environ.get("TMAP_ALLOWED_HOSTS", "").split(",") if h.strip()}
    for header in ("origin", "referer"):
        value = request.headers.get(header)
        if value is not None and urlparse(value).netloc.lower() not in allowed:
            return False
    return True


def build_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, crm = registry.get("access"), registry.get("crm")
    compliance, prospecting = registry.get("compliance"), registry.get("prospecting")
    secure_cookie = os.environ.get("TMAP_INSECURE_COOKIES") != "1"

    def finish(s) -> None:
        s.commit()
        bus.run_cycle(s, registry, in_request=True)

    def forbidden(ctx: Ctx | None, text: str = "Your role does not allow this.") -> HTMLResponse:
        return shell("Not allowed", f"<p>{e(text)}</p>" + back_link("/admin", "Back to the dashboard"),
                     ctx, status=403)

    def problem(ctx: Ctx, title: str, text: str, status: int, active: str = "") -> HTMLResponse:
        return shell(title, f'<p class="err" role="alert">{e(text)}</p>', ctx, active, status)

    def sign_in_page(error: str = "", status: int = 200) -> HTMLResponse:
        err = f'<p class="err" role="alert">{e(error)}</p>' if error else ""
        return shell("Sign in", f"""{err}
<form class="box" method="post" action="/admin/sign-in">
<label>Email<input name="email" type="email" required autocomplete="username"></label>
<label>Password<input name="password" type="password" required autocomplete="current-password"></label>
<label>Code from your authenticator app
<span class="hint">Leave blank if you have not set up a second factor yet.</span>
<input name="code" inputmode="numeric" autocomplete="one-time-code" maxlength="12"></label>
<button>Sign in</button></form>""", status=status)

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

    def authenticate(request: Request, s, allow_enrol: bool) -> Ctx | Response:
        found = access.authenticate(s, request.cookies.get(COOKIE))
        if found is None:
            return redirect("/admin/sign-in")
        ctx = Ctx(s, *found)
        if ctx.staff.must_enrol and not allow_enrol:
            return redirect("/admin/second-factor")
        return ctx

    def get_route(path: str, permission: str | None, fn: Callable, allow_enrol: bool = False) -> None:
        def endpoint(request: Request):
            with session_factory() as s:
                ctx = authenticate(request, s, allow_enrol)
                if isinstance(ctx, Response):
                    return ctx
                if permission and not ctx.can(permission):
                    return forbidden(ctx)
                return fn(ctx, request)
        router.add_api_route(path, endpoint, methods=["GET"], response_class=HTMLResponse,
                             include_in_schema=False)

    def post_route(path: str, permission: str | None, fn: Callable, allow_enrol: bool = False,
                   limit: int = MAX_BODY) -> None:
        def run(request: Request, form: dict[str, str]):
            with session_factory() as s:
                ctx = authenticate(request, s, allow_enrol)
                if isinstance(ctx, Response):
                    return ctx
                if not hmac.compare_digest(form.get("csrf_token", "").encode(), ctx.staff.csrf_token.encode()):
                    return forbidden(ctx, "The form has expired or was not sent from this site. Reload and try again.")
                if permission and not ctx.can(permission):
                    return forbidden(ctx)
                return fn(ctx, request, form)

        async def endpoint(request: Request):
            form = await read_form(request, limit)
            return await run_in_threadpool(run, request, form)
        router.add_api_route(path, endpoint, methods=["POST"], response_class=HTMLResponse,
                             include_in_schema=False)

    # -- sign-in, sign-out, second factor ------------------------------------
    @router.get("/sign-in", response_class=HTMLResponse, include_in_schema=False)
    def sign_in_form(request: Request):
        with session_factory() as s:
            if access.authenticate(s, request.cookies.get(COOKIE)) is not None:
                return redirect("/admin")
        return sign_in_page()

    @router.post("/sign-in", response_class=HTMLResponse, include_in_schema=False)
    async def sign_in_submit(request: Request):
        form = await read_form(request, MAX_BODY)

        def work():
            if not same_origin(request):
                return shell("Not allowed", "<p>This request did not come from this site.</p>", status=403)
            ip = client_ip(request)
            with session_factory() as s:
                try:
                    raw, staff = access.sign_in(s, company_id, form.get("email", ""), form.get("password", ""),
                                                form.get("code") or None, ip=ip)
                except SignInError:
                    s.commit()  # keeps the failed-attempt record and any lockout
                    return sign_in_page("Sign-in failed.", 401)
                target = "/admin/second-factor" if staff.must_enrol else "/admin"
                s.commit()
                return redirect(target, cookie=(raw, SESSION_HOURS, secure_cookie))
        return await run_in_threadpool(work)

    def do_sign_out(ctx: Ctx, request: Request, form: dict):
        access.sign_out(ctx.s, ctx.staff)
        ctx.s.commit()
        return redirect("/admin/sign-in", clear=True)
    post_route("/sign-out", None, do_sign_out, allow_enrol=True)

    def second_factor_page(ctx: Ctx, error: str = "", status: int = 200):
        s, user = ctx.s, ctx.user
        cred = s.get(Credential, user.id)
        issuer = s.get(Company, company_id).name
        if cred.totp_secret_enc:  # unconfirmed: show the same secret again, not a new one
            secret = crypto.decrypt(cred.totp_secret_enc)
            uri = (f"otpauth://totp/{quote(issuer)}:{quote(user.email)}"
                   f"?secret={secret}&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30")
        else:
            out = access.begin_totp(s, user, issuer=issuer)
            secret, uri = out["secret"], out["uri"]
            s.commit()
        err = f'<p class="err" role="alert">{e(error)}</p>' if error else ""
        return shell("Set up your second factor", f"""{err}
<p>Add this account to an authenticator app by typing the key in. It is shown only to you, never sent to another service.</p>
<dl class="facts"><dt>Key</dt><dd><code>{e(secret)}</code></dd>
<dt>Setup link</dt><dd><code>{e(uri)}</code></dd></dl>
<form class="box" method="post" action="/admin/second-factor">{ctx.csrf()}
<label>Six-digit code from the app<input name="code" inputmode="numeric" required autocomplete="one-time-code" maxlength="12"></label>
<button>Confirm</button></form>""", ctx, status=status)

    def second_factor_get(ctx: Ctx, request: Request):
        if not ctx.staff.must_enrol:
            return redirect("/admin")
        return second_factor_page(ctx)

    def second_factor_post(ctx: Ctx, request: Request, form: dict):
        if not ctx.staff.must_enrol:
            return redirect("/admin")
        if not access.confirm_totp(ctx.s, ctx.user, form.get("code", "")):
            ctx.s.commit()  # keep the failed-attempt count and any lockout
            if ctx.staff.revoked_at is not None:
                return redirect("/admin/sign-in")
            return second_factor_page(ctx, "That code is not right.", 400)
        ctx.s.commit()
        return redirect("/admin")
    get_route("/second-factor", None, second_factor_get, allow_enrol=True)
    post_route("/second-factor", None, second_factor_post, allow_enrol=True)

    # -- dashboard -----------------------------------------------------------
    def dashboard(ctx: Ctx, request: Request):
        s, cid, now = ctx.s, ctx.user.company_id, utcnow()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        mine = (Task.company_id == cid) | Task.company_id.is_(None)
        count = lambda q: s.scalar(q) or 0  # noqa: E731
        new_leads = count(select(func.count()).select_from(Lead).where(Lead.company_id == cid,
                                                                       Lead.created_at >= today))
        open_tasks = count(select(func.count()).select_from(Task).where(mine, Task.done_at.is_(None)))
        overdue = count(select(func.count()).select_from(Task).where(
            mine, Task.done_at.is_(None), Task.due_at.is_not(None), Task.due_at < now))
        sent = count(select(func.count()).select_from(Message).where(
            Message.company_id == cid, Message.status == "sent", Message.sent_at >= now - timedelta(days=7)))
        new_prospects = count(select(func.count()).select_from(Prospect).where(
            Prospect.company_id == cid, Prospect.status == "new"))
        tiles = [
            ("New leads today (UTC)", new_leads, "/admin/leads", False),
            ("Open tasks", f"{open_tasks}", "/admin/tasks", False),
            ("Overdue tasks", overdue, "/admin/tasks", overdue > 0),
            ("Messages sent, last 7 days", sent, "/admin/outreach", False),
            ("New prospects", new_prospects, "/admin/prospects", False),
        ]
        if ctx.can("system.read"):
            faults = count(select(func.count()).select_from(Fault).where(Fault.resolved_at.is_(None)))
            tiles.append(("Open faults", faults, "/admin/system", faults > 0))
        html = "".join(f'<div class="tile{" warn" if warn else ""}"><b>{e(n)}</b>'
                       f'<a href="{href}">{e(label)}</a></div>' for label, n, href, warn in tiles)
        body = f'<div class="tiles">{html}</div>'
        if ctx.can("leads.read"):
            found = crm.outcomes_by_source(s, cid, now)
            body += ("<h2>Pipeline outcomes</h2>"
                     '<p class="hint">Leads created in the last 90 days, by where they came from.</p>'
                     + str(table(["Source", "Leads", "Applications", "Funded", "Ended without funding", "Funded %"],
                                 [[r["source"], r["leads"], r["applications"], r["funded"], r["ended_unfunded"],
                                   f'{r["funded_pct"]}%'] for r in found])))
        return shell("Dashboard", body, ctx, "Dashboard")
    get_route("", None, dashboard)

    # -- leads ---------------------------------------------------------------
    def leads_list(ctx: Ctx, request: Request):
        route, stage = request.query_params.get("route", ""), request.query_params.get("stage", "")
        q = (select(Lead, Contact).join(Contact, Contact.id == Lead.contact_id)
             .where(Lead.company_id == ctx.user.company_id).order_by(Lead.created_at.desc(), Lead.id.desc())
             .limit(200))
        if route in ROUTES:
            q = q.where(Lead.route == route)
        if stage in STAGES:
            q = q.where(Lead.stage == stage)
        rows = [[Raw(f'<a href="/admin/leads/{l.id}">{e(c.full_name)}</a>'), l.segment, l.state, l.score, l.route,
                 l.stage, stamp(l.created_at)] for l, c in ctx.s.execute(q)]
        opts = lambda values, chosen: "".join(  # noqa: E731
            f'<option value="{e(v)}"{" selected" if v == chosen else ""}>{e(v)}</option>' for v in values)
        filt = f"""<form method="get" action="/admin/leads" class="box">
<label>Route<select name="route"><option value="">Any</option>{opts(ROUTES, route)}</select></label>
<label>Stage<select name="stage"><option value="">Any</option>{opts(STAGES, stage)}</select></label>
<button>Filter</button></form>"""
        return shell("Leads", filt + table(["Name", "Segment", "State", "Score", "Route", "Stage", "Created"], rows),
                     ctx, "Leads")
    get_route("/leads", "leads.read", leads_list)

    def find_lead(ctx: Ctx, raw_id: str) -> Lead | None:
        lead_id = to_id(raw_id)
        lead = ctx.s.get(Lead, lead_id) if lead_id is not None else None
        return lead if lead is not None and lead.company_id == ctx.user.company_id else None

    def lead_detail(ctx: Ctx, request: Request):
        lead = find_lead(ctx, request.path_params["lead_id"])
        if lead is None:
            return problem(ctx, "Not found", "No such lead.", 404, "Leads")
        s = ctx.s
        c = s.get(Contact, lead.contact_id)
        detail = ", ".join(f"{k}: {v}" for k, v in (lead.score_detail or {}).items()) or "none"
        facts = [("Name", c.full_name), ("Email", c.email), ("Phone", c.phone), ("Contact state", c.state),
                 ("Email consent", "yes" if c.consent_email else "no"), ("Text consent", "yes" if c.consent_sms else "no"),
                 ("Segment", lead.segment), ("Purpose", lead.purpose), ("Property state", lead.state),
                 ("Source", lead.source), ("Score", f"{lead.score} ({detail})"),
                 ("Route", f"{lead.route}: {lead.route_reason}"),
                 ("Stage", "Funded" if lead.stage == "funded" else lead.stage),
                 ("Created", stamp(lead.created_at))]
        if lead.outcome:
            facts.append(("Outcome", OUTCOME_LABELS.get(lead.outcome, lead.outcome)))
            if lead.outcome_reason:
                facts.append(("Outcome reason", lead.outcome_reason))
        body = banner(request) + back_link("/admin/leads", "All leads")
        body += "<dl class=\"facts\">" + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in facts) + "</dl>"
        if ctx.can("leads.write"):
            moves = sorted(STAGES.get(lead.stage, ()))
            body += "<h2>Move to</h2>" + ("".join(
                button_form(ctx, f"/admin/leads/{lead.id}/stage", m, {"stage": m}) for m in moves)
                or '<p class="hint">No further stages from here.</p>')
        tasks = s.scalars(select(Task).where(Task.entity == "lead", Task.entity_id == str(lead.id))
                          .order_by(Task.id)).all()
        body += "<h2>Tasks</h2>" + table(["Task", "Due", "Done"], [[t.title, stamp(t.due_at), stamp(t.done_at)]
                                                                   for t in tasks])
        msgs = s.scalars(select(Message).where(Message.company_id == lead.company_id,
                                               Message.contact_id == lead.contact_id).order_by(Message.id)).all()
        body += "<h2>Outreach messages</h2>" + table(
            ["Channel", "Template", "To", "Status", "Reason", "Queued", "Sent"],
            [[m.channel, f"{m.template_key} v{m.template_version}", m.to_address, m.status, m.status_reason,
              stamp(m.queued_at), stamp(m.sent_at)] for m in msgs])
        history = s.scalars(select(AuditLog).where(AuditLog.entity == "lead", AuditLog.entity_id == str(lead.id))
                            .order_by(AuditLog.id.desc()).limit(100)).all()
        body += "<h2>History</h2>" + table(
            ["When", "Who", "Action", "Before", "After"],
            [[stamp(a.at), a.actor, a.action, a.before, a.after] for a in history])
        return shell(f"Lead: {c.full_name}", body, ctx, "Leads")
    get_route("/leads/{lead_id}", "leads.read", lead_detail)

    def lead_stage(ctx: Ctx, request: Request, form: dict):
        lead = find_lead(ctx, request.path_params["lead_id"])
        if lead is None:
            return problem(ctx, "Not found", "No such lead.", 404, "Leads")
        try:
            crm.set_stage(ctx.s, lead, form.get("stage", ""), actor=ctx.user.email)
        except ValueError as exc:
            return problem(ctx, "Cannot change stage", str(exc), 409, "Leads")
        finish(ctx.s)
        return redirect(f"/admin/leads/{lead.id}?msg=stage")
    post_route("/leads/{lead_id}/stage", "leads.write", lead_stage)

    # -- tasks ---------------------------------------------------------------
    def tasks_list(ctx: Ctx, request: Request):
        now = utcnow()
        tasks = ctx.s.scalars(select(Task).where(
            (Task.company_id == ctx.user.company_id) | Task.company_id.is_(None), Task.done_at.is_(None))
            .order_by(Task.due_at.is_(None), Task.due_at, Task.id).limit(500)).all()
        write = ctx.can("tasks.write")
        rows = []
        for t in tasks:
            what = (Raw(f'<a href="/admin/leads/{e(t.entity_id)}">{e(t.entity)} {e(t.entity_id)}</a>')
                    if t.entity == "lead" and (t.entity_id or "").isdigit() else f"{t.entity or ''} {t.entity_id or ''}".strip())
            late = t.due_at is not None and t.due_at < now
            rows.append([t.title, t.kind, what, Raw(f'{e(stamp(t.due_at))}{" (overdue)" if late else ""}'),
                         Raw(button_form(ctx, f"/admin/tasks/{t.id}/done", "Done")) if write else ""])
        overdue = {i for i, t in enumerate(tasks) if t.due_at is not None and t.due_at < now}
        headers = ["Task", "Kind", "About", "Due"] + (["Action"] if write else [])
        if not write:
            rows = [r[:-1] for r in rows]
        return shell("Tasks", banner(request) + table(headers, rows, lambda i: '"overdue"' if i in overdue else ""),
                     ctx, "Tasks")
    get_route("/tasks", "tasks.read", tasks_list)

    def task_done(ctx: Ctx, request: Request, form: dict):
        task_id = to_id(request.path_params["task_id"])
        task = ctx.s.get(Task, task_id) if task_id is not None else None
        if task is None or task.company_id not in (None, ctx.user.company_id):
            return problem(ctx, "Not found", "No such task.", 404, "Tasks")
        if task.done_at is None:
            task.done_at = utcnow()
            audit(ctx.s, company_id=ctx.user.company_id, actor=ctx.user.email, entity="task",
                  entity_id=task.id, action="done")
        finish(ctx.s)
        return redirect("/admin/tasks?msg=task")
    post_route("/tasks/{task_id}/done", "tasks.write", task_done)

    # -- prospects -----------------------------------------------------------
    def prospects_list(ctx: Ctx, request: Request):
        lists = ctx.s.scalars(select(ProspectList).where(ProspectList.company_id == ctx.user.company_id)
                              .order_by(ProspectList.id.desc()).limit(200)).all()
        rows = [[Raw(f'<a href="/admin/prospects/{l.id}">{e(l.name)}</a>'), l.segment, l.source, l.status,
                 f"{l.rows_done} of {l.rows_total}", l.rows_skipped, l.rows_invalid, stamp(l.created_at)]
                for l in lists]
        body = banner(request) + table(["List", "Segment", "Source", "Status", "Rows done", "Repeats skipped",
                                        "Unusable rows", "Created"], rows)
        if ctx.can("leads.write"):
            seg = "".join(f'<option value="{s}">{s}</option>' for s in SEGMENTS)
            body += f"""<h2>Import a list</h2>
<form class="box" method="post" action="/admin/prospects/import">{ctx.csrf()}
<label>List name<input name="name" required maxlength="200"></label>
<label>Segment<select name="segment">{seg}</select></label>
<label>Pasted CSV <span class="hint">First line is the column headings (name, email, phone, property address, ...).</span>
<textarea name="csv" rows="10" required></textarea></label>
<button>Import</button></form>"""
        return shell("Prospects", body, ctx, "Prospects")
    get_route("/prospects", "leads.read", prospects_list)

    def prospects_import(ctx: Ctx, request: Request, form: dict):
        name, segment, text = form.get("name", "").strip(), form.get("segment", ""), form.get("csv", "")
        if not name or len(name) > 200 or segment not in SEGMENTS or not text.strip():
            return problem(ctx, "Cannot import", "Give the list a name, a segment and some CSV.", 422, "Prospects")
        try:
            lst = prospecting.import_csv(ctx.s, ctx.user.company_id, name, segment, text,
                                         source="paste")
        except (ValueError, csv.Error) as exc:
            ctx.s.rollback()
            return problem(ctx, "Cannot import", f"That CSV could not be read: {exc}", 422, "Prospects")
        audit(ctx.s, company_id=ctx.user.company_id, actor=ctx.user.email, entity="prospect_list",
              entity_id=lst.id, action="staff_import")
        finish(ctx.s)
        return redirect(f"/admin/prospects/{lst.id}?msg=import")
    post_route("/prospects/import", "leads.write", prospects_import, limit=MAX_IMPORT_BODY)

    def prospect_list_detail(ctx: Ctx, request: Request):
        list_id = to_id(request.path_params["list_id"])
        lst = ctx.s.get(ProspectList, list_id) if list_id is not None else None
        if lst is None or lst.company_id != ctx.user.company_id:
            return problem(ctx, "Not found", "No such list.", 404, "Prospects")
        people = ctx.s.scalars(select(Prospect).where(Prospect.list_id == lst.id)
                               .order_by(Prospect.score.desc(), Prospect.id).limit(500)).all()
        info = (f"<p>{e(lst.segment)} list, {e(lst.status)}: {lst.rows_done} of {lst.rows_total} rows, "
                f"{lst.rows_skipped} repeats skipped, {lst.rows_invalid} unusable.</p>")
        if lst.last_error:
            info += f'<p class="err">Last error: {e(lst.last_error)}</p>'
        rows = [[p.full_name, p.email, p.phone, ", ".join(x for x in (p.property_address, p.property_city,
                                                                       p.property_state) if x), p.score, p.status]
                for p in people]
        return shell(f"List: {lst.name}", banner(request) + back_link("/admin/prospects", "All lists") + info +
                     table(["Name", "Email", "Phone", "Property", "Score", "Status"], rows), ctx, "Prospects")
    get_route("/prospects/{list_id}", "leads.read", prospect_list_detail)

    # -- outreach ------------------------------------------------------------
    def outreach(ctx: Ctx, request: Request):
        cid = ctx.user.company_id
        msgs = ctx.s.scalars(select(Message).where(Message.company_id == cid)
                             .order_by(Message.id.desc()).limit(100)).all()
        latest = select(func.max(Template.id)).where(Template.company_id == cid).group_by(Template.key)
        templates = ctx.s.scalars(select(Template).where(Template.id.in_(latest)).order_by(Template.key)).all()
        body = "<h2>Recent messages</h2>" + table(
            ["Queued", "Channel", "To", "Template", "Status", "Reason", "Sent"],
            [[stamp(m.queued_at), m.channel, m.to_address, f"{m.template_key} v{m.template_version}", m.status,
              m.status_reason, stamp(m.sent_at)] for m in msgs])
        body += "<h2>Templates</h2>" + table(
            ["Key", "Version", "Channel", "Subject", "Approved by"],
            [[t.key, t.version, t.channel, t.subject, t.approved_by or "not approved"] for t in templates])
        return shell("Outreach", body, ctx, "Outreach")
    get_route("/outreach", "leads.read", outreach)

    # -- compliance ----------------------------------------------------------
    def parse_address(raw: str) -> str | None:
        raw = raw.strip()
        if "@" in raw:
            local, _, domain = raw.lower().partition("@")
            ok = local and "." in domain and "@" not in domain and " " not in raw and len(raw) <= 320
            return raw.lower() if ok else None
        return normalize_phone(raw)

    def compliance_page(ctx: Ctx, request: Request):
        s, cid, owner = ctx.s, ctx.user.company_id, ctx.can("settings.write")
        sup = s.scalars(select(Suppression).where(Suppression.company_id == cid)
                        .order_by(Suppression.id.desc()).limit(200)).all()
        body = banner(request) + ('<p><a href="/admin/compliance/thresholds">Yearly QM and high-cost thresholds</a> | '
                                  '<a href="/admin/compliance/apor">Average prime offer rates</a> | '
                                  '<a href="/admin/compliance/licences">Licences</a> | '
                                  '<a href="/admin/hmda">HMDA records</a></p>')
        body += "<h2>Do-not-contact list</h2>" + table(
            ["Address", "Reason", "Added by", "When"], [[x.address, x.reason, x.source, stamp(x.created_at)] for x in sup])
        if ctx.can("leads.write"):
            body += f"""<form class="box" method="post" action="/admin/compliance/suppress">{ctx.csrf()}
<label>Email address or US phone number<input name="address" required maxlength="320"></label>
<button>Add to the list</button></form>"""
        markets = access.markets(s, cid)
        today = utcnow().date()
        body += ("<h2>Markets switched on</h2>"
                 '<p class="hint">Consumer markets only open while both the company and the loan originator licence '
                 'are active for the state. <a href="/admin/compliance/licences">Record licences</a>.</p>')
        body += table(["State", "Section", "Licences"], [
            [m["state"], m["segment"],
             ("" if m["segment"] != "consumer" else
              (f"closed: {compliance.consumer_licence_gap(s, cid, m['state'], today)}"
               if compliance.consumer_licence_gap(s, cid, m["state"], today) else "licensed, open"))]
            for m in markets])
        if owner:
            current = "\n".join(f"{m['state']} {m['segment']}" for m in markets)
            body += f"""<form class="box" method="post" action="/admin/compliance/markets">{ctx.csrf()}
<label>Markets, one per line: state then section <span class="hint">(sections: investor, commercial, consumer)</span>
<textarea name="markets" rows="6">{e(current)}</textarea></label>
<button>Save markets</button></form>"""
        words = s.scalars(select(Wording).where(Wording.company_id == cid).order_by(Wording.id.desc()).limit(100)).all()
        body += "<h2>Consent and disclosure wording</h2>" + table(
            ["Key", "Version", "Text", "Approved by", "Published"],
            [[w.key, w.version, w.text, w.approved_by, stamp(w.created_at)] for w in words])
        reviewed = get_setting(s, cid, "compliance_rules_reviewed", None)
        body += "<h2>Counsel rules review</h2><p>" + (
            f"Last recorded by {e(reviewed.get('by'))} at {e(reviewed.get('at'))}." if reviewed
            else "No review recorded yet.") + "</p>"
        if owner:
            body += f"""<form class="box" method="post" action="/admin/compliance/wording">{ctx.csrf()}
<label>Wording key<input name="key" required maxlength="60"></label>
<label>New text<textarea name="text" rows="5" required maxlength="4000"></textarea></label>
<label>Approved by (name of the person who signed it off)<input name="approved_by" required maxlength="200"></label>
<button>Publish new version</button></form>"""
            body += button_form(ctx, "/admin/compliance/review", "Record that counsel reviewed the rules")
        return shell("Compliance", body, ctx, "Compliance")
    get_route("/compliance", "leads.read", compliance_page)

    def suppress(ctx: Ctx, request: Request, form: dict):
        address = parse_address(form.get("address", ""))
        if address is None:
            return problem(ctx, "Cannot add", "Enter a valid email address or a ten-digit US phone number.", 422,
                           "Compliance")
        cid = ctx.user.company_id
        contact = crm.find_contact(ctx.s, cid, address)
        compliance.suppress(ctx.s, cid, [address], reason="manual", source=ctx.user.email,
                            contact_id=contact["id"] if contact else None)
        finish(ctx.s)
        return redirect("/admin/compliance?msg=suppress")
    post_route("/compliance/suppress", "leads.write", suppress)

    def set_markets(ctx: Ctx, request: Request, form: dict):
        markets = []
        for line in form.get("markets", "").replace(",", " ").splitlines():
            parts = line.split()
            if parts:
                markets.append({"state": parts[0], "segment": parts[1] if len(parts) == 2 else None})
        try:
            access.set_markets(ctx.s, ctx.user, markets)
        except ValueError as exc:
            ctx.s.rollback()
            return problem(ctx, "Cannot save markets", str(exc), 422, "Compliance")
        finish(ctx.s)
        return redirect("/admin/compliance?msg=markets")
    post_route("/compliance/markets", "settings.write", set_markets)

    def publish_wording(ctx: Ctx, request: Request, form: dict):
        key, text = form.get("key", "").strip(), form.get("text", "").strip()
        approver = form.get("approved_by", "").strip()
        if not key or len(key) > 60 or not text or len(text) > 4000 or not approver or len(approver) > 200:
            return problem(ctx, "Cannot publish", "A key, the text and the name of the approver are all required.",
                           422, "Compliance")
        compliance.publish_wording(ctx.s, ctx.user.company_id, key, text, approver)
        audit(ctx.s, company_id=ctx.user.company_id, actor=ctx.user.email, entity="wording", entity_id=key,
              action="published_by", after={"approved_by": approver})
        finish(ctx.s)
        return redirect("/admin/compliance?msg=wording")
    post_route("/compliance/wording", "settings.write", publish_wording)

    def rules_review(ctx: Ctx, request: Request, form: dict):
        compliance.record_rules_review(ctx.s, ctx.user.company_id, ctx.user.email)
        finish(ctx.s)
        return redirect("/admin/compliance?msg=review")
    post_route("/compliance/review", "settings.write", rules_review)

    # -- system --------------------------------------------------------------
    def system(ctx: Ctx, request: Request):
        s = ctx.s
        fault_row = lambda f: [f.pod, f.check_name, f.detail, f.occurrences, "yes" if f.escalated else "no",  # noqa: E731
                               f.resolution or "", stamp(f.detected_at)]
        heads = ["Pod", "Check", "Detail", "Seen", "Escalated", "Resolution", "First seen"]
        open_f = s.scalars(select(Fault).where(Fault.resolved_at.is_(None)).order_by(Fault.id.desc())).all()
        recent = s.scalars(select(Fault).order_by(Fault.id.desc()).limit(50)).all()
        latest = select(func.max(OptimizationRun.id)).group_by(OptimizationRun.pod)
        runs = s.scalars(select(OptimizationRun).where(OptimizationRun.id.in_(latest))
                         .order_by(OptimizationRun.pod)).all()
        by_status = dict(s.execute(select(Delivery.status, func.count()).group_by(Delivery.status)).all())
        body = "<h2>Open faults</h2>" + table(heads, [fault_row(f) for f in open_f])
        body += "<h2>Recent faults</h2>" + table(heads, [fault_row(f) for f in recent])
        body += ("<h2>Deliveries</h2>"
                 f"<p>Pending: {by_status.get('pending', 0)}. Dead (failed every retry): {by_status.get('dead', 0)}.</p>")
        body += "<h2>Latest weekly review, by pod</h2>" + table(
            ["Pod", "Ran", "Findings"],
            [[r.pod, stamp(r.ran_at), Raw(f"<pre>{e(json.dumps(r.findings, indent=1, default=str))}</pre>")]
             for r in runs])
        return shell("System", body, ctx, "System")
    get_route("/system", "system.read", system)

    return router
