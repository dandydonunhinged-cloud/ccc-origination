"""Staff screens for lender submission: what blocks a submission, sending it, recording the lender's
responses, approval terms and conditions, withdrawing, and clearing to close.

Built like the underwriting screens (same session handling, CSRF, headers and escaping):
- Reading needs `leads.read`; every change needs `leads.write` (owner and processor, not viewer).
- A loan file or submission of another company is answered as "not found".
- Pod errors (ValueError) are shown on the page with a 400, never as a server error. The text goes through
  `scrub()` first. Lender loan numbers, notes and conditions are escaped; the package sent is summarised,
  not printed.
- Opening the page re-checks underwriting (the pod's `blockers` does), which can record a new run; that is
  committed so what the page says matches what a submit would find.
"""
from __future__ import annotations

import hmac
from typing import Callable
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from starlette.concurrency import run_in_threadpool

from tmap.kernel import bus
from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import (MAX_BODY, Ctx, _first, back_link, e, redirect, shell, stamp, table, to_id)
from tmap.pods.intake.pod import LoanFile, cents
from tmap.pods.intake.screens import choice_field, dollars, int_field, money_field, scrub, text_field
from tmap.pods.submission.pod import ACTIVE, CHANNELS, RESPONSES, Submission

MESSAGES = {"submitted": "Submitted to the lender.", "responded": "Lender response recorded.",
            "condition": "Lender condition recorded.", "withdrawn": "Submission withdrawn.",
            "cleared": "Cleared to close."}
STATUS_LABELS = {"submitted": "Submitted", "in_review": "In review", "approved": "Approved", "suspended": "Suspended",
                 "declined": "Declined", "withdrawn": "Withdrawn", "clear_to_close": "Clear to close"}
CHANNEL_LABELS = {"lender_portal": "Lender portal", "email": "Email", "api": "API"}
RESPONSE_LABELS = {"in_review": "In review", "approved": "Approved", "suspended": "Suspended", "declined": "Declined"}


