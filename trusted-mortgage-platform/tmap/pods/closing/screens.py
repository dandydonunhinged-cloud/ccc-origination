"""Staff screens for closing: status, the checklist, wire verification, scheduling, closing, cancelling and recording.

Built like the submission screens (same session handling, CSRF, headers and escaping):
- Reading needs `leads.read`; every change needs `leads.write` (owner and processor, not viewer).
- A loan file of another company is answered as "not found".
- Pod errors (ValueError) are shown on the page with a 400, never as a server error.
- Wire details: only the last four digits of the account are ever shown. The routing and account numbers are
  password-type inputs, are never written back into a page, and are removed from any error text.
"""
from __future__ import annotations

import hmac
from datetime import date
from typing import Callable
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from starlette.concurrency import run_in_threadpool

from tmap.kernel import bus
from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import (MAX_BODY, Ctx, Raw, _first, back_link, e, redirect, shell, stamp, table, to_id)
from tmap.pods.closing.pod import LOCATIONS, Closing, ClosingItem
from tmap.pods.intake.pod import LoanFile
from tmap.pods.intake.screens import _TAX_ID_LIKE, choice_field, dollars, money_field, text_field

MESSAGES = {"updated": "Closing details saved.", "scheduled": "Closing scheduled.", "closed": "Loan marked closed.",
            "cancelled": "Closing cancelled.", "recorded": "Recording saved.", "done": "Item marked done.",
            "waived": "Item waived.", "wire": "Wire instructions recorded as verified.",
            "wire_change": "Changed instructions reported. The earlier verification no longer counts."}
STATUS_LABELS = {"preparing": "Preparing", "scheduled": "Scheduled", "closed": "Closed", "cancelled": "Cancelled"}
LOCATION_LABELS = {"title_office": "Title company office", "attorney_office": "Attorney's office",
                   "lender_office": "Lender's office", "mobile": "Mobile closing", "remote": "Remote"}
ITEM_LABELS = {"open": "Open", "done": "Done", "waived": "Waived"}
AGENT_FIELDS = (("company", "Company"), ("contact", "Contact"), ("email", "Email"), ("phone", "Phone"),
                ("file_no", "File number"))
WIRE_WARNING = "DO NOT SEND — details differ from the verified instructions"


def iso_date(form: dict, key: str, label: str) -> date:
    value = form.get(key, "").strip()
    if not value:
        raise ValueError(f"{label} is required.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{label} must be a real date.") from None


def clean(text: str, form: dict) -> str:
    """Removes anything submitted as wire details, and anything shaped like a long number, from text to show."""
    for key in ("routing", "account"):
        raw = form.get(key, "").strip()
        if len(raw) >= 4:
            text = text.replace(raw, "[hidden]")
    return _TAX_ID_LIKE.sub("[hidden]", text)


