"""Staff screens for funding and loan sale, and the warehouse lines.

Built like the closing screens (same session handling, CSRF, headers and escaping):
- Reading needs `leads.read`; every change to a loan file needs `leads.write` (owner and processor, not viewer).
- Adding a warehouse line sets the company's credit facilities, so it needs `settings.write` (owner only), the same
  permission the other company-wide settings (markets, wording) use.
- A loan file of another company is answered as "not found".
- Pod errors (ValueError) are shown on the page with a 400, never as a server error.
- Wire details: the routing and account numbers are password-type inputs, are never written back into a page,
  and are removed from any error text. Nothing here ever shows more than the problems the pod reports.
"""
from __future__ import annotations

import hmac
import re
from datetime import date
from decimal import Decimal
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
from tmap.pods.closing.screens import clean, iso_date
from tmap.pods.funding.pod import (CHANNELS, COMMITMENT_TYPES, Advance, Commitment, Funding, PurchaseAdvice,
                                   WarehouseLine)
from tmap.pods.intake.pod import LoanFile
from tmap.pods.intake.screens import choice_field, dollars, money_field, text_field

MESSAGES = {"channel": "Channel changed.", "amount": "Loan amount saved.", "commitment": "Commitment recorded.",
            "commitment_cancelled": "Commitment cancelled.", "funded": "Funding recorded.",
            "rescinded": "Loan marked rescinded. A task was opened to tell the lender and title.",
            "advice": "Purchase advice recorded.", "accepted": "Purchase advice accepted.",
            "sold": "Sale settled and the warehouse advance paid off.", "line": "Warehouse line added."}
STATUS_LABELS = {"awaiting": "Awaiting funding", "funded": "Funded", "sold": "Sold", "rescinded": "Rescinded",
                 "cancelled": "Cancelled"}
CHANNEL_LABELS = {"brokered": "Brokered (lender funds in its own name)",
                  "table_funded": "Table funded (our name, lender's money at the table)",
                  "own_name": "Own name (warehouse line, then sold to an investor)"}
KIND_LABELS = {"best_efforts": "Best efforts", "mandatory": "Mandatory"}
ADVICE_LABELS = {"matched": "Matches", "mismatch": "Does not match", "accepted": "Accepted", "settled": "Settled"}
_DECIMAL = re.compile(r"\d{1,6}(\.\d{1,6})?")


def decimal_field(form: dict, key: str, label: str, low: str, high: str, required: bool = True) -> str | None:
    """A rate or price typed as 10.875 or 101.5%. Checked here because the pod's parser would raise a non-ValueError."""
    value = form.get(key, "").strip().rstrip("%").strip()
    if not value:
        if required:
            raise ValueError(f"{label} is required.")
        return None
    if not _DECIMAL.fullmatch(value) or not (Decimal(low) <= Decimal(value) <= Decimal(high)):
        raise ValueError(f"{label} must be a number from {low} to {high}.")
    return value


def need_money(form: dict, key: str, label: str) -> str:
    value = money_field(form, key, label)
    if value is None:
        raise ValueError(f"{label} is required.")
    return value