def build_submission_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, sub_pod = registry.get("access"), registry.get("submission")

    def forbidden(ctx: Ctx, text: str = "Your role does not allow this.") -> HTMLResponse:
        return shell("Not allowed", f"<p>{e(text)}</p>" + back_link("/admin", "Back to the dashboard"),
                     ctx, status=403)

    def not_found(ctx: Ctx, what: str = "loan file") -> HTMLResponse:
        return shell("Not found", f'<p class="err" role="alert">No such {e(what)}.</p>'
                     + back_link("/admin/loans", "All loan files"), ctx, "Loans", 404)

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

    def find_loan(ctx: Ctx, raw_id: str) -> LoanFile | None:
        loan_id = to_id(raw_id)
        loan = ctx.s.get(LoanFile, loan_id) if loan_id is not None else None
        return loan if loan is not None and loan.company_id == ctx.user.company_id else None

    def lender_name(ctx: Ctx, lender_id: int | None) -> str:
        from tmap.pods.lenders.pod import Lender
        lender = ctx.s.get(Lender, lender_id) if lender_id else None
        return lender.name if lender is not None and lender.company_id == ctx.user.company_id else "unknown lender"

    def codes_for(loan: LoanFile) -> dict:
        return registry.get("underwriting_consumer" if loan.section == "consumer"
                            else "underwriting_investor").text

    # -- the page ---------------------------------------------------------------------
    def terms_text(sub: Submission) -> str:
        t = sub.approved_terms or {}
        if not t:
            return "none yet"
        parts = []
        if t.get("rate_pct"):
            parts.append(f"{t['rate_pct']}%")
        if t.get("amount_cents"):
            parts.append(dollars(t["amount_cents"]))
        if t.get("term_months"):
            parts.append(f"{t['term_months']} months")
        if t.get("expires"):
            parts.append(f"expires {t['expires']}")
        return ", ".join(parts)

    def active_forms(ctx: Ctx, loan: LoanFile, sub: Submission) -> str:
        base = f"/admin/loans/{loan.id}/submission"
        hidden = f'<input type="hidden" name="submission_id" value="{sub.id}">'
        opts = "".join(f'<option value="{k}">{e(RESPONSE_LABELS[k])}</option>' for k in RESPONSES)
        out = ("<h2>Record the lender's response</h2>"
               f'<form class="box" method="post" action="{base}/respond">{ctx.csrf()}{hidden}'
               f'<label>Response<select name="kind" required>{opts}</select></label>'
               '<label>Note (required for suspended and declined)<textarea name="note" maxlength="1000" rows="2">'
               '</textarea></label>'
               '<p class="hint">Approved terms, required for an approval:</p>'
               '<label>Approved rate, percent<input name="rate_pct" maxlength="8" inputmode="decimal" '
               'autocomplete="off"></label>'
               '<label>Approved amount<input name="amount" maxlength="24" inputmode="decimal" '
               'autocomplete="off"></label>'
               '<label>Term, months<input name="term_months" maxlength="3" inputmode="numeric"></label>'
               '<label>Approval expires<input type="date" name="expires"></label>'
               '<button>Record response</button></form>')
        code_opts = "".join(f'<option value="{e(code)}">{e(t["title"])}</option>' for code, t in codes_for(loan).items())
        out += ("<h2>Record a lender condition</h2>"
                f'<form class="box" method="post" action="{base}/condition">{ctx.csrf()}{hidden}'
                f'<label>Type<select name="code" required>{code_opts}</select></label>'
                '<label>What the lender asked for<textarea name="text" required maxlength="500" rows="2">'
                '</textarea></label><button>Record lender condition</button></form>')
        if sub.status == "approved":
            out += ("<h2>Clear to close</h2>"
                    f'<form class="box" method="post" action="{base}/clear">{ctx.csrf()}{hidden}'
                    '<p class="hint">Needs every lender condition cleared and every closing item in hand.</p>'
                    '<button>Clear to close</button></form>')
        out += ("<h2>Withdraw</h2>"
                f'<form class="box" method="post" action="{base}/withdraw">{ctx.csrf()}{hidden}'
                '<label>Why is it withdrawn?<textarea name="reason" required maxlength="500" rows="2">'
                '</textarea></label><button>Withdraw submission</button></form>')
        return out

    def submission_page(ctx: Ctx, request: Request, loan: LoanFile, error: str = "", status: int = 200):
        can_write = ctx.can("leads.write")
        base = f"/admin/loans/{loan.id}/submission"
        msg = MESSAGES.get(request.query_params.get("msg", ""))
        body = f'<p class="ok" role="status">{e(msg)}</p>' if msg and not error else ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link(f"/admin/loans/{loan.id}", f"Loan file {loan.id}")
        body += f'<p><a href="/admin/loans/{loan.id}/underwriting">Underwriting for this file</a></p>'
        sub = sub_pod.active(ctx.s, loan.id)
        blockers = sub_pod.blockers(ctx.s, loan)
        ctx.s.commit()  # a re-check may have recorded a new underwriting run
        body += "<h2>Can it be submitted?</h2>"
        if sub is not None:
            body += '<p class="hint">The file has an active submission, shown below.</p>'
        elif blockers:
            body += ('<p class="err" role="alert">Not yet:</p><ul>'
                     + "".join(f"<li>{e(b)}</li>" for b in blockers) + "</ul>")
        else:
            body += '<p class="ok">Nothing blocks this file. It can be submitted.</p>'
        if sub is None and can_write and not blockers:
            body += ("<h2>Submit to the lender</h2>"
                     f'<form class="box" method="post" action="{base}/submit">{ctx.csrf()}'
                     f'<label>Channel<select name="channel" required>'
                     + "".join(f'<option value="{c}">{e(CHANNEL_LABELS[c])}</option>' for c in CHANNELS)
                     + '</select></label><label>Lender loan number<input name="lender_loan_number" '
                       'maxlength="60" autocomplete="off"></label><button>Submit</button></form>')
        if sub is not None:
            body += "<h2>Active submission</h2>"
            body += ('<dl class="facts">' + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in (
                ("Status", STATUS_LABELS.get(sub.status, sub.status)), ("Lender", lender_name(ctx, sub.lender_id)),
                ("Channel", CHANNEL_LABELS.get(sub.channel, sub.channel)),
                ("Lender loan number", sub.lender_loan_number or "none"), ("Submitted by", sub.submitted_by),
                ("Submitted", stamp(sub.submitted_at)), ("Last lender contact", stamp(sub.last_lender_at) or "none"),
                ("Approved terms", terms_text(sub)),
                ("Estimate at submission", (f"{(sub.estimate or {}).get('rate_pct')}%"
                                            if (sub.estimate or {}).get("rate_pct") else "none")))) + "</dl>")
            body += "<h3>Log</h3>" + str(table(["When", "What", "Note", "By"],
                                               [[stamp(x.at), x.kind, x.note or "", x.actor]
                                                for x in sub_pod.log(ctx.s, sub.id)]))
            if can_write:
                body += active_forms(ctx, loan, sub)
        past = [x for x in sub_pod.submissions(ctx.s, loan.id) if sub is None or x.id != sub.id]
        if past:
            body += "<h2>Earlier submissions</h2>" + str(table(
                ["Lender", "Status", "Submitted", "Closed because"],
                [[lender_name(ctx, x.lender_id), STATUS_LABELS.get(x.status, x.status), stamp(x.submitted_at),
                  x.closed_reason or ""] for x in past]))
        return shell(f"Submission for loan file {loan.id}", body, ctx, "Loans", status)

    def page_for(ctx: Ctx, request: Request):
        loan = find_loan(ctx, request.path_params["loan_id"])
        return not_found(ctx) if loan is None else submission_page(ctx, request, loan)
    get_route("/loans/{loan_id}/submission", "leads.read", page_for)

    # -- changes ----------------------------------------------------------------------
    def change(ctx: Ctx, request: Request, form: dict, message: str, action: Callable[[LoanFile], object],
               needs_active: bool = True):
        loan = find_loan(ctx, request.path_params["loan_id"])
        if loan is None:
            return not_found(ctx)
        loan_id = loan.id
        try:
            if needs_active:
                sub = sub_pod.active(ctx.s, loan_id)
                if sub is None or str(sub.id) != form.get("submission_id", ""):
                    raise ValueError("There is no such active submission. Reload the page.")
                action(loan, sub)
            else:
                action(loan)
        except ValueError as exc:
            ctx.s.rollback()
            return submission_page(ctx, request, ctx.s.get(LoanFile, loan_id), scrub(str(exc), form), 400)
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"/admin/loans/{loan_id}/submission?msg={message}")

    def submit(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            channel = choice_field(form, "channel", "Channel", CHANNELS, required=True)
            number = text_field(form, "lender_loan_number", "Lender loan number", 60)
            sub_pod.submit(ctx.s, loan, actor=ctx.user.email, channel=channel, lender_loan_number=number)
        return change(ctx, request, form, "submitted", action, needs_active=False)
    post_route("/loans/{loan_id}/submission/submit", "leads.write", submit)

    def respond(ctx: Ctx, request: Request, form: dict):
        def action(loan, sub):
            kind = choice_field(form, "kind", "Response", RESPONSES, required=True)
            note = text_field(form, "note", "Note", 1000) or ""
            terms = {}
            if kind == "approved":
                rate = text_field(form, "rate_pct", "Rate", 8)
                amount = money_field(form, "amount", "Amount")
                terms = {"rate_pct": rate, "amount_cents": cents(amount) if amount else None,
                         "term_months": int_field(form, "term_months", "Term", 1, 600),
                         "expires": text_field(form, "expires", "Expiry date", 10)}
            sub_pod.respond(ctx.s, sub, kind=kind, actor=ctx.user.email, note=note, terms=terms)
        return change(ctx, request, form, "responded", action)
    post_route("/loans/{loan_id}/submission/respond", "leads.write", respond)

    def condition(ctx: Ctx, request: Request, form: dict):
        def action(loan, sub):
            code = choice_field(form, "code", "Type", codes_for(loan), required=True)
            text = text_field(form, "text", "Text", 500, required=True)
            sub_pod.lender_condition(ctx.s, sub, code=code, text=text, actor=ctx.user.email)
        return change(ctx, request, form, "condition", action)
    post_route("/loans/{loan_id}/submission/condition", "leads.write", condition)

    def withdraw(ctx: Ctx, request: Request, form: dict):
        def action(loan, sub):
            sub_pod.withdraw(ctx.s, sub, actor=ctx.user.email,
                             reason=text_field(form, "reason", "Reason", 500, required=True))
        return change(ctx, request, form, "withdrawn", action)
    post_route("/loans/{loan_id}/submission/withdraw", "leads.write", withdraw)

    def clear(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "cleared",
                      lambda loan, sub: sub_pod.clear_to_close(ctx.s, sub, actor=ctx.user.email))
    post_route("/loans/{loan_id}/submission/clear", "leads.write", clear)

    return router
