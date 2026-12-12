"""Staff screens for post-close: the record kept for every funded loan, and the dates that bring the borrower back.

Built like the funding screens (same session handling, CSRF, headers and escaping):
- Reading needs `leads.read`. Updating terms, recording a payoff and running the rate watch need `leads.write`
  (owner and processor, not viewer). None of them touch company-wide settings or money owed to us.
- A loan file of another company is answered as "not found".
- Pod errors (ValueError) are shown on the page with a 400, never as a server error.
"""
from __future__ import annotations

import hmac
from datetime import date, timedelta
from typing import Callable
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from tmap.kernel import bus
from tmap.kernel.db import utcnow
from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import (MAX_BODY, Ctx, Raw, _first, back_link, e, redirect, shell, table, to_id)
from tmap.pods.closing.screens import iso_date
from tmap.pods.funding.screens import decimal_field
from tmap.pods.intake.pod import SECTIONS, LoanFile
from tmap.pods.intake.screens import choice_field, dollars, int_field, text_field
from tmap.pods.postclose.pod import ClosedLoan, Trigger

HORIZON_DAYS = 90
MESSAGES = {"terms": "Terms saved and the dates replanned.", "payoff": "Payoff recorded and the pending triggers cancelled."}
KIND_LABELS = {"maturity": "Short-term loan matures", "prepay_end": "Prepayment penalty ends",
               "balloon": "Balloon due", "anniversary": "One year since closing", "rate_drop": "Market rate drop"}
STATUS_LABELS = {"pending": "Pending", "fired": "Fired", "suppressed": "Suppressed", "cancelled": "Cancelled"}
SECTION_LABELS = {"investor": "Investor", "commercial": "Commercial", "consumer": "Consumer"}


def optional_date(form: dict, key: str, label: str) -> date | None:
    return iso_date(form, key, label) if form.get(key, "").strip() else None


