"""Staff screens for the compensation ledger.

Built like the funding screens (same session handling, CSRF, headers and escaping):
- Reading needs `leads.read`. Recording a payment and setting the expected amount need `leads.write` (owner and
  processor): they enter facts that arrived or were agreed in writing.
- Reversing a payment and accepting a difference need `settings.write` (owner only). Both change what the books say
  we earned: a reversal takes money out of the received total, and accepting a difference writes off the gap between
  what the lender owed and what it paid. The ledger stays append-only either way; the owner's name and reason are
  kept on the entry.
- A loan file of another company is answered as "not found".
- Pod errors (ValueError) are shown on the page with a 400, never as a server error.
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
from tmap.kernel.db import utcnow
from tmap.kernel.models import OptimizationRun
from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import (MAX_BODY, Ctx, Raw, _first, back_link, e, redirect, shell, stamp, table, to_id)
from tmap.pods.closing.screens import iso_date
from tmap.pods.comp.pod import CompAccount, CompEntry
from tmap.pods.intake.pod import LoanFile
from tmap.pods.intake.screens import dollars, money_field, text_field

MESSAGES = {"payment": "Payment recorded.", "reversed": "Payment reversed.",
            "accepted": "Difference accepted and the account reconciled.", "expected": "Expected amount saved."}
STATUSES = ("needs_expected", "open", "difference", "reconciled", "awaiting_sale")
STATUS_LABELS = {"needs_expected": "Needs an expected amount", "open": "Open", "difference": "Difference",
                 "reconciled": "Reconciled", "awaiting_sale": "Awaiting sale"}
CHANNEL_LABELS = {"brokered": "Brokered", "table_funded": "Table funded", "own_name": "Own name"}
KIND_LABELS = {"payment": "Payment", "reversal": "Reversal", "sale_settlement": "Sale settlement",
               "accepted_difference": "Accepted difference"}


def need_money(form: dict, key: str, label: str) -> str:
    value = money_field(form, key, label)
    if value is None:
        raise ValueError(f"{label} is required.")
    return value


def build_comp_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, pod = registry.get("access"), registry.get("comp")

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

    def plain(cents_value: int | None) -> str:
        return dollars(cents_value) or "not set"

    def day(value) -> str:
        return f"{value:%a %b %d, %Y}" if value else "none"

    def money_input(cents_value: int | None) -> str:
        return f"{cents_value // 100}.{cents_value % 100:02d}" if cents_value is not None else ""

    # -- one loan ----------------------------------------------------------------------
    def summary(ctx: Ctx, acct: CompAccount) -> str:
        got = pod.received(ctx.s, acct.loan_file_id)
        rows = [("Status", STATUS_LABELS.get(acct.status, acct.status)),
                ("Channel", CHANNEL_LABELS.get(acct.channel, acct.channel)),
                ("Lender", lender_name(ctx, acct.lender_id) if acct.lender_id else "none"),
                ("Loan amount", plain(acct.amount_cents)), ("Funded on", day(acct.funded_on)),
                ("Expected", plain(acct.expected_cents)), ("Basis", acct.expected_basis or "none"),
                ("Received", plain(got))]
        if acct.expected_cents is not None:
            rows.append(("Still owed", plain(acct.expected_cents - got)))
        if acct.reconciled_at:
            rows.append(("Reconciled", stamp(acct.reconciled_at)))
        return ("<h2>Account</h2><dl class=\"facts\">"
                + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in rows) + "</dl>")

    def ledger(ctx: Ctx, loan: LoanFile, acct: CompAccount) -> str:
        base = f"/admin/loans/{loan.id}/compensation"
        entries = pod.entries(ctx.s, loan.id)
        reversed_ids = {x.reverses_id for x in entries if x.reverses_id is not None}
        owner = ctx.can("settings.write")
        rows = []
        for x in entries:
            action = ""
            if owner and x.kind == "payment" and x.id not in reversed_ids:
                action = Raw(f'<form class="inline" method="post" action="{base}/reverse">{ctx.csrf()}'
                             f'<input type="hidden" name="entry_id" value="{x.id}">'
                             '<input name="reason" maxlength="500" required placeholder="Why reverse? (5+ characters)" '
                             f'aria-label="Reason for reversing entry {x.id}"><button>Reverse</button></form>')
            elif x.id in reversed_ids:
                action = "Reversed"
            rows.append([KIND_LABELS.get(x.kind, x.kind), dollars(x.amount_cents), day(x.on), x.reference or "",
                         x.note or "", x.by, action])
        return ("<h2>Ledger</h2>" + str(table(["Kind", "Amount", "Date", "Reference", "Note", "By", ""], rows)))

    def forms(ctx: Ctx, loan: LoanFile, acct: CompAccount) -> str:
        base = f"/admin/loans/{loan.id}/compensation"
        out = ""
        if ctx.can("leads.write"):
            if acct.status in ("needs_expected", "open"):
                out += ("<h2>Set the expected amount</h2>"
                        f'<form class="box" method="post" action="{base}/expected">{ctx.csrf()}'
                        '<label>Expected compensation<input name="amount" maxlength="24" inputmode="decimal" '
                        f'autocomplete="off" value="{e(money_input(acct.expected_cents))}" required></label>'
                        '<label>Where the figure comes from (10+ characters)<input name="basis" maxlength="300" '
                        'required placeholder="Compensation agreement dated ..."></label>'
                        "<button>Save expected amount</button></form>")
            if acct.status != "awaiting_sale":
                out += ("<h2>Record a payment</h2>"
                        f'<form class="box" method="post" action="{base}/payment">{ctx.csrf()}'
                        '<label>Amount<input name="amount" maxlength="24" inputmode="decimal" autocomplete="off" '
                        'required></label>'
                        f'<label>Received on<input type="date" name="received_on" value="{utcnow().date().isoformat()}" '
                        'required></label>'
                        '<label>Reference (check, wire or statement number)<input name="reference" maxlength="120" '
                        'required autocomplete="off"></label><button>Record payment</button></form>')
        if ctx.can("settings.write") and acct.status == "difference":
            diff = (acct.expected_cents or 0) - pod.received(ctx.s, loan.id)
            out += ("<h2>Accept the difference</h2>"
                    f'<p class="hint">Received is {e(dollars(abs(diff)))} {"short of" if diff > 0 else "over"} '
                    "what was expected. Accepting it closes the gap in the ledger, under your name.</p>"
                    f'<form class="box" method="post" action="{base}/accept">{ctx.csrf()}'
                    '<label>Why the difference is accepted (10+ characters)<input name="reason" maxlength="500" '
                    'required></label><button>Accept difference</button></form>')
        return out

    def account_page(ctx: Ctx, request: Request, loan: LoanFile, error: str = "", status: int = 200):
        msg = MESSAGES.get(request.query_params.get("msg", ""))
        body = f'<p class="ok" role="status">{e(msg)}</p>' if msg and not error else ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link(f"/admin/loans/{loan.id}", f"Loan file {loan.id}")
        body += back_link(f"/admin/loans/{loan.id}/funding", "Funding for this file")
        body += back_link("/admin/compensation", "All compensation accounts")
        acct = pod.get(ctx.s, loan.id)
        if acct is None:
            body += "<p>This loan has not funded yet, so there is no compensation account.</p>"
            return shell(f"Compensation for loan file {loan.id}", body, ctx, "Loans", status)
        body += summary(ctx, acct) + ledger(ctx, loan, acct) + forms(ctx, loan, acct)
        return shell(f"Compensation for loan file {loan.id}", body, ctx, "Loans", status)

    def page_for(ctx: Ctx, request: Request):
        loan = find_loan(ctx, request.path_params["loan_id"])
        return not_found(ctx) if loan is None else account_page(ctx, request, loan)
    get_route("/loans/{loan_id}/compensation", "leads.read", page_for)

    def change(ctx: Ctx, request: Request, form: dict, message: str, action: Callable[[CompAccount], object]):
        loan = find_loan(ctx, request.path_params["loan_id"])
        if loan is None:
            return not_found(ctx)
        loan_id = loan.id
        try:
            acct = pod.get(ctx.s, loan_id)
            if acct is None:
                raise ValueError("This loan has not funded yet, so there is no compensation account.")
            action(acct)
        except ValueError as exc:
            ctx.s.rollback()
            return account_page(ctx, request, ctx.s.get(LoanFile, loan_id), str(exc), 400)
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"/admin/loans/{loan_id}/compensation?msg={message}")

    def payment(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "payment", lambda acct: pod.record_payment(
            ctx.s, acct, amount=need_money(form, "amount", "Amount"),
            received_on=iso_date(form, "received_on", "Received on"),
            reference=text_field(form, "reference", "Reference", 120, required=True), actor=ctx.user.email))
    post_route("/loans/{loan_id}/compensation/payment", "leads.write", payment)

    def expected(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "expected", lambda acct: pod.set_expected(
            ctx.s, acct, amount=need_money(form, "amount", "Expected compensation"),
            basis=text_field(form, "basis", "Basis", 300, required=True), actor=ctx.user.email))
    post_route("/loans/{loan_id}/compensation/expected", "leads.write", expected)

    def reverse(ctx: Ctx, request: Request, form: dict):
        def action(acct):
            eid = to_id(form.get("entry_id", ""))
            row = ctx.s.get(CompEntry, eid) if eid is not None else None
            if row is None or row.loan_file_id != acct.loan_file_id:
                raise ValueError("There is no such ledger entry. Reload the page.")
            pod.reverse(ctx.s, row, actor=ctx.user.email, on=utcnow().date(),
                        reason=text_field(form, "reason", "Reason", 500, required=True))
        return change(ctx, request, form, "reversed", action)
    post_route("/loans/{loan_id}/compensation/reverse", "settings.write", reverse)

    def accept(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "accepted", lambda acct: pod.accept_difference(
            ctx.s, acct, actor=ctx.user.email, on=utcnow().date(),
            reason=text_field(form, "reason", "Reason", 500, required=True)))
    post_route("/loans/{loan_id}/compensation/accept", "settings.write", accept)

    # -- all accounts ------------------------------------------------------------------
    def overview(ctx: Ctx, request: Request):
        chosen = request.query_params.get("status", "")
        chosen = chosen if chosen in STATUSES else ""
        query = select(CompAccount).where(CompAccount.company_id == ctx.user.company_id)
        if chosen:
            query = query.where(CompAccount.status == chosen)
        accounts = list(ctx.s.scalars(query.order_by(CompAccount.funded_on.desc(), CompAccount.loan_file_id)))
        rows, expected_total, received_total = [], 0, 0
        for a in accounts:
            got = pod.received(ctx.s, a.loan_file_id)
            expected_total += a.expected_cents or 0
            received_total += got
            rows.append([Raw(f'<a href="/admin/loans/{a.loan_file_id}/compensation">Loan file {a.loan_file_id}</a>'),
                         lender_name(ctx, a.lender_id) if a.lender_id else "none",
                         CHANNEL_LABELS.get(a.channel, a.channel), day(a.funded_on), plain(a.expected_cents),
                         dollars(got), STATUS_LABELS.get(a.status, a.status)])
        links = ['<a href="/admin/compensation"' + (' aria-current="true"' if not chosen else "") + ">All</a>"]
        links += [f'<a href="/admin/compensation?status={s}"' + (' aria-current="true"' if s == chosen else "")
                  + f">{e(STATUS_LABELS[s])}</a>" for s in STATUSES]
        body = back_link("/admin/loans", "All loan files")
        body += "<h2>Accounts</h2><p>Show: " + " | ".join(links) + "</p>"
        body += (f"<p>{len(accounts)} account(s). Expected {e(dollars(expected_total))}, "
                 f"received {e(dollars(received_total))}.</p>")
        body += str(table(["Loan", "Lender", "Channel", "Funded", "Expected", "Received", "Status"], rows))
        body += "<h2>Latest review by lender and channel</h2>"
        run = ctx.s.scalar(select(OptimizationRun).where(OptimizationRun.pod == "comp")
                           .order_by(OptimizationRun.ran_at.desc(), OptimizationRun.id.desc()))
        found = next((f for f in (run.findings if run else []) if f.get("kind") == "comp_by_lender_and_channel"), None)
        if found is None:
            body += '<p class="hint">No weekly review has run yet.</p>'
        else:
            body += (f'<p class="hint">Run {e(stamp(run.ran_at))}, funded in the last {found["window_days"]} days. '
                     f'Unpaid over 30 days: {found["unpaid_over_30_days"]}. '
                     f'Open differences: {found["open_differences"]}.</p>')
            body += str(table(["Lender", "Channel", "Loans", "Expected", "Received", "Reconciled"],
                              [[g["lender"], CHANNEL_LABELS.get(g["channel"], g["channel"]), g["loans"],
                                dollars(g["expected_cents"]), dollars(g["received_cents"]), g["reconciled"]]
                               for g in found["groups"]]))
        return shell("Compensation", body, ctx, "Loans")
    get_route("/compensation", "leads.read", overview)

    return router
