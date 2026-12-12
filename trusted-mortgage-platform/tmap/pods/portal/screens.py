"""Borrower-facing screens under /portal (public site; staff screens are under /admin).

Everything a borrower can reach goes through the portal pod's API (`loan_ids_for`, `loan_for`, `status`,
`upload`, `send_message`); no route here reads another pod's tables or takes a loan or item id on trust.
Rules every screen follows:
- the session cookie `tmap_portal` is HttpOnly, SameSite=Lax, limited to /portal, Secure on https and
  lives at most eight hours; every POST except the sign-in-link request and the link confirmation carries
  the portal session's CSRF token;
- a sign-in link in the address bar only opens a page with a button; only the button (a POST) signs in;
- asking for a link always gives the same page, whether or not the address has a loan;
- a loan or checklist item that is not the borrower's is answered exactly as one that does not exist;
- uploads are read in memory with the same size cap as the staff screens (`read_upload`);
- every response is `no-store` and carries the staff screens' security headers; no scripts, no external
  requests, no staff navigation, no internal notes, findings, pricing or staff addresses.
"""
from __future__ import annotations

from datetime import datetime
from typing import Callable
from urllib.parse import parse_qs, quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from tmap.kernel.web import client_ip, is_https
from tmap.kernel import bus, storage
from tmap.kernel.models import get_setting
from tmap.pods.access.screens import HEADERS, MAX_BODY, _first, e
from tmap.pods.documents.screens import _TooLarge, read_upload
from tmap.pods.intake.screens import scrub
from tmap.pods.portal.pod import ABSOLUTE, MAX_MESSAGE

COOKIE = "tmap_portal"
MAX_TOKEN = 200
SENT = "If that address has a loan with us, we have emailed a sign-in link."
EXPIRED = "This link has expired or was already used."
MESSAGES = {"certified": "Thank you. Your certification was recorded.",
            "uploaded": "Thank you. We received your file and will look at it soon.",
            "sent": "Your message was sent. We will reply here."}

CSS = """
*{box-sizing:border-box}
body{margin:0;font:1.125rem/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:#1d2733;background:#f4f6f8}
a{color:#0b4f8a}
header{background:#12304d;color:#fff;padding:.8rem 1rem}
header .bar{max-width:44rem;margin:0 auto;display:flex;flex-wrap:wrap;gap:.5rem 1rem;align-items:center;justify-content:space-between}
header form{margin:0}
header button{font:inherit;font-size:1rem;min-height:2.75rem;padding:.4rem 1rem;border:1px solid #fff;background:transparent;color:#fff;border-radius:.4rem;cursor:pointer}
main{max-width:44rem;margin:0 auto;padding:1rem 1rem 3rem}
h1{font-size:1.7rem;margin:.6rem 0 .8rem}
h2{font-size:1.3rem;margin:2rem 0 .5rem}
h3{font-size:1.1rem;margin:0 0 .3rem}
.card{background:#fff;border:1px solid #d9e0e7;border-radius:.6rem;padding:.9rem 1rem;margin:.8rem 0}
form.box{display:grid;gap:.8rem;margin:.6rem 0}
form label{display:grid;gap:.3rem;font-weight:600}
input,textarea{font:inherit;padding:.7rem;border:1px solid #6b7886;border-radius:.4rem;min-height:3rem;width:100%}
button.big,form.box button{font:inherit;font-weight:700;min-height:3.25rem;padding:.7rem 1.2rem;border:0;border-radius:.5rem;background:#0b4f8a;color:#fff;cursor:pointer;width:100%}
a.big{display:block;text-align:center;font-weight:700;min-height:3.25rem;padding:.75rem 1.2rem;border-radius:.5rem;background:#0b4f8a;color:#fff;text-decoration:none}
.hint{font-weight:400;color:#53616f;font-size:.95rem}
.err{color:#9b1c1c;font-weight:700}
.ok{background:#e7f6ec;border:1px solid #9bd3ae;padding:.7rem .9rem;border-radius:.4rem}
.tag{display:inline-block;font-size:.9rem;font-weight:700;padding:.1rem .6rem;border-radius:1rem;background:#eef2f6}
.tag.need{background:#fff4d6}
.msg{white-space:pre-wrap;overflow-wrap:anywhere}
ul.plain{list-style:none;margin:.4rem 0;padding:0}
"""


