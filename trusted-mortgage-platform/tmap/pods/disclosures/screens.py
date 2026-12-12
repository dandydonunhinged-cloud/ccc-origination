"""Staff screens for consumer disclosures: the closing clock, the disclosure history, recording a disclosure,
a changed circumstance or a Texas notice, the tolerance result and a date checker.

Built like the submission screens (same session handling, CSRF, headers and escaping):
- Reading needs `leads.read`; every change needs `leads.write` (owner and processor, not viewer).
- A loan file of another company is answered as "not found". Only consumer loans have disclosures; for any
  other file the page says so.
- Pod errors (ValueError) are shown on the page with a 400, never as a server error, after `scrub()`.
- The date checker is a read-only GET form (`?check=YYYY-MM-DD`).
"""
from __future__ import annotations

import hmac
from datetime import date
from typing import Callable
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from tmap.kernel import bus
from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import MAX_BODY, Ctx, _first, back_link, e, redirect, shell, table, to_id
from tmap.pods.disclosures import rules as R
from tmap.pods.disclosures.pod import ISSUERS, KINDS, ChangedCircumstance, TexasNotice
from tmap.pods.intake.pod import LoanFile, cents
from tmap.pods.intake.screens import choice_field, dollars, money_field, scrub, text_field

MESSAGES = {"disclosure": "Disclosure recorded.", "circumstance": "Changed circumstance recorded.",
            "texas": "Texas notice recorded."}
KIND_LABELS = {"le": "Loan Estimate", "revised_le": "Revised Loan Estimate", "cd": "Closing Disclosure",
               "revised_cd": "Revised Closing Disclosure"}
METHOD_LABELS = {"in_person": "In person", "email": "Email", "mail": "Mail", "portal": "Portal"}
BUCKET_LABELS = {"zero": "Zero tolerance", "ten_percent": "Ten percent", "none": "No limit"}
TX_KINDS = R.TX_FEE_CAP_EXCLUDED
FEE_ROWS = 5


def iso_date(form: dict, key: str, label: str, required: bool = True) -> date | None:
    value = form.get(key, "").strip()
    if not value:
        if required:
            raise ValueError(f"{label} is required.")
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{label} must be a real date.") from None


