"""Staff side of the borrower portal: one small section on a loan's documents page.

It shows the message thread with the borrower and a reply form, and who has portal access with a Revoke
button and a "Grant access" form. Reading needs `leads.read`; every change needs `leads.write`. The
routes are under /admin, use the staff session and the staff CSRF token, and always answer with a redirect
back to the documents page carrying a fixed message key (no typed text is ever put in a URL).
"""
from __future__ import annotations

import hmac
from typing import Callable
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from tmap.kernel import bus
from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import MAX_BODY, Ctx, _first, button_form, e, redirect, shell, stamp, to_id
from tmap.pods.intake.pod import LoanFile
from tmap.pods.portal.pod import MAX_MESSAGE, Grant, PortalMessage


def section(ctx: Ctx, registry, loan: LoanFile) -> str:
    """The portal block for the documents page. Empty when the portal pod is not installed."""
    try:
        registry.get("portal")
    except KeyError:
        return ""
    s, write = ctx.s, ctx.can("leads.write")
    base = f"/admin/loans/{loan.id}/portal"
    msgs = s.scalars(select(PortalMessage).where(PortalMessage.loan_file_id == loan.id,
                                                 PortalMessage.company_id == loan.company_id)
                     .order_by(PortalMessage.id)).all()
    grants = s.scalars(select(Grant).where(Grant.loan_file_id == loan.id, Grant.company_id == loan.company_id,
                                           Grant.revoked_at.is_(None)).order_by(Grant.id)).all()
    out = "<h2>Borrower portal</h2><h3>Messages</h3>"
    if not msgs:
        out += '<p class="hint">No messages yet.</p>'
    for m in msgs:
        who = "Borrower" if m.direction == "in" else "Staff"
        out += (f'<p><strong>{e(who)}</strong> <span class="hint">{e(m.author)}, {e(stamp(m.created_at))}</span><br>'
                f'<span style="white-space:pre-wrap">{e(m.body)}</span></p>')
    if write:
        out += (f'<form class="box" method="post" action="{base}/reply">{ctx.csrf()}'
                f'<label>Reply to the borrower<span class="hint">They are emailed that there is an update, '
                f'not what it says.</span><textarea name="body" required maxlength="{MAX_MESSAGE}" rows="3">'
                f'</textarea></label><button>Send reply</button></form>')
    out += "<h3>Who can sign in</h3>"
    if not grants:
        out += '<p class="hint">Nobody has portal access to this file.</p>'
    for g in grants:
        out += f"<p>{e(g.email)} <span class=\"hint\">since {e(stamp(g.granted_at))}</span> "
        if write:
            out += button_form(ctx, f"{base}/grants/{g.id}/revoke", "Revoke")
        out += "</p>"
    if write:
        out += (f'<form class="box" method="post" action="{base}/grant">{ctx.csrf()}'
                f'<label>Grant access to this email address<input name="email" type="email" required '
                f'maxlength="320" autocomplete="off"></label><button>Grant access</button></form>')
    return out


def build_portal_staff_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, portal = registry.get("access"), registry.get("portal")

    def forbidden(ctx: Ctx, text: str = "Your role does not allow this.") -> HTMLResponse:
        return shell("Not allowed", f"<p>{e(text)}</p>", ctx, status=403)

    def go(loan_id: int, key: str) -> Response:
        return redirect(f"/admin/loans/{loan_id}/documents?msg={key}")

    def run(request: Request, form: dict[str, str], fn: Callable):
        with session_factory() as s:
            found = access.authenticate(s, request.cookies.get(COOKIE))
            if found is None:
                return redirect("/admin/sign-in")
            ctx = Ctx(s, *found)
            if ctx.staff.must_enrol:
                return redirect("/admin/second-factor")
            if not hmac.compare_digest(form.get("csrf_token", "").encode(), ctx.staff.csrf_token.encode()):
                return forbidden(ctx, "The form has expired or was not sent from this site. Reload and try again.")
            if not ctx.can("leads.write"):
                return forbidden(ctx)
            loan_id = to_id(request.path_params["loan_id"])
            loan = s.get(LoanFile, loan_id) if loan_id is not None else None
            if loan is None or loan.company_id != ctx.user.company_id:
                return shell("Not found", '<p class="err" role="alert">No such loan file.</p>', ctx, "Loans", 404)
            return fn(ctx, request, form, loan)

    def post(path: str, fn: Callable) -> None:
        async def endpoint(request: Request):
            declared = request.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > MAX_BODY:
                raise HTTPException(413, "request too large")
            body = b""
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_BODY:
                    raise HTTPException(413, "request too large")
            form = _first(parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True))
            return await run_in_threadpool(run, request, form, fn)
        router.add_api_route(path, endpoint, methods=["POST"], response_class=HTMLResponse,
                             include_in_schema=False)

    def settle(ctx: Ctx) -> None:
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)

    def reply(ctx: Ctx, request: Request, form: dict, loan: LoanFile):
        try:
            portal.staff_reply(ctx.s, loan, form.get("body", ""), actor=ctx.user.email)
        except ValueError:
            ctx.s.rollback()
            return go(loan.id, "bad_reply")
        settle(ctx)
        return go(loan.id, "replied")
    post("/loans/{loan_id}/portal/reply", reply)

    def grant(ctx: Ctx, request: Request, form: dict, loan: LoanFile):
        try:
            portal.grant(ctx.s, loan, form.get("email", ""), actor=ctx.user.email)
        except ValueError:
            ctx.s.rollback()
            return go(loan.id, "bad_grant")
        settle(ctx)
        return go(loan.id, "granted")
    post("/loans/{loan_id}/portal/grant", grant)

    def revoke(ctx: Ctx, request: Request, form: dict, loan: LoanFile):
        grant_id = to_id(request.path_params["grant_id"])
        row = ctx.s.get(Grant, grant_id) if grant_id is not None else None
        # A grant of another loan file or company is answered as not found, like any other foreign row.
        if row is None or row.loan_file_id != loan.id or row.company_id != loan.company_id:
            return shell("Not found", '<p class="err" role="alert">No such portal access.</p>', ctx, "Loans", 404)
        if row.revoked_at is None:
            portal.revoke(ctx.s, row, actor=ctx.user.email)
        settle(ctx)
        return go(loan.id, "revoked")
    post("/loans/{loan_id}/portal/grants/{grant_id}/revoke", revoke)

    return router