def build_closing_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, pod = registry.get("access"), registry.get("closing")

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

    # -- the page ---------------------------------------------------------------------
    def day(value) -> str:
        return f"{value:%a %b %d, %Y}" if value else "none"

    def facts_section(ctx: Ctx, c: Closing) -> str:
        agent = c.settlement_agent or {}
        agent_text = ", ".join(str(agent[k]) for k, _ in AGENT_FIELDS if agent.get(k)) or "none"
        rows = (("Status", STATUS_LABELS.get(c.status, c.status)), ("Scheduled day", day(c.scheduled_for)),
                ("Location", LOCATION_LABELS.get(c.location, c.location or "none")),
                ("Cash to close", dollars(c.cash_to_close_cents) or "not set"),
                ("Settlement agent", agent_text), ("Flood zone", "Yes" if c.flood_zone else "No"),
                ("Lender", lender_name(ctx, c.lender_id) if c.lender_id else "none"),
                ("Cleared to close", stamp(c.ctc_at) or "no"), ("Closed on", day(c.closed_on)),
                ("Right to cancel ends", day(c.rescission_ends)),
                ("Recorded on", day(c.recorded_on)), ("Instrument number", c.instrument_number or "none"),
                ("Note", c.note or "none"))
        return "<h2>Status</h2><dl class=\"facts\">" + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in rows) + "</dl>"

    def item_actions(ctx: Ctx, loan: LoanFile, c: Closing, item: ClosingItem, can_write: bool) -> Raw:
        if item.status != "open" or not can_write or c.status not in ("preparing", "scheduled"):
            return Raw("")
        if item.code == "wire_verified":
            return Raw('<span class="hint">Record the wire verification below.</span>')
        return Raw(f'<form class="inline" method="post" action="/admin/loans/{loan.id}/closing/item">{ctx.csrf()}'
                   f'<input type="hidden" name="item_id" value="{item.id}">'
                   f'<input name="note" maxlength="500" placeholder="Note (needed to waive)" '
                   f'aria-label="Note for {e(item.label)}">'
                   '<button name="status" value="done">Done</button> '
                   '<button name="status" value="waived">Waive</button></form>')

    def checklist_section(ctx: Ctx, loan: LoanFile, c: Closing, can_write: bool) -> str:
        items = pod.items(ctx.s, loan.id)
        rows = [[i.label, i.reason, ITEM_LABELS.get(i.status, i.status), i.by or "", stamp(i.at), i.note or "",
                 item_actions(ctx, loan, c, i, can_write)] for i in items]
        return "<h2>Checklist</h2>" + str(table(["Item", "Why it applies", "Status", "By", "When", "Note", ""], rows))

    def wire_section(ctx: Ctx, loan: LoanFile, c: Closing, can_write: bool, result: str = "") -> str:
        base = f"/admin/loans/{loan.id}/closing"
        out = "<h2>Wire instructions</h2>"
        if c.wire_fingerprint:
            out += ('<dl class="facts">' + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in (
                ("Account ending", c.wire_last4), ("Verified by", c.wire_verified_by),
                ("How", c.wire_verified_how), ("Verified", stamp(c.wire_verified_at)))) + "</dl>")
        else:
            out += '<p class="hint">No wire instructions are verified.</p>'
        out += result
        if not can_write or c.status not in ("preparing", "scheduled"):
            return out
        out += ("<h3>Record verified instructions</h3>"
                f'<form class="box" method="post" action="{base}/wire">{ctx.csrf()}'
                '<label>Routing number<input type="password" name="routing" maxlength="9" inputmode="numeric" '
                'autocomplete="off" required></label>'
                '<label>Account number<input type="password" name="account" maxlength="17" inputmode="numeric" '
                'autocomplete="off" required></label>'
                '<label>Verified by<input name="verified_by" maxlength="320" required></label>'
                '<label>How it was verified (who was called, at which number, where that number came from)'
                '<textarea name="how" required maxlength="300" rows="2"></textarea></label>'
                "<button>Record wire verification</button></form>"
                "<h3>Check these details</h3>"
                f'<form class="box" method="post" action="{base}/wire/check">{ctx.csrf()}'
                '<p class="hint">Check any instructions you are about to use against the verified ones.</p>'
                '<label>Routing number<input type="password" name="routing" maxlength="9" inputmode="numeric" '
                'autocomplete="off" required></label>'
                '<label>Account number<input type="password" name="account" maxlength="17" inputmode="numeric" '
                'autocomplete="off" required></label>'
                "<button>Check these details</button></form>"
                "<h3>Report changed instructions</h3>"
                f'<form class="box" method="post" action="{base}/wire/change">{ctx.csrf()}'
                '<label>What arrived, and from whom<textarea name="note" required maxlength="400" rows="2">'
                "</textarea></label><button>Report changed instructions</button></form>")
        return out

    def forms_section(ctx: Ctx, loan: LoanFile, c: Closing) -> str:
        base = f"/admin/loans/{loan.id}/closing"
        agent = c.settlement_agent or {}
        agent_inputs = "".join(
            f'<label>{e(label)}<input name="agent_{k}" maxlength="200" value="{e(agent.get(k, ""))}"></label>'
            for k, label in AGENT_FIELDS)
        cash = f"{c.cash_to_close_cents // 100}.{c.cash_to_close_cents % 100:02d}" if c.cash_to_close_cents is not None else ""
        out = ""
        if c.status in ("preparing", "scheduled"):
            out += ("<h2>Update details</h2>"
                    f'<form class="box" method="post" action="{base}/update">{ctx.csrf()}{agent_inputs}'
                    f'<label><input type="checkbox" name="flood_zone" value="1"{" checked" if c.flood_zone else ""}> '
                    "The property is in a flood zone</label>"
                    f'<label>Cash to close<input name="cash_to_close" maxlength="24" inputmode="decimal" '
                    f'autocomplete="off" value="{e(cash)}"></label>'
                    f'<label>Note<textarea name="note" maxlength="500" rows="2">{e(c.note or "")}</textarea></label>'
                    "<button>Save details</button></form>")
            loc_opts = "".join(f'<option value="{k}"{" selected" if k == c.location else ""}>{e(LOCATION_LABELS[k])}'
                               "</option>" for k in LOCATIONS)
            out += ("<h2>Schedule the closing</h2>"
                    f'<form class="box" method="post" action="{base}/schedule">{ctx.csrf()}'
                    f'<label>Day<input type="date" name="day" required></label>'
                    f'<label>Location<select name="location" required>{loc_opts}</select></label>'
                    "<button>Schedule</button></form>")
        if c.status == "scheduled":
            out += ("<h2>Mark the loan closed</h2>"
                    f'<form class="box" method="post" action="{base}/close">{ctx.csrf()}'
                    '<p class="hint">Every checklist item must be done or waived.</p>'
                    '<label>Closed on<input type="date" name="closed_on" required></label>'
                    "<button>Mark closed</button></form>")
        if c.status in ("preparing", "scheduled"):
            out += ("<h2>Cancel the closing</h2>"
                    f'<form class="box" method="post" action="{base}/cancel">{ctx.csrf()}'
                    '<label>Why is it cancelled?<textarea name="reason" required maxlength="500" rows="2">'
                    "</textarea></label><button>Cancel closing</button></form>")
        if c.status == "closed":
            out += ("<h2>Record the recording</h2>"
                    f'<form class="box" method="post" action="{base}/recording">{ctx.csrf()}'
                    '<label>Recorded on<input type="date" name="recorded_on" required></label>'
                    '<label>County instrument number<input name="instrument_number" maxlength="60" required '
                    'autocomplete="off"></label><button>Save recording</button></form>')
        return out

    def closing_page(ctx: Ctx, request: Request, loan: LoanFile, error: str = "", status: int = 200,
                     wire_result: str = ""):
        can_write = ctx.can("leads.write")
        msg = MESSAGES.get(request.query_params.get("msg", ""))
        body = f'<p class="ok" role="status">{e(msg)}</p>' if msg and not error else ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link(f"/admin/loans/{loan.id}", f"Loan file {loan.id}")
        if loan.section == "consumer":
            body += f'<p><a href="/admin/loans/{loan.id}/disclosures">Disclosures for this file</a></p>'
        c = pod.get(ctx.s, loan.id)
        if c is None:
            body += "<p>This loan is not clear to close yet, so there is no closing to work on.</p>"
            return shell(f"Closing for loan file {loan.id}", body, ctx, "Loans", status)
        body += facts_section(ctx, c) + checklist_section(ctx, loan, c, can_write)
        body += wire_section(ctx, loan, c, can_write, wire_result)
        if can_write:
            body += forms_section(ctx, loan, c)
        return shell(f"Closing for loan file {loan.id}", body, ctx, "Loans", status)

    def page_for(ctx: Ctx, request: Request):
        loan = find_loan(ctx, request.path_params["loan_id"])
        return not_found(ctx) if loan is None else closing_page(ctx, request, loan)
    get_route("/loans/{loan_id}/closing", "leads.read", page_for)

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
            return closing_page(ctx, request, ctx.s.get(LoanFile, loan_id), clean(str(exc), form), 400)
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"/admin/loans/{loan_id}/closing?msg={message}")

    def update(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            agent = {k: text_field(form, f"agent_{k}", label, 200) or "" for k, label in AGENT_FIELDS}
            pod.update(ctx.s, loan, actor=ctx.user.email, settlement_agent=agent, flood_zone=bool(form.get("flood_zone")),
                       cash_to_close=money_field(form, "cash_to_close", "Cash to close"),
                       note=text_field(form, "note", "Note", 500) or "")
        return change(ctx, request, form, "updated", action)
    post_route("/loans/{loan_id}/closing/update", "leads.write", update)

    def schedule(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            pod.schedule(ctx.s, loan, day=iso_date(form, "day", "Day"), actor=ctx.user.email,
                         location=choice_field(form, "location", "Location", LOCATIONS, required=True))
        return change(ctx, request, form, "scheduled", action)
    post_route("/loans/{loan_id}/closing/schedule", "leads.write", schedule)

    def close(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "closed", lambda loan: pod.close(
            ctx.s, loan, closed_on=iso_date(form, "closed_on", "Closed on"), actor=ctx.user.email))
    post_route("/loans/{loan_id}/closing/close", "leads.write", close)

    def cancel(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "cancelled", lambda loan: pod.cancel(
            ctx.s, loan, actor=ctx.user.email, reason=text_field(form, "reason", "Reason", 500, required=True)))
    post_route("/loans/{loan_id}/closing/cancel", "leads.write", cancel)

    def recording(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "recorded", lambda loan: pod.record_recording(
            ctx.s, loan, recorded_on=iso_date(form, "recorded_on", "Recorded on"), actor=ctx.user.email,
            instrument_number=text_field(form, "instrument_number", "Instrument number", 60, required=True)))
    post_route("/loans/{loan_id}/closing/recording", "leads.write", recording)

    def item(ctx: Ctx, request: Request, form: dict):
        status = form.get("status", "")

        def action(loan):
            choice_field(form, "status", "Status", ("done", "waived"), required=True)
            item_id = to_id(form.get("item_id", ""))
            row = ctx.s.get(ClosingItem, item_id) if item_id is not None else None
            if row is None or row.loan_file_id != loan.id:
                raise ValueError("There is no such checklist item. Reload the page.")
            pod.mark(ctx.s, row, status=status, actor=ctx.user.email, note=text_field(form, "note", "Note", 500) or "")
        return change(ctx, request, form, status if status in ("done", "waived") else "done", action)
    post_route("/loans/{loan_id}/closing/item", "leads.write", item)

    def wire(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            pod.record_wire(ctx.s, loan, routing=form.get("routing", ""), account=form.get("account", ""),
                            verified_by=text_field(form, "verified_by", "Verified by", 320, required=True),
                            how=form.get("how", ""), actor=ctx.user.email)
        return change(ctx, request, form, "wire", action)
    post_route("/loans/{loan_id}/closing/wire", "leads.write", wire)

    def wire_change(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "wire_change", lambda loan: pod.report_wire_change(
            ctx.s, loan, actor=ctx.user.email, note=text_field(form, "note", "Note", 400, required=True)))
    post_route("/loans/{loan_id}/closing/wire/change", "leads.write", wire_change)

    def wire_check(ctx: Ctx, request: Request, form: dict):
        loan = find_loan(ctx, request.path_params["loan_id"])
        if loan is None:
            return not_found(ctx)
        c = pod.get(ctx.s, loan.id)
        routing, account = form.get("routing", "").strip(), form.get("account", "").strip()
        if not routing or not account:
            return closing_page(ctx, request, loan, "Enter both the routing and the account number to check.", 400)
        if c is None or not c.wire_fingerprint:
            result = '<p class="err" role="alert">No wire instructions are verified yet, so there is nothing to match.</p>'
        elif pod.check_wire(ctx.s, loan, routing=routing, account=account):
            result = '<p class="ok" role="status"><strong>MATCH</strong>: these are the verified instructions.</p>'
        else:
            result = f'<p class="err" role="alert"><strong>{e(WIRE_WARNING)}</strong></p>'
        return closing_page(ctx, request, loan, wire_result=result)
    post_route("/loans/{loan_id}/closing/wire/check", "leads.write", wire_check)

    return router