def build_funding_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, pod = registry.get("access"), registry.get("funding")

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

    def lines(ctx: Ctx, active_only: bool = False) -> list[WarehouseLine]:
        query = select(WarehouseLine).where(WarehouseLine.company_id == ctx.user.company_id)
        if active_only:
            query = query.where(WarehouseLine.active.is_(True))
        return list(ctx.s.scalars(query.order_by(WarehouseLine.id)))

    def lenders(ctx: Ctx) -> list:
        from tmap.pods.lenders.pod import Lender
        rows = ctx.s.scalars(select(Lender).where(Lender.company_id == ctx.user.company_id, Lender.status == "active")
                             .order_by(Lender.name))
        return [x for x in rows if "correspondent" in (x.channels or [])]

    def lender_name(ctx: Ctx, lender_id: int | None) -> str:
        from tmap.pods.lenders.pod import Lender
        lender = ctx.s.get(Lender, lender_id) if lender_id else None
        return lender.name if lender is not None and lender.company_id == ctx.user.company_id else "unknown lender"

    def day(value) -> str:
        return f"{value:%a %b %d, %Y}" if value else "none"

    def plain(cents_value: int | None) -> str:
        return dollars(cents_value) or "not set"

    def money_input(cents_value: int | None) -> str:
        return f"{cents_value // 100}.{cents_value % 100:02d}" if cents_value is not None else ""

    def problem_list(problems: list[str], on: date) -> str:
        if not problems:
            return f'<p class="ok" role="status">Nothing stops this loan funding on {e(day(on))}.</p>'
        return (f'<p class="err" role="alert">Funding on {e(day(on))} is stopped by:</p><ul class="problems">'
                + "".join(f"<li>{e(p)}</li>" for p in problems) + "</ul>")

    # -- the loan page -----------------------------------------------------------------
    def summary_section(ctx: Ctx, f: Funding) -> str:
        later = f.disburse_on_or_after > f.closed_on
        when = e(day(f.disburse_on_or_after))
        if later:
            when = (f'<strong class="warn">{when}</strong> (the borrower has a right to cancel until then; '
                    "no money goes out before it)")
        rows = (("Status", e(STATUS_LABELS.get(f.status, f.status))),
                ("Channel", e(CHANNEL_LABELS.get(f.channel, f.channel))),
                ("Lender", e(lender_name(ctx, f.lender_id) if f.lender_id else "none")),
                ("Loan amount", e(plain(f.amount_cents))),
                ("Note rate", e(f"{f.rate_pct}%" if f.rate_pct else "not set")),
                ("Closed on", e(day(f.closed_on))), ("Funds may go out on or after", when),
                ("Funded on", e(day(f.funded_on))), ("Funded by", e(f.funded_by or "none")),
                ("Confirmation", e(f.confirmation or "none")), ("Note", e(f.note or "none")))
        return ("<h2>Summary</h2><dl class=\"facts\">"
                + "".join(f"<dt>{e(k)}</dt><dd>{v}</dd>" for k, v in rows) + "</dl>")

    def terms_forms(ctx: Ctx, loan: LoanFile, f: Funding) -> str:
        base = f"/admin/loans/{loan.id}/funding"
        opts = "".join(f'<option value="{k}"{" selected" if k == f.channel else ""}>{e(CHANNEL_LABELS[k])}</option>'
                       for k in CHANNELS)
        return ("<h2>Channel and amount</h2>"
                f'<form class="box" method="post" action="{base}/channel">{ctx.csrf()}'
                f'<label>Channel<select name="channel" required>{opts}</select></label>'
                "<button>Change channel</button></form>"
                f'<form class="box" method="post" action="{base}/amount">{ctx.csrf()}'
                f'<label>Loan amount<input name="amount" maxlength="24" inputmode="decimal" autocomplete="off" '
                f'value="{e(money_input(f.amount_cents))}" required></label>'
                "<button>Set amount</button></form>")

    def commitments_section(ctx: Ctx, loan: LoanFile, f: Funding, can_write: bool) -> str:
        base = f"/admin/loans/{loan.id}/funding"
        rows = []
        for c in pod.commitments(ctx.s, loan.id):
            action = ""
            if can_write and c.status == "open":
                action = Raw(f'<form class="inline" method="post" action="{base}/commitment/cancel">{ctx.csrf()}'
                             f'<input type="hidden" name="commitment_id" value="{c.id}">'
                             f'<input name="reason" maxlength="200" required placeholder="Why cancel?" '
                             f'aria-label="Reason for cancelling commitment {e(c.number)}">'
                             "<button>Cancel</button></form>")
            rows.append([c.number, lender_name(ctx, c.investor_id), KIND_LABELS.get(c.kind, c.kind),
                         plain(c.amount_cents), f"{c.rate_pct}%", c.price_pct, day(c.expires_on), c.status, action])
        out = ("<h2>Investor commitments</h2>"
               + str(table(["Number", "Investor", "Type", "Amount", "Rate", "Price", "Expires", "Status", ""], rows)))
        if not (can_write and f.status in ("awaiting", "funded")):
            return out
        investors = lenders(ctx)
        if not investors:
            return out + '<p class="hint">No lender is set up with the correspondent channel, so there is no investor to choose.</p>'
        inv_opts = "".join(f'<option value="{x.id}">{e(x.name)}</option>' for x in investors)
        kind_opts = "".join(f'<option value="{k}">{e(KIND_LABELS[k])}</option>' for k in COMMITMENT_TYPES)
        return out + ("<h3>Add a commitment</h3>"
                      f'<form class="box" method="post" action="{base}/commitment">{ctx.csrf()}'
                      f'<label>Investor<select name="investor_id" required>{inv_opts}</select></label>'
                      '<label>Commitment number<input name="number" maxlength="60" required autocomplete="off"></label>'
                      f'<label>Type<select name="kind" required>{kind_opts}</select></label>'
                      f'<label>Amount<input name="amount" maxlength="24" inputmode="decimal" autocomplete="off" '
                      f'value="{e(money_input(f.amount_cents))}" required></label>'
                      f'<label>Rate (%)<input name="rate_pct" maxlength="12" inputmode="decimal" autocomplete="off" '
                      f'value="{e(f.rate_pct or "")}" required></label>'
                      '<label>Price (% of the loan amount)<input name="price_pct" maxlength="12" inputmode="decimal" '
                      'autocomplete="off" required></label>'
                      '<label>Expires on<input type="date" name="expires_on" required></label>'
                      "<button>Add commitment</button></form>")

    def wire_inputs() -> str:
        return ('<label>Routing number<input type="password" name="routing" maxlength="9" inputmode="numeric" '
                'autocomplete="off"></label>'
                '<label>Account number<input type="password" name="account" maxlength="17" inputmode="numeric" '
                'autocomplete="off"></label>')

    def funding_section(ctx: Ctx, loan: LoanFile, f: Funding, today: date, check_result: str = "") -> str:
        base = f"/admin/loans/{loan.id}/funding"
        out = "<h2>Fund the loan</h2>" + problem_list(pod.funding_problems(ctx.s, loan, on=today), today)
        out += '<p class="hint">This list is checked for today without wire details or a warehouse line chosen.</p>'
        out += check_result
        line_input = ""
        if f.channel == "own_name":
            opts = "".join(f'<option value="{x.id}">{e(x.name)}</option>' for x in lines(ctx, active_only=True))
            line_input = f'<label>Warehouse line<select name="line_id"><option value="">Choose a line</option>{opts}</select></label>'
        wire = wire_inputs() if f.channel in ("own_name", "table_funded") else ""
        fields = (f'<label>Funded on<input type="date" name="funded_on" value="{today.isoformat()}" required></label>'
                  '<label>Funding confirmation (the lender\'s funding number or the wire reference)'
                  '<input name="confirmation" maxlength="120" autocomplete="off"></label>' + line_input + wire)
        out += (f'<form class="box" method="post" action="{base}/fund">{ctx.csrf()}{fields}'
                "<button>Record funding</button></form>")
        out += ("<h3>Check a day without funding</h3>"
                f'<form class="box" method="post" action="{base}/check">{ctx.csrf()}{fields}'
                "<button>Check</button></form>")
        if f.disburse_on_or_after > f.closed_on:
            out += ("<h3>The borrower cancelled</h3>"
                    f'<form class="box" method="post" action="{base}/rescind">{ctx.csrf()}'
                    '<label>How and when the notice of cancellation arrived'
                    '<textarea name="note" required maxlength="500" rows="2"></textarea></label>'
                    "<button>Record rescission</button></form>")
        return out

    def sale_section(ctx: Ctx, loan: LoanFile, f: Funding, can_write: bool) -> str:
        base = f"/admin/loans/{loan.id}/funding"
        out = ""
        adv = pod.advance_for(ctx.s, loan.id)
        if adv is not None:
            line = ctx.s.get(WarehouseLine, adv.line_id)
            end = adv.paid_off_on or utcnow().date()
            rows = [["Warehouse line", line.name if line else "unknown"], ["Advance", plain(adv.amount_cents)],
                    ["Our equity", plain(adv.equity_cents)], ["Advanced on", day(adv.advanced_on)],
                    ["Days on the line", f"{(end - adv.advanced_on).days}" + ("" if adv.paid_off_on else " so far")]]
            if adv.paid_off_on:
                rows += [["Paid off on", day(adv.paid_off_on)], ["Payoff", plain(adv.payoff_cents)],
                         ["Interest", plain(adv.interest_cents)]]
            out += ("<h2>Warehouse advance</h2><dl class=\"facts\">"
                    + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in rows) + "</dl>")
        if f.channel != "own_name" or f.status not in ("funded", "sold"):
            return out
        advices = list(ctx.s.scalars(select(PurchaseAdvice).where(PurchaseAdvice.loan_file_id == loan.id)
                                     .order_by(PurchaseAdvice.id)))
        rows = []
        for pa in advices:
            diffs = Raw("<ul>" + "".join(f"<li>{e(d)}</li>" for d in (pa.differences or [])) + "</ul>") \
                if pa.differences else ""
            action = ""
            if can_write and pa.status == "mismatch":
                action = Raw(f'<form class="inline" method="post" action="{base}/advice/accept">{ctx.csrf()}'
                             f'<input type="hidden" name="advice_id" value="{pa.id}">'
                             '<input name="reason" maxlength="500" required placeholder="Why accept? (10+ characters)" '
                             f'aria-label="Reason for accepting advice {pa.id}"><button>Accept</button></form>')
            rows.append([day(pa.received_on), plain(pa.upb_cents), f"{pa.price_pct}", f"{pa.rate_pct}%",
                         plain(pa.fees_cents), plain(pa.interest_cents), plain(pa.proceeds_cents),
                         plain(pa.expected_proceeds_cents), ADVICE_LABELS.get(pa.status, pa.status), diffs,
                         pa.resolution or "", action])
        out += ("<h2>Purchase advice</h2>" + str(table(
            ["Received", "Balance", "Price", "Rate", "Fees", "Accrued interest", "Proceeds", "Expected",
             "Status", "Differences", "Accepted because", ""], rows)))
        if not can_write or f.status != "funded":
            return out
        out += ("<h3>Record the investor's purchase advice</h3>"
                f'<form class="box" method="post" action="{base}/advice">{ctx.csrf()}'
                f'<label>Loan balance<input name="upb" maxlength="24" inputmode="decimal" autocomplete="off" '
                f'value="{e(money_input(f.amount_cents))}" required></label>'
                '<label>Price<input name="price_pct" maxlength="12" inputmode="decimal" autocomplete="off" required></label>'
                f'<label>Rate (%)<input name="rate_pct" maxlength="12" inputmode="decimal" autocomplete="off" '
                f'value="{e(f.rate_pct or "")}" required></label>'
                '<label>Fees<input name="fees" maxlength="24" inputmode="decimal" autocomplete="off"></label>'
                '<label>Accrued interest paid to us<input name="interest" maxlength="24" inputmode="decimal" '
                'autocomplete="off"></label>'
                '<label>Proceeds<input name="proceeds" maxlength="24" inputmode="decimal" autocomplete="off" required></label>'
                '<label>Received on<input type="date" name="received_on" required></label>'
                "<button>Record purchase advice</button></form>"
                "<h3>Settle the sale</h3>"
                f'<form class="box" method="post" action="{base}/settle">{ctx.csrf()}'
                '<p class="hint">Needs a matching or accepted purchase advice. The amount must equal its proceeds.</p>'
                '<label>Amount received<input name="received" maxlength="24" inputmode="decimal" autocomplete="off" required></label>'
                '<label>Settled on<input type="date" name="settled_on" required></label>'
                "<button>Settle the sale</button></form>")
        return out

    def funding_page(ctx: Ctx, request: Request, loan: LoanFile, error: str = "", status: int = 200,
                     check_result: str = ""):
        can_write = ctx.can("leads.write")
        msg = MESSAGES.get(request.query_params.get("msg", ""))
        body = f'<p class="ok" role="status">{e(msg)}</p>' if msg and not error else ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link(f"/admin/loans/{loan.id}", f"Loan file {loan.id}")
        body += back_link(f"/admin/loans/{loan.id}/closing", "Closing for this file")
        body += back_link("/admin/warehouse", "Warehouse lines")
        f = pod.get(ctx.s, loan.id)
        if f is None:
            body += "<p>This loan has not closed yet, so there is no funding to work on.</p>"
            return shell(f"Funding for loan file {loan.id}", body, ctx, "Loans", status)
        body += summary_section(ctx, f)
        if can_write and f.status == "awaiting":
            body += terms_forms(ctx, loan, f)
        body += commitments_section(ctx, loan, f, can_write)
        if can_write and f.status == "awaiting":
            body += funding_section(ctx, loan, f, utcnow().date(), check_result)
        body += sale_section(ctx, loan, f, can_write)
        return shell(f"Funding for loan file {loan.id}", body, ctx, "Loans", status)

    def page_for(ctx: Ctx, request: Request):
        loan = find_loan(ctx, request.path_params["loan_id"])
        return not_found(ctx) if loan is None else funding_page(ctx, request, loan)
    get_route("/loans/{loan_id}/funding", "leads.read", page_for)

    # -- changes ----------------------------------------------------------------------
    def change(ctx: Ctx, request: Request, form: dict, message: str, action: Callable[[LoanFile], object]):
        loan = find_loan(ctx, request.path_params["loan_id"])
        if loan is None:
            return not_found(ctx)
        loan_id = loan.id
        try:
            action(loan)
        except ValueError as exc:
            ctx.s.rollback()
            return funding_page(ctx, request, ctx.s.get(LoanFile, loan_id), clean(str(exc), form), 400)
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"/admin/loans/{loan_id}/funding?msg={message}")

    def line_id_of(ctx: Ctx, form: dict) -> int | None:
        raw = form.get("line_id", "").strip()
        if not raw:
            return None
        line_id = to_id(raw)
        line = ctx.s.get(WarehouseLine, line_id) if line_id is not None else None
        if line is None or line.company_id != ctx.user.company_id:
            raise ValueError("Choose one of the warehouse lines offered.")
        return line.id

    def channel(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "channel", lambda loan: pod.set_channel(
            ctx.s, loan, channel=choice_field(form, "channel", "Channel", CHANNELS, required=True),
            actor=ctx.user.email))
    post_route("/loans/{loan_id}/funding/channel", "leads.write", channel)

    def amount(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "amount", lambda loan: pod.set_amount(
            ctx.s, loan, amount=need_money(form, "amount", "Loan amount"), actor=ctx.user.email))
    post_route("/loans/{loan_id}/funding/amount", "leads.write", amount)

    def commitment(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            investor_id = to_id(form.get("investor_id", ""))
            if investor_id is None:
                raise ValueError("Choose an investor.")
            pod.add_commitment(
                ctx.s, loan, investor_id=investor_id, number=text_field(form, "number", "Commitment number", 60, True),
                kind=choice_field(form, "kind", "Type", COMMITMENT_TYPES, required=True),
                amount=need_money(form, "amount", "Amount"),
                rate_pct=decimal_field(form, "rate_pct", "Rate", "0", "100"),
                price_pct=decimal_field(form, "price_pct", "Price", "0.001", "199.999"),
                expires_on=iso_date(form, "expires_on", "Expires on"), actor=ctx.user.email)
        return change(ctx, request, form, "commitment", action)
    post_route("/loans/{loan_id}/funding/commitment", "leads.write", commitment)

    def commitment_cancel(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            cid = to_id(form.get("commitment_id", ""))
            row = ctx.s.get(Commitment, cid) if cid is not None else None
            if row is None or row.loan_file_id != loan.id:
                raise ValueError("There is no such commitment. Reload the page.")
            pod.cancel_commitment(ctx.s, row, actor=ctx.user.email,
                                  reason=text_field(form, "reason", "Reason", 200, required=True))
        return change(ctx, request, form, "commitment_cancelled", action)
    post_route("/loans/{loan_id}/funding/commitment/cancel", "leads.write", commitment_cancel)

    def fund(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            pod.fund(ctx.s, loan, funded_on=iso_date(form, "funded_on", "Funded on"), actor=ctx.user.email,
                     confirmation=text_field(form, "confirmation", "Confirmation", 120) or "",
                     line_id=line_id_of(ctx, form), routing=form.get("routing", "").strip() or None,
                     account=form.get("account", "").strip() or None)
        return change(ctx, request, form, "funded", action)
    post_route("/loans/{loan_id}/funding/fund", "leads.write", fund)

    def check(ctx: Ctx, request: Request, form: dict):
        loan = find_loan(ctx, request.path_params["loan_id"])
        if loan is None:
            return not_found(ctx)
        try:
            on = iso_date(form, "funded_on", "Funded on")
            problems = pod.funding_problems(ctx.s, loan, on=on, line_id=line_id_of(ctx, form),
                                            routing=form.get("routing", "").strip() or None,
                                            account=form.get("account", "").strip() or None)
        except ValueError as exc:
            return funding_page(ctx, request, loan, clean(str(exc), form), 400)
        result = problem_list([clean(p, form) for p in problems], on)
        return funding_page(ctx, request, loan, check_result=result)
    post_route("/loans/{loan_id}/funding/check", "leads.write", check)

    def rescind(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "rescinded", lambda loan: pod.rescind(
            ctx.s, loan, actor=ctx.user.email, note=text_field(form, "note", "Note", 500, required=True)))
    post_route("/loans/{loan_id}/funding/rescind", "leads.write", rescind)

    def advice(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "advice", lambda loan: pod.record_purchase_advice(
            ctx.s, loan, upb=need_money(form, "upb", "Loan balance"),
            price_pct=decimal_field(form, "price_pct", "Price", "0.001", "199.999"),
            rate_pct=decimal_field(form, "rate_pct", "Rate", "0", "100"),
            fees=money_field(form, "fees", "Fees") or 0, interest=money_field(form, "interest", "Accrued interest") or 0,
            proceeds=need_money(form, "proceeds", "Proceeds"),
            received_on=iso_date(form, "received_on", "Received on"), actor=ctx.user.email))
    post_route("/loans/{loan_id}/funding/advice", "leads.write", advice)

    def advice_accept(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            aid = to_id(form.get("advice_id", ""))
            row = ctx.s.get(PurchaseAdvice, aid) if aid is not None else None
            if row is None or row.loan_file_id != loan.id:
                raise ValueError("There is no such purchase advice. Reload the page.")
            pod.accept_advice(ctx.s, row, actor=ctx.user.email,
                              reason=text_field(form, "reason", "Reason", 500, required=True))
        return change(ctx, request, form, "accepted", action)
    post_route("/loans/{loan_id}/funding/advice/accept", "leads.write", advice_accept)

    def settle(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "sold", lambda loan: pod.settle_sale(
            ctx.s, loan, settled_on=iso_date(form, "settled_on", "Settled on"),
            received_cents=need_money(form, "received", "Amount received"), actor=ctx.user.email))
    post_route("/loans/{loan_id}/funding/settle", "leads.write", settle)

    # -- warehouse lines --------------------------------------------------------------
    def warehouse_page(ctx: Ctx, request: Request, error: str = "", status: int = 200):
        today = utcnow().date()
        msg = MESSAGES.get(request.query_params.get("msg", ""))
        body = f'<p class="ok" role="status">{e(msg)}</p>' if msg and not error else ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link("/admin/loans", "All loan files")
        rows = []
        for line in lines(ctx):
            used = pod.outstanding(ctx.s, line.id)
            rows.append([line.name, dollars(line.limit_cents), dollars(used), dollars(pod.available(ctx.s, line)),
                         f"{round(100 * used / line.limit_cents, 1)}%" if line.limit_cents else "n/a",
                         f"{line.dwell_limit_days} days", f"{line.advance_rate_pct}%", f"{line.rate_pct}%",
                         "Active" if line.active else "Inactive"])
        body += "<h2>Lines</h2>" + str(table(["Line", "Limit", "Outstanding", "Available", "Used", "Dwell limit",
                                              "Advance rate", "Interest rate", "Status"], rows))
        open_rows, over = [], []
        advances = ctx.s.scalars(select(Advance).where(Advance.company_id == ctx.user.company_id,
                                                       Advance.paid_off_on.is_(None)).order_by(Advance.advanced_on))
        for a in advances:
            line = ctx.s.get(WarehouseLine, a.line_id)
            days = (today - a.advanced_on).days
            flag = days > line.dwell_limit_days
            over.append(flag)
            loan_cell = Raw(f'<a href="/admin/loans/{a.loan_file_id}/funding">Loan file {a.loan_file_id}</a>')
            open_rows.append([loan_cell, line.name, dollars(a.amount_cents), day(a.advanced_on), f"{days} days",
                              f"{line.dwell_limit_days} days",
                              Raw('<strong class="warn">PAST DWELL LIMIT</strong>') if flag else "Within limit"])
        body += "<h2>Open advances</h2>" + str(table(
            ["Loan", "Line", "Advance", "Advanced on", "Days on line", "Dwell limit", ""], open_rows,
            row_class=lambda i: "over" if over[i] else ""))
        if ctx.can("settings.write"):
            body += ("<h2>Add a warehouse line</h2>"
                     '<form class="box" method="post" action="/admin/warehouse/line">' + str(ctx.csrf())
                     + '<label>Name<input name="name" maxlength="120" required></label>'
                     '<label>Limit<input name="limit" maxlength="24" inputmode="decimal" autocomplete="off" required></label>'
                     '<label>Advance rate (% of the loan the bank advances)<input name="advance_rate_pct" maxlength="12" '
                     'inputmode="decimal" autocomplete="off" required></label>'
                     '<label>Interest rate (% a year)<input name="rate_pct" maxlength="12" inputmode="decimal" '
                     'autocomplete="off" required></label>'
                     '<label>Dwell limit (days)<input name="dwell_limit_days" maxlength="3" inputmode="numeric" '
                     'autocomplete="off" required></label><button>Add line</button></form>')
        return shell("Warehouse lines", body, ctx, "Loans", status)
    get_route("/warehouse", "leads.read", warehouse_page)

    def add_line(ctx: Ctx, request: Request, form: dict):
        try:
            days = to_id(form.get("dwell_limit_days", "").strip())
            if days is None:
                raise ValueError("Dwell limit must be a whole number of days.")
            pod.add_line(ctx.s, ctx.user.company_id, name=text_field(form, "name", "Name", 120, required=True),
                         limit=need_money(form, "limit", "Limit"),
                         advance_rate_pct=decimal_field(form, "advance_rate_pct", "Advance rate", "0.001", "100"),
                         rate_pct=decimal_field(form, "rate_pct", "Interest rate", "0", "100"),
                         dwell_limit_days=days, actor=ctx.user.email)
        except ValueError as exc:
            ctx.s.rollback()
            return warehouse_page(ctx, request, str(exc), 400)
        ctx.s.commit()
        return redirect("/admin/warehouse?msg=line")
    post_route("/warehouse/line", "settings.write", add_line)

    return router