def when(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return ""


def build_portal_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/portal")
    portal = registry.get("portal")

    # -- layout --------------------------------------------------------------
    def company_name() -> str:
        with session_factory() as s:
            return str(get_setting(s, company_id, "company_name", None) or "Your loan team")

    def page(title: str, body: str, ps=None, status: int = 200) -> HTMLResponse:
        out = ""
        if ps is not None:
            out = (f'<form method="post" action="/portal/sign-out">'
                   f'<input type="hidden" name="csrf_token" value="{e(ps.csrf_token)}">'
                   f'<button>Sign out</button></form>')
        return HTMLResponse(
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="robots" content="noindex, nofollow">'
            f'<title>{e(title)}</title><style>{CSS}</style></head><body>'
            f'<header><div class="bar"><strong>{e(company_name())}</strong>{out}</div></header>'
            f'<main><h1>{e(title)}</h1>{body}</main></body></html>', status_code=status, headers=HEADERS)

    def go(url: str, cookie: str | None = None, request: Request | None = None, clear: bool = False):
        r = RedirectResponse(url, status_code=303, headers=HEADERS)
        if cookie is not None and request is not None:
            r.set_cookie(COOKIE, cookie, max_age=int(ABSOLUTE.total_seconds()), httponly=True,
                         secure=is_https(request), samesite="lax", path="/portal")
        if clear:
            r.delete_cookie(COOKIE, path="/portal", httponly=True, samesite="lax")
        return r

    def sign_in_form() -> str:
        return ('<form class="box card" method="post" action="/portal/sign-in">'
                '<label>Your email address<input name="email" type="email" required maxlength="320" '
                'autocomplete="email" inputmode="email"></label>'
                '<button>Email me a sign-in link</button></form>')

    def not_found(ps) -> HTMLResponse:
        return page("Not found", '<p class="err" role="alert">We could not find that page.</p>'
                    '<p><a href="/portal">Back to your loans</a></p>', ps, 404)

    def expired_page() -> HTMLResponse:
        return page("Link not valid", f'<p class="err" role="alert">{e(EXPIRED)}</p>'
                    '<p>Enter your email address and we will send you a new one.</p>' + sign_in_form())

    def csrf_failed(ps) -> HTMLResponse:
        return page("Not allowed", '<p>That form has expired or was not sent from this site. '
                    'Go back, reload the page and try again.</p><p><a href="/portal">Back to your loans</a></p>',
                    ps, 403)

    # -- request plumbing ------------------------------------------------------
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

    def signed_in(request: Request, s):
        return portal.authenticate(s, company_id, request.cookies.get(COOKIE))

    def get_route(path: str, fn: Callable, need_session: bool = True) -> None:
        def endpoint(request: Request):
            with session_factory() as s:
                ps = signed_in(request, s)
                if ps is None and need_session:
                    return go("/portal")
                response = fn(s, ps, request)
                s.commit()  # keeps the session's last-seen time
                return response
        router.add_api_route(path, endpoint, methods=["GET"], response_class=HTMLResponse,
                             include_in_schema=False)

    def post_route(path: str, fn: Callable, need_csrf: bool = True) -> None:
        def run(request: Request, form: dict[str, str]):
            with session_factory() as s:
                ps = signed_in(request, s)
                if need_csrf:
                    if ps is None:
                        return go("/portal")
                    if not portal.csrf_ok(ps, form.get("csrf_token")):
                        return csrf_failed(ps)
                return fn(s, ps, request, form)

        async def endpoint(request: Request):
            form = await read_form(request)
            return await run_in_threadpool(run, request, form)
        router.add_api_route(path, endpoint, methods=["POST"], response_class=HTMLResponse,
                             include_in_schema=False)

    def settle(s) -> None:
        s.commit()
        bus.run_cycle(s, registry, in_request=True)

    # -- sign-in -------------------------------------------------------------
    def home(s, ps, request: Request):
        if ps is None:
            return page("Your loan portal", "<p>Enter the email address we have on file for you and we will "
                        "email you a link to sign in. There is no password.</p>" + sign_in_form())
        cards = ""
        for loan_id in portal.loan_ids_for(s, ps):
            loan = portal.loan_for(s, ps, loan_id)
            if loan is None:
                continue
            st = portal.status(s, ps, loan)
            n = st["outstanding"]
            todo = (f'<span class="tag need">{n} item{"s" if n != 1 else ""} to send</span>' if n
                    else '<span class="tag">Nothing needed right now</span>')
            cards += (f'<div class="card"><h3>Loan file {loan.id}</h3><p>{e(st["stage"])}<br>{todo}</p>'
                      f'<a class="big" href="/portal/loans/{loan.id}">Open</a></div>')
        return page("Your loans", cards or "<p>There is nothing to show yet.</p>", ps)
    get_route("", home, need_session=False)

    def ask_for_link(s, ps, request: Request, form: dict):
        ip = client_ip(request)
        portal.request_link(s, company_id, form.get("email", ""), ip=ip)
        settle(s)
        return page("Check your email", f"<p>{e(SENT)}</p><p class=\"hint\">The link works once and expires "
                    "in 15 minutes. It may take a minute to arrive; check your spam folder.</p>")
    post_route("/sign-in", ask_for_link, need_csrf=False)

    def link_ok(token: str) -> bool:
        return 0 < len(token) <= MAX_TOKEN

    def link_page(s, ps, request: Request):
        token = request.path_params["token"]
        if not link_ok(token) or not portal.link_is_open(s, company_id, token):
            return expired_page()
        return page("Sign in", '<p>Press the button to open your loan portal.</p>'
                    f'<form class="box" method="post" action="/portal/link/{quote(token, safe="")}">'
                    '<button>Continue to your portal</button></form>')
    get_route("/link/{token}", link_page, need_session=False)

    def redeem(s, ps, request: Request, form: dict):
        token = request.path_params["token"]
        found = portal.redeem(s, company_id, token) if link_ok(token) else None
        s.commit()  # a link that was tried is used up, whatever came of it
        if found is None:
            return expired_page()
        _, raw = found
        return go("/portal", cookie=raw, request=request)
    post_route("/link/{token}", redeem, need_csrf=False)  # the unguessable link is the secret

    def sign_out(s, ps, request: Request, form: dict):
        portal.sign_out(s, ps)
        s.commit()
        return go("/portal", clear=True)
    post_route("/sign-out", sign_out)

    # -- one loan ----------------------------------------------------------------
    def certification_card(s, ps, loan) -> str:
        cert = portal.certification(s, ps, loan)
        if cert is None:
            return ""
        if cert["done"]:
            return (f'<div class="card"><h3>Business-purpose certification</h3>'
                    f'<p>Certified on {e(cert["on"].isoformat() if cert["on"] else "an earlier date")}.</p></div>')
        return ('<h2>Business-purpose certification</h2>'
                f'<div class="card"><p class="msg">{e(cert["wording"])}</p>'
                f'<form class="box" method="post" action="/portal/loans/{loan.id}/certify">'
                f'<input type="hidden" name="csrf_token" value="{e(ps.csrf_token)}">'
                '<label><span><input type="checkbox" name="agree" value="yes" required '
                'style="width:auto;min-height:0"> I have read and agree</span></label>'
                '<label>Your full name<input name="full_name" required maxlength="200" autocomplete="name"></label>'
                '<button>Certify</button></form></div>')

    def loan_page(s, ps, loan, request: Request | None = None, error: str = "", draft: str = "",
                  status: int = 200):
        st = portal.status(s, ps, loan)
        key = request.query_params.get("msg", "") if request is not None else ""
        body = ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        elif key in MESSAGES:
            body += f'<p class="ok" role="status">{e(MESSAGES[key])}</p>'
        body += '<p><a href="/portal">Back to your loans</a></p>'
        body += f'<div class="card"><h3>Where things stand</h3><p>{e(st["stage"])}</p></div>'
        body += certification_card(s, ps, loan)
        body += "<h2>What we need from you</h2>"
        if not st["items"]:
            body += "<p>We do not need anything from you right now.</p>"
        for item in st["items"]:
            can_send = item["status"] in ("Needed", "Received, being reviewed")
            tag = "need" if item["status"] == "Needed" else ""
            body += (f'<div class="card"><h3>{e(item["label"])}</h3>'
                     f'<p><span class="tag {tag}">{e(item["status"])}</span> '
                     f'<span class="hint">{"Required" if item["required"] else "Optional"}</span></p>'
                     + (f'<p class="hint">{e(item["reason"])}</p>' if item["reason"] else ""))
            if item["uploads"]:
                body += '<ul class="plain">'
                for u in item["uploads"]:
                    body += f'<li>{e(u["filename"])} <span class="tag">{e(u["status"])}</span>'
                    if u["note"]:
                        body += f'<br><span class="hint">Note from us: {e(u["note"])}</span>'
                    body += "</li>"
                body += "</ul>"
            if can_send:
                body += (f'<form class="box" method="post" enctype="multipart/form-data" '
                         f'action="/portal/loans/{loan.id}/items/{item["id"]}/upload">'
                         f'<input type="hidden" name="csrf_token" value="{e(ps.csrf_token)}">'
                         f'<label>Choose a file<span class="hint">PDF, JPEG, PNG or Excel, up to '
                         f'{storage.MAX_BYTES // (1024 * 1024)} MB.</span>'
                         f'<input type="file" name="file" required></label><button>Send this file</button></form>')
            body += "</div>"
        body += "<h2>Messages</h2>"
        if not st["messages"]:
            body += '<p class="hint">No messages yet.</p>'
        for m in st["messages"]:
            who = {"you": "You", "your loan team": "Your loan team"}.get(m["from"], "Someone else on this loan")
            body += (f'<div class="card"><p class="hint"><strong>{e(who)}</strong> {e(when(m["at"]))}</p>'
                     f'<p class="msg">{e(m["body"])}</p></div>')
        body += (f'<form class="box card" method="post" action="/portal/loans/{loan.id}/messages">'
                 f'<input type="hidden" name="csrf_token" value="{e(ps.csrf_token)}">'
                 f'<label>Send us a message<textarea name="body" required rows="4" maxlength="{MAX_MESSAGE}">'
                 f'{e(draft)}</textarea></label><button>Send message</button></form>')
        return page(f"Loan file {loan.id}", body, ps, status)

    def loan_view(s, ps, request: Request):
        loan = portal.loan_for(s, ps, request.path_params["loan_id"])
        return not_found(ps) if loan is None else loan_page(s, ps, loan, request)
    get_route("/loans/{loan_id}", loan_view)

    def post_message(s, ps, request: Request, form: dict):
        loan = portal.loan_for(s, ps, request.path_params["loan_id"])
        if loan is None:
            return not_found(ps)
        text = form.get("body", "")
        try:
            portal.send_message(s, ps, loan, text)
        except ValueError as exc:  # the pod's text is written to be shown
            s.rollback()
            return loan_page(s, ps, loan, error=str(exc), draft=text[:MAX_MESSAGE], status=400)
        settle(s)
        return go(f"/portal/loans/{loan.id}?msg=sent")
    post_route("/loans/{loan_id}/messages", post_message)

    def certify(s, ps, request: Request, form: dict):
        loan = portal.loan_for(s, ps, request.path_params["loan_id"])
        if loan is None:
            return not_found(ps)
        try:
            portal.certify(s, ps, loan, agreed=form.get("agree") == "yes", typed_name=form.get("full_name", ""))
        except LookupError:
            s.rollback()
            return not_found(ps)
        except ValueError as exc:
            s.rollback()
            return loan_page(s, ps, loan, error=str(exc), status=400)
        settle(s)
        return go(f"/portal/loans/{loan.id}?msg=certified")
    post_route("/loans/{loan_id}/certify", certify)

    # -- upload (multipart) ----------------------------------------------------------
    def upload_done(request: Request, fields: dict, data: bytes | None, filename: str, too_large: bool):
        with session_factory() as s:
            ps = signed_in(request, s)
            if ps is None:
                return go("/portal")
            # An over-limit body is never read to its end, so its CSRF field may not have arrived; nothing
            # is changed in that case, only the refusal is shown.
            if not too_large and not portal.csrf_ok(ps, fields.get("csrf_token")):
                return csrf_failed(ps)
            loan = portal.loan_for(s, ps, request.path_params["loan_id"])
            if loan is None:
                return not_found(ps)
            too_large = too_large or (data is not None and len(data) > storage.MAX_BYTES)
            try:
                if too_large:
                    raise storage.Rejected(f"Files must be {storage.MAX_BYTES // (1024 * 1024)} MB or smaller.")
                if not data:
                    raise storage.Rejected("Choose a file to send.")
                portal.upload(s, ps, loan, request.path_params["item_id"], data, filename)
            except LookupError:
                s.rollback()
                return not_found(ps)
            except ValueError as exc:  # includes storage.Rejected
                s.rollback()
                shown = str(exc) if isinstance(exc, storage.Rejected) else scrub(str(exc), {})
                return loan_page(s, ps, loan, error=shown, status=413 if too_large else 400)
            settle(s)  # the worker reads the file on its next turn
            return go(f"/portal/loans/{loan.id}?msg=uploaded")

    async def upload(request: Request):
        # Sign-in is checked before the body is read, so an anonymous caller makes us read nothing.
        with session_factory() as s:
            gate = signed_in(request, s)
        if gate is None:
            return go("/portal")
        too_large, fields, data, filename = False, {}, None, ""
        try:
            fields, data, filename = await read_upload(request)
        except _TooLarge as big:
            too_large, fields = True, big.fields
        return await run_in_threadpool(upload_done, request, fields, data, filename, too_large)
    router.add_api_route("/loans/{loan_id}/items/{item_id}/upload", upload, methods=["POST"],
                         response_class=HTMLResponse, include_in_schema=False)

    return router