def build_disclosures_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, pod = registry.get("access"), registry.get("disclosures")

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

    # -- the page ---------------------------------------------------------------------
    def day(value) -> str:
        return f"{value:%a %b %d, %Y}" if value else ""

    def clock_section(ctx: Ctx, loan: LoanFile) -> str:
        c = pod.clock(ctx.s, loan)
        out = "<h2>When can it close?</h2>"
        if c.earliest is not None:
            out += f'<p class="ok"><strong>Earliest closing date: {e(day(c.earliest))}</strong></p>'
            if c.reasons:
                out += "<ul>" + "".join(f"<li>{e(r)}</li>" for r in c.reasons) + "</ul>"
        if c.blockers:
            out += ('<p class="err" role="alert">No closing date can be given yet:</p><ul>'
                    + "".join(f"<li>{e(b)}</li>" for b in c.blockers) + "</ul>")
        return out

    def check_section(ctx: Ctx, loan: LoanFile, request: Request) -> str:
        raw = request.query_params.get("check", "").strip()
        out = ("<h2>Check a closing date</h2>"
               f'<form class="box" method="get" action="/admin/loans/{loan.id}/disclosures">'
               f'<label>Date<input type="date" name="check" value="{e(raw)}" required></label>'
               '<button>Check this date</button></form>')
        if raw:
            try:
                target = date.fromisoformat(raw)
            except ValueError:
                return out + '<p class="err" role="alert">That is not a real date.</p>'
            problems = pod.can_close_on(ctx.s, loan, target)
            if problems:
                out += (f'<p class="err" role="alert">The loan may not close on {e(day(target))}:</p><ul>'
                        + "".join(f"<li>{e(p)}</li>" for p in problems) + "</ul>")
            else:
                out += f'<p class="ok" role="status">May close on this date ({e(day(target))}).</p>'
        return out

    def history_section(ctx: Ctx, loan: LoanFile) -> str:
        rows = [[KIND_LABELS.get(d.kind, d.kind),
                 (d.lender_name or "") if d.issued_by == "lender" else f"Company ({d.template_key} v{d.template_version})",
                 str(d.sent_on), METHOD_LABELS.get(d.method, d.method), str(d.received_on),
                 "Late" if d.late else "", "; ".join(d.new_wait_reasons or [])]
                for d in pod.history(ctx.s, loan.id)]
        return ("<h2>Disclosures given</h2>"
                + str(table(["Kind", "Issued by", "Sent on", "Method", "Received on", "Late", "New wait because"],
                            rows)))

    def circumstance_section(ctx: Ctx, loan: LoanFile) -> str:
        ccs = ctx.s.scalars(select(ChangedCircumstance).where(ChangedCircumstance.loan_file_id == loan.id)
                            .order_by(ChangedCircumstance.id)).all()
        if not ccs:
            return ""
        return "<h2>Changed circumstances</h2>" + str(table(
            ["Reason", "What changed", "Learned on", "Re-disclose by", "Answered"],
            [[R.CHANGED_CIRCUMSTANCES.get(x.reason, x.reason).split(" (")[0], x.detail, str(x.learned_on),
              str(x.redisclose_by), "Yes" if x.disclosure_id else "Not yet"] for x in ccs]))

    def findings_section(ctx: Ctx, loan: LoanFile) -> str:
        out = ""
        t = pod.tolerance(ctx.s, loan)
        if t is not None:
            out += "<h2>Fee tolerance</h2>"
            if t.cure:
                out += (f'<p class="err" role="alert">A refund of {e(dollars(t.cure))} is owed to the borrower '
                        "within 60 days of closing.</p><ul>" + "".join(f"<li>{e(x)}</li>" for x in t.lines) + "</ul>")
            else:
                out += '<p class="ok">Every fee is within its tolerance. No refund is owed.</p>'
        findings = pod.texas_findings(ctx.s, loan)
        if findings:
            out += ('<h2>Texas home equity findings</h2><ul class="err">'
                    + "".join(f"<li>{e(x)}</li>" for x in findings) + "</ul>")
        return out

    def texas_section(ctx: Ctx, loan: LoanFile, can_write: bool) -> str:
        out = "<h2>Texas home equity notice</h2>"
        n = ctx.s.get(TexasNotice, loan.id)
        out += (f"<p>Given on {e(day(n.given_on))} ({e(METHOD_LABELS.get(n.method, n.method))}), "
                f"recorded by {e(n.recorded_by)}.</p>" if n else
                '<p class="hint">Not recorded yet. It must be given at least 12 days before closing.</p>')
        if can_write:
            out += (f'<form class="box" method="post" action="/admin/loans/{loan.id}/disclosures/texas">{ctx.csrf()}'
                    f'<label>Given on<input type="date" name="given_on" required></label>'
                    f'<label>How<select name="method" required>{method_options()}</select></label>'
                    "<button>Record Texas notice</button></form>")
        return out

    def method_options() -> str:
        return "".join(f'<option value="{m}">{e(METHOD_LABELS[m])}</option>' for m in R.METHODS)

    def forms_section(ctx: Ctx, loan: LoanFile) -> str:
        base = f"/admin/loans/{loan.id}/disclosures"
        kinds = "".join(f'<option value="{k}">{e(KIND_LABELS[k])}</option>' for k in KINDS)
        issuers = "".join(f'<option value="{k}">{e("The lender" if k == "lender" else "The company")}</option>'
                          for k in ISSUERS)
        open_ccs = ctx.s.scalars(select(ChangedCircumstance).where(
            ChangedCircumstance.loan_file_id == loan.id, ChangedCircumstance.disclosure_id.is_(None))).all()
        cc_opts = '<option value="">None</option>' + "".join(
            f'<option value="{x.id}">{e(x.learned_on)}: {e(x.reason.replace("_", " "))}</option>' for x in open_ccs)
        buckets = "".join(f'<option value="{k}">{e(v)}</option>' for k, v in BUCKET_LABELS.items())
        tx_opts = '<option value=""></option>' + "".join(f'<option value="{k}">{e(k.replace("_", " "))}</option>'
                                                       for k in TX_KINDS)
        fee_rows = "".join(
            f'<tr><td><input name="fee_name_{i}" maxlength="120" aria-label="Fee {i + 1} name"></td>'
            f'<td><input name="fee_amount_{i}" maxlength="24" inputmode="decimal" aria-label="Fee {i + 1} amount"></td>'
            f'<td><select name="fee_bucket_{i}" aria-label="Fee {i + 1} tolerance">{buckets}</select></td>'
            f'<td><select name="fee_tx_{i}" aria-label="Fee {i + 1} kind">{tx_opts}</select></td></tr>'
            for i in range(FEE_ROWS))
        out = ("<h2>Record a disclosure</h2>"
               f'<form class="box" method="post" action="{base}/record">{ctx.csrf()}'
               f'<label>Kind<select name="kind" required>{kinds}</select></label>'
               f'<label>Given by<select name="issued_by" required>{issuers}</select></label>'
               '<label>Lender name (when the lender gave it)<input name="lender_name" maxlength="200"></label>'
               '<label>Approved wording key (when the company gave it)<input name="template_key" maxlength="60" '
               'autocomplete="off"></label>'
               '<label>Sent on<input type="date" name="sent_on" required></label>'
               f'<label>How it was sent<select name="method" required>{method_options()}</select></label>'
               '<label>Earlier receipt date, if proven<input type="date" name="acknowledged_on"></label>'
               '<label>Proof of receipt (e-sign record or signed acknowledgment)'
               '<input name="receipt_evidence" maxlength="300"></label>'
               f'<label>Answers changed circumstance<select name="changed_circumstance_id">{cc_opts}</select></label>'
               '<p class="hint">Figures on the disclosure:</p>'
               '<label>APR, percent<input name="apr" maxlength="8" inputmode="decimal" autocomplete="off"></label>'
               '<label>Rate, percent<input name="rate_pct" maxlength="8" inputmode="decimal" autocomplete="off"></label>'
               '<label>Product<input name="product" maxlength="60"></label>'
               '<label>Loan amount<input name="loan_amount" maxlength="24" inputmode="decimal" autocomplete="off"></label>'
               '<label><input type="checkbox" name="apr_irregular" value="1"> Irregular transaction (wider APR tolerance)</label>'
               '<label><input type="checkbox" name="prepayment_penalty" value="1"> Has a prepayment penalty</label>'
               '<p class="hint">Fees (leave unused rows empty):</p>'
               '<div class="wrap"><table><thead><tr><th scope="col">Fee</th><th scope="col">Amount</th>'
               '<th scope="col">Tolerance</th><th scope="col">Kind</th></tr></thead>'
               f"<tbody>{fee_rows}</tbody></table></div>"
               "<button>Record disclosure</button></form>")
        reasons = "".join(f'<option value="{k}">{e(v)}</option>' for k, v in R.CHANGED_CIRCUMSTANCES.items())
        out += ("<h2>Record a changed circumstance</h2>"
                f'<form class="box" method="post" action="{base}/circumstance">{ctx.csrf()}'
                f'<label>Reason<select name="reason" required>{reasons}</select></label>'
                '<label>What changed<textarea name="detail" required maxlength="500" rows="2"></textarea></label>'
                '<label>Learned on<input type="date" name="learned_on" required></label>'
                "<button>Record changed circumstance</button></form>")
        return out

    def disclosures_page(ctx: Ctx, request: Request, loan: LoanFile, error: str = "", status: int = 200):
        can_write = ctx.can("leads.write")
        msg = MESSAGES.get(request.query_params.get("msg", ""))
        body = f'<p class="ok" role="status">{e(msg)}</p>' if msg and not error else ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link(f"/admin/loans/{loan.id}", f"Loan file {loan.id}")
        if loan.section != "consumer":
            body += "<p>Disclosures apply to consumer loans.</p>"
            return shell(f"Disclosures for loan file {loan.id}", body, ctx, "Loans", status)
        body += f'<p><a href="/admin/loans/{loan.id}/closing">Closing for this file</a></p>'
        body += clock_section(ctx, loan)
        body += check_section(ctx, loan, request)
        body += history_section(ctx, loan) + circumstance_section(ctx, loan) + findings_section(ctx, loan)
        applies = pod.texas_applies(ctx.s, loan)
        if applies:
            body += texas_section(ctx, loan, can_write)
        if can_write:
            body += forms_section(ctx, loan)
        return shell(f"Disclosures for loan file {loan.id}", body, ctx, "Loans", status)

    def page_for(ctx: Ctx, request: Request):
        loan = find_loan(ctx, request.path_params["loan_id"])
        return not_found(ctx) if loan is None else disclosures_page(ctx, request, loan)
    get_route("/loans/{loan_id}/disclosures", "leads.read", page_for)

    # -- changes ----------------------------------------------------------------------
    def change(ctx: Ctx, request: Request, form: dict, message: str, action: Callable[[LoanFile], object]):
        loan = find_loan(ctx, request.path_params["loan_id"])
        if loan is None:
            return not_found(ctx)
        loan_id = loan.id
        try:
            if loan.section != "consumer":
                raise ValueError("Disclosures apply to consumer loans.")
            action(loan)
        except ValueError as exc:
            ctx.s.rollback()
            return disclosures_page(ctx, request, ctx.s.get(LoanFile, loan_id), scrub(str(exc), form), 400)
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"/admin/loans/{loan_id}/disclosures?msg={message}")

    def fees_from(form: dict) -> list[dict]:
        out = []
        for i in range(FEE_ROWS):
            name = text_field(form, f"fee_name_{i}", f"Fee {i + 1} name", 120)
            amount = money_field(form, f"fee_amount_{i}", f"Fee {i + 1} amount")
            if name is None and amount is None:
                continue
            if name is None or amount is None:
                raise ValueError(f"Fee {i + 1} needs both a name and an amount.")
            bucket = choice_field(form, f"fee_bucket_{i}", f"Fee {i + 1} tolerance", R.BUCKETS, required=True)
            fee = {"name": name, "amount_cents": cents(amount), "bucket": bucket}
            tx = choice_field(form, f"fee_tx_{i}", f"Fee {i + 1} kind", TX_KINDS)
            if tx:
                fee["tx_kind"] = tx
            out.append(fee)
        return out

    def record(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            kind = choice_field(form, "kind", "Kind", KINDS, required=True)
            issued_by = choice_field(form, "issued_by", "Given by", ISSUERS, required=True)
            method = choice_field(form, "method", "How it was sent", R.METHODS, required=True)
            sent_on = iso_date(form, "sent_on", "Sent on")
            acknowledged = iso_date(form, "acknowledged_on", "Earlier receipt date", required=False)
            cc_raw = text_field(form, "changed_circumstance_id", "Changed circumstance", 12)
            cc_id = to_id(cc_raw) if cc_raw else None
            if cc_raw and cc_id is None:
                raise ValueError("Changed circumstance is not one of the choices offered.")
            figures = {}
            for key, label in (("apr", "APR"), ("rate_pct", "Rate")):
                value = text_field(form, key, label, 8)
                if value:
                    figures[key] = value
            product = text_field(form, "product", "Product", 60)
            if product:
                figures["product"] = product
            amount = money_field(form, "loan_amount", "Loan amount")
            if amount:
                figures["loan_amount_cents"] = cents(amount)
            if form.get("apr_irregular"):
                figures["apr_irregular"] = True
            if form.get("prepayment_penalty"):
                figures["prepayment_penalty"] = True
            pod.record(ctx.s, loan, kind=kind, issued_by=issued_by, method=method, sent_on=sent_on,
                       actor=ctx.user.email, figures=figures, fees=fees_from(form),
                       lender_name=text_field(form, "lender_name", "Lender name", 200),
                       template_key=text_field(form, "template_key", "Wording key", 60),
                       acknowledged_on=acknowledged,
                       receipt_evidence=text_field(form, "receipt_evidence", "Proof of receipt", 300),
                       changed_circumstance_id=cc_id)
        return change(ctx, request, form, "disclosure", action)
    post_route("/loans/{loan_id}/disclosures/record", "leads.write", record)

    def circumstance(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            pod.record_changed_circumstance(
                ctx.s, loan, reason=choice_field(form, "reason", "Reason", R.CHANGED_CIRCUMSTANCES, required=True),
                detail=text_field(form, "detail", "What changed", 500, required=True),
                learned_on=iso_date(form, "learned_on", "Learned on"), actor=ctx.user.email)
        return change(ctx, request, form, "circumstance", action)
    post_route("/loans/{loan_id}/disclosures/circumstance", "leads.write", circumstance)

    def texas(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            if not pod.texas_applies(ctx.s, loan):
                raise ValueError("The Texas home equity notice does not apply to this loan.")
            pod.record_texas_notice(ctx.s, loan, given_on=iso_date(form, "given_on", "Given on"),
                                    method=choice_field(form, "method", "How", R.METHODS, required=True),
                                    actor=ctx.user.email)
        return change(ctx, request, form, "texas", action)
    post_route("/loans/{loan_id}/disclosures/texas", "leads.write", texas)

    return router