def build_postclose_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, pod = registry.get("access"), registry.get("postclose")

    def forbidden(ctx: Ctx, text: str = "Your role does not allow this.") -> HTMLResponse:
        return shell("Not allowed", f"<p>{e(text)}</p>" + back_link("/admin", "Back to the dashboard"),
                     ctx, status=403)

    def not_found(ctx: Ctx) -> HTMLResponse:
        return shell("Not found", '<p class="err" role="alert">No such loan file.</p>'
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

    def day(value) -> str:
        return f"{value:%a %b %d, %Y}" if value else "none"

    def iso(value) -> str:
        return value.isoformat() if value else ""

    def trigger_rows(items: list[Trigger], link: bool = False) -> list[list]:
        rows = []
        for t in items:
            row = [KIND_LABELS.get(t.kind, t.kind), day(t.event_on), day(t.fire_on),
                   STATUS_LABELS.get(t.status, t.status), t.note or ""]
            if link:
                row.insert(0, Raw(f'<a href="/admin/loans/{t.loan_file_id}/after-closing">'
                                  f'Loan file {t.loan_file_id}</a>'))
            rows.append(row)
        return rows

    # -- one loan ----------------------------------------------------------------------
    def summary(ctx: Ctx, rec: ClosedLoan) -> str:
        rows = [("Status", "Paid off" if rec.status == "paid_off" else "Active"),
                ("Section", SECTION_LABELS.get(rec.section, rec.section)),
                ("Lender", lender_name(ctx, rec.lender_id) if rec.lender_id else "none"),
                ("Loan amount", dollars(rec.amount_cents) or "not set"),
                ("Note rate", f"{rec.rate_pct}%" if rec.rate_pct else "not set"),
                ("Term", f"{rec.term_months} months" if rec.term_months else "not set"),
                ("Funded on", day(rec.funded_on)), ("First payment", day(rec.first_payment_on)),
                ("Maturity", day(rec.maturity_on)), ("Prepayment penalty ends", day(rec.prepay_penalty_ends_on)),
                ("Balloon due", day(rec.balloon_on)), ("Servicer", rec.servicer or "not recorded"),
                ("Servicing loan number", rec.servicer_loan_number or "not recorded"),
                ("Compensation reconciled", "Yes" if rec.comp_reconciled else "No")]
        if rec.status == "paid_off":
            rows += [("Paid off on", day(rec.paid_off_on)), ("How", rec.payoff_reason or "")]
        return ("<h2>Note terms</h2><dl class=\"facts\">"
                + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in rows) + "</dl>")

    def forms(ctx: Ctx, rec: ClosedLoan) -> str:
        base = f"/admin/loans/{rec.loan_file_id}/after-closing"

        def field(name: str, label: str, value, kind: str = "text", extra: str = "") -> str:
            return (f'<label>{e(label)}<input {"type=date " if kind == "date" else ""}name="{name}" '
                    f'value="{e(value if value is not None else "")}" {extra}></label>')
        return ("<h2>Update the terms</h2>"
                f'<form class="box" method="post" action="{base}/terms">{ctx.csrf()}'
                + field("servicer", "Servicer", rec.servicer, extra='maxlength="120"')
                + field("servicer_loan_number", "Servicing loan number", rec.servicer_loan_number,
                        extra='maxlength="60" autocomplete="off"')
                + field("first_payment_on", "First payment date", iso(rec.first_payment_on), "date")
                + field("term_months", "Term (months)", rec.term_months, extra='maxlength="3" inputmode="numeric"')
                + field("rate_pct", "Note rate (%)", rec.rate_pct, extra='maxlength="12" inputmode="decimal"')
                + field("prepay_penalty_ends_on", "Prepayment penalty ends", iso(rec.prepay_penalty_ends_on), "date")
                + field("balloon_on", "Balloon due", iso(rec.balloon_on), "date")
                + "<button>Save terms</button></form>"
                "<h2>Record a payoff</h2>"
                f'<form class="box" method="post" action="{base}/payoff">{ctx.csrf()}'
                f'<label>Paid off on<input type="date" name="paid_off_on" value="{utcnow().date().isoformat()}" '
                'required></label>'
                '<label>How it was paid off (refinanced with us, sold the property, ...)'
                '<input name="reason" maxlength="200" required></label>'
                "<button>Record payoff</button></form>")

    def loan_page(ctx: Ctx, request: Request, loan: LoanFile, error: str = "", status: int = 200):
        msg = MESSAGES.get(request.query_params.get("msg", ""))
        body = f'<p class="ok" role="status">{e(msg)}</p>' if msg and not error else ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link(f"/admin/loans/{loan.id}", f"Loan file {loan.id}")
        body += back_link(f"/admin/loans/{loan.id}/compensation", "Compensation for this file")
        body += back_link("/admin/after-closing", "All after-closing work")
        rec = pod.get(ctx.s, loan.id)
        if rec is None:
            body += "<p>This loan has not funded yet, so there is no after-closing record.</p>"
            return shell(f"After closing for loan file {loan.id}", body, ctx, "Loans", status)
        body += summary(ctx, rec)
        body += "<h2>Triggers</h2>" + str(table(["Event", "Date", "Brings the borrower back on", "Status", "Note"],
                                                 trigger_rows(pod.triggers(ctx.s, loan.id))))
        if ctx.can("leads.write") and rec.status == "active":
            body += forms(ctx, rec)
        return shell(f"After closing for loan file {loan.id}", body, ctx, "Loans", status)

    def page_for(ctx: Ctx, request: Request):
        loan = find_loan(ctx, request.path_params["loan_id"])
        return not_found(ctx) if loan is None else loan_page(ctx, request, loan)
    get_route("/loans/{loan_id}/after-closing", "leads.read", page_for)

    def change(ctx: Ctx, request: Request, form: dict, message: str, action: Callable[[ClosedLoan], object]):
        loan = find_loan(ctx, request.path_params["loan_id"])
        if loan is None:
            return not_found(ctx)
        loan_id = loan.id
        try:
            rec = pod.get(ctx.s, loan_id)
            if rec is None:
                raise ValueError("This loan has not funded yet, so there is no after-closing record.")
            action(rec)
        except ValueError as exc:
            ctx.s.rollback()
            return loan_page(ctx, request, ctx.s.get(LoanFile, loan_id), str(exc), 400)
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"/admin/loans/{loan_id}/after-closing?msg={message}")

    def terms(ctx: Ctx, request: Request, form: dict):
        def action(rec):
            fields = {"servicer": text_field(form, "servicer", "Servicer", 120),
                      "servicer_loan_number": text_field(form, "servicer_loan_number", "Servicing loan number", 60),
                      "first_payment_on": optional_date(form, "first_payment_on", "First payment date"),
                      "term_months": int_field(form, "term_months", "Term", 1, 480),
                      "rate_pct": decimal_field(form, "rate_pct", "Note rate", "0", "100", required=False),
                      "prepay_penalty_ends_on": optional_date(form, "prepay_penalty_ends_on",
                                                              "Prepayment penalty end date"),
                      "balloon_on": optional_date(form, "balloon_on", "Balloon date")}
            pod.update_terms(ctx.s, rec, actor=ctx.user.email, **fields)
        return change(ctx, request, form, "terms", action)
    post_route("/loans/{loan_id}/after-closing/terms", "leads.write", terms)

    def payoff(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "payoff", lambda rec: pod.record_payoff(
            ctx.s, rec, paid_off_on=iso_date(form, "paid_off_on", "Paid off on"), actor=ctx.user.email,
            reason=text_field(form, "reason", "Reason", 200, required=True)))
    post_route("/loans/{loan_id}/after-closing/payoff", "leads.write", payoff)

    # -- all loans ---------------------------------------------------------------------
    def overview_page(ctx: Ctx, request: Request, error: str = "", status: int = 200):
        today = utcnow().date()
        raw = request.query_params.get("created", "")
        created = to_id(raw)
        body = ""
        if request.query_params.get("msg") == "rate_watch" and created is not None and not error:
            body += (f'<p class="ok" role="status">Rate watch created {created} trigger(s)'
                     + (" and they fire on the next cycle." if created else ".") + "</p>")
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link("/admin/loans", "All loan files")
        company = ctx.user.company_id
        upcoming = list(ctx.s.scalars(select(Trigger).where(
            Trigger.company_id == company, Trigger.status == "pending",
            Trigger.fire_on <= today + timedelta(days=HORIZON_DAYS)).order_by(Trigger.fire_on, Trigger.id)))
        body += f"<h2>Triggers in the next {HORIZON_DAYS} days</h2>" + str(table(
            ["Loan", "Event", "Date", "Brings the borrower back on", "Status", "Note"],
            trigger_rows(upcoming, link=True)))
        bare = list(ctx.s.scalars(select(ClosedLoan).where(
            ClosedLoan.company_id == company, ClosedLoan.status == "active", ClosedLoan.servicer.is_(None))
            .order_by(ClosedLoan.funded_on, ClosedLoan.loan_file_id)))
        body += "<h2>Loans with no servicer recorded</h2>" + str(table(
            ["Loan", "Funded on", "Section", "Loan amount"],
            [[Raw(f'<a href="/admin/loans/{r.loan_file_id}/after-closing">Loan file {r.loan_file_id}</a>'),
              day(r.funded_on), SECTION_LABELS.get(r.section, r.section), dollars(r.amount_cents) or "not set"]
             for r in bare]))
        if ctx.can("leads.write"):
            opts = "".join(f'<option value="{s}">{e(SECTION_LABELS[s])}</option>' for s in SECTIONS)
            body += ("<h2>Rate watch</h2>"
                     '<p class="hint">Enter today\'s market rate for a section. Every seasoned active loan whose note '
                     "rate is 0.75 points or more above it gets a rate-drop trigger, at most once in 180 days.</p>"
                     f'<form class="box" method="post" action="/admin/after-closing/rate-watch">{ctx.csrf()}'
                     f'<label>Section<select name="section" required>{opts}</select></label>'
                     '<label>Market rate (%)<input name="market_rate_pct" maxlength="12" inputmode="decimal" '
                     'autocomplete="off" required></label><button>Run rate watch</button></form>')
        return shell("After closing", body, ctx, "Loans", status)
    get_route("/after-closing", "leads.read", lambda ctx, request: overview_page(ctx, request))

    def rate_watch(ctx: Ctx, request: Request, form: dict):
        try:
            section = choice_field(form, "section", "Section", SECTIONS, required=True)
            market = decimal_field(form, "market_rate_pct", "Market rate", "0", "100")
            made = pod.rate_watch(ctx.s, ctx.user.company_id, section=section, market_rate_pct=market,
                                  today=utcnow().date(), actor=ctx.user.email)
        except ValueError as exc:
            ctx.s.rollback()
            return overview_page(ctx, request, str(exc), 400)
        n = len(made)
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"/admin/after-closing?msg=rate_watch&created={n}")
    post_route("/after-closing/rate-watch", "leads.write", rate_watch)

    return router
