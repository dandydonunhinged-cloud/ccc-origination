"""Staff screens for investor underwriting: the decision, the lender choice, findings, conditions, lender
conditions, a re-run, and a printable lender package.

Built like the documents screens (same session handling, CSRF, headers and escaping), plus these rules:
- Reading needs `leads.read`; every change needs `leads.write` (owner and processor, not viewer).
- A loan file, finding or condition of another company is answered as "not found".
- Only business-purpose (investor and commercial) files that have been completed are underwritten here.
  Consumer files get a short notice and no actions; a file not yet completed gets a notice too.
- Error text from the pod goes through `scrub()` before it is shown. Findings and condition text are
  escaped; nothing here logs a value.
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
from tmap.pods.access.screens import (MAX_BODY, Ctx, Raw, _first, back_link, button_form, e, redirect, shell,
                                      stamp, table, to_id)
from tmap.pods.intake.pod import LoanFile
from tmap.pods.intake.screens import choice_field, dollars, scrub, text_field
from tmap.pods.underwriting.pod import OPEN, SECTIONS, SEVERITY, Condition, Finding, Target
from tmap.pods.underwriting.playbook_text import TEXT

SECTIONS_HANDLED = SECTIONS + ("consumer",)

MESSAGES = {
    "chosen": "Lender chosen. Underwriting was run against it.", "rerun": "Underwriting was run again.",
    "resolved": "Finding resolved.", "marked": "Condition updated.", "recorded": "Lender condition recorded.",
}
DECISIONS = {
    "ready": ("Ready", "Nothing blocks this file, nothing needed is unknown, every exception is resolved and "
                       "every submission condition is satisfied. The package can go to the lender.", "#1a7f37"),
    "conditions": ("Conditions", "The file can go forward, but a person still has to resolve one or more "
                                 "exceptions or satisfy conditions that must be met before submission.", "#9a6700"),
    "needs_info": ("Needs information", "Something the lender's guideline needs is missing or unknown. "
                                        "Collect it, then underwriting runs again.", "#9a6700"),
    "ineligible": ("Ineligible", "The file fails a rule of this lender program that cannot be worked around. "
                                 "Choose another lender program or change the deal.", "#b42318"),
}
SEVERITY_LABELS = {"blocker": "Blockers", "needs_info": "Needs information", "exception": "Exceptions",
                   "condition": "Conditions raised", "info": "For information"}
STATUS_CHOICES = ("satisfied", "cleared", "waived")
ORIGINS = {"predicted": "Predicted", "lender": "Lender", "staff": "Staff"}
PRINT_CSS = ("<style>@media print{header.top,nav,.noprint{display:none!important}body{background:#fff}"
             "main{max-width:none;padding:0}table{font-size:.8rem}}</style>")


def playbook_block(text: dict, code: str) -> Raw:
    t = text.get(code) or text["other"]
    out = f'<p><strong>What they want:</strong> {e(t["what_they_want"])}</p>'
    modes = t.get("borrower_failure_modes") or []
    if modes:
        out += "<p><strong>Common failures:</strong></p><ul>" + "".join(f"<li>{e(m)}</li>" for m in modes) + "</ul>"
    out += f'<p><strong>Response template:</strong></p><pre>{e(t["response_template"])}</pre>'
    if t.get("loe_template"):
        out += f'<p><strong>Letter of explanation template:</strong></p><pre>{e(t["loe_template"])}</pre>'
    out += f'<p><strong>Cleared when:</strong> {e(t["cleared_when"])}</p>'
    if t.get("sla_hours") is not None:
        out += f'<p class="hint">Expected turnaround: {e(t["sla_hours"])} hours.</p>'
    return Raw(out)


def findings_section(ctx: Ctx, loan: LoanFile, pod, run, can_write: bool, skip=lambda f: False) -> str:
    fs = [f for f in pod.findings(ctx.s, run.id) if not skip(f)]
    out = "<h2>Findings</h2>"
    if not fs:
        return out + '<p class="hint">No findings.</p>'
    for sev in SEVERITY:
        group = [f for f in fs if f.severity == sev]
        if not group:
            continue
        out += f"<h3>{e(SEVERITY_LABELS[sev])}</h3>"
        for f in group:
            out += (f'<div class="tile" style="margin:.5rem 0"><p><strong>{e(f.message)}</strong></p>'
                    f'<p class="hint">Source: {e(f.source)}</p>')
            if f.resolved_by:
                out += f'<p class="ok">Resolved by {e(f.resolved_by)}: {e(f.resolution)}</p>'
            elif sev in ("exception", "condition") and can_write:
                out += (f'<form class="box noprint" method="post" '
                        f'action="/admin/loans/{loan.id}/underwriting/findings/{f.id}/resolve">{ctx.csrf()}'
                        f'<label>How was this resolved?<textarea name="note" required maxlength="500" '
                        f'rows="2"></textarea></label><button>Resolve</button></form>')
            out += "</div>"
    return out

def prediction(c: Condition) -> str:
    if c.origin == "predicted":
        return "Predicted; the lender asked for it" if c.lender_asked else "Predicted"
    if c.missed:
        return "Missed: the lender asked and we did not predict it"
    return ""

def conditions_section(ctx: Ctx, loan: LoanFile, pod, can_write: bool) -> str:
    conds = [c for c in pod.conditions(ctx.s, loan.id) if c.status != "withdrawn"]
    out = "<h2>Conditions</h2>"
    if not conds:
        return out + '<p class="hint">No conditions.</p>'
    rows = []
    for c in conds:
        detail = (f'<details><summary>Playbook wording</summary>{playbook_block(pod.text, c.code)}</details>')
        if c.note:
            detail += f'<p class="hint">Note: {e(c.note)}</p>'
        if c.closed_by:
            detail += f'<p class="hint">Closed by {e(c.closed_by)} {e(stamp(c.closed_at))}</p>'
        actions = ""
        if can_write and c.status in OPEN:
            opts = "".join(f'<option value="{s}">{s}</option>' for s in STATUS_CHOICES)
            actions = (f'<form class="inline noprint" method="post" '
                       f'action="/admin/loans/{loan.id}/underwriting/conditions/{c.id}/mark">{ctx.csrf()}'
                       f'<label class="hint">Mark as<select name="status">{opts}</select></label>'
                       f'<label class="hint">Note, required<input name="note" required maxlength="500" '
                       f'autocomplete="off"></label><button class="act">Update</button></form>')
        rows.append([Raw(f"<strong>{e(c.title)}</strong>" + detail), c.reason, c.stage,
                     ORIGINS.get(c.origin, c.origin), prediction(c), c.status, Raw(actions)])
    return out + str(table(["Condition", "Why", "Stage", "Origin", "Prediction", "Status", "Action"], rows))



def lender_condition_form(ctx: Ctx, loan: LoanFile, text: dict = TEXT) -> str:
    opts = "".join(f'<option value="{e(code)}">{e(t["title"])}</option>' for code, t in text.items())
    return (f'<h2>Record a lender condition</h2><form class="box" method="post" '
            f'action="/admin/loans/{loan.id}/underwriting/lender-conditions">{ctx.csrf()}'
            f'<label>Type<select name="code" required>{opts}</select></label>'
            f'<label>What the lender asked for<textarea name="text" required maxlength="500" rows="2">'
            f'</textarea></label><button>Record lender condition</button></form>')


def build_underwriting_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, uw = registry.get("access"), registry.get("underwriting_investor")
    consumer = registry.get("underwriting_consumer")
    from tmap.pods.underwriting.consumer_screens import build_consumer_view
    consumer_view = build_consumer_view(registry)

    def pod_for(loan: LoanFile):
        return consumer if loan.section == "consumer" else uw
    pricing = registry.get("pricing")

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

    # -- names ------------------------------------------------------------------------
    def names(ctx: Ctx, lender_id: int | None, program_id: int | None) -> tuple[str, str]:
        from tmap.pods.lenders.pod import Lender, Program
        lender = ctx.s.get(Lender, lender_id) if lender_id else None
        program = ctx.s.get(Program, program_id) if program_id else None
        if lender is not None and lender.company_id != ctx.user.company_id:
            lender = None
        return (lender.name if lender else "none", program.name if program else "none")

    def blocked_page(ctx: Ctx, loan: LoanFile, text: str, title: str = "Underwriting"):
        body = back_link(f"/admin/loans/{loan.id}", f"Loan file {loan.id}") + f"<p>{e(text)}</p>"
        return shell(f"{title} for loan file {loan.id}", body, ctx, "Loans")

    def unavailable(loan: LoanFile) -> str:
        if loan.section not in SECTIONS_HANDLED:
            return "Underwriting does not apply to this kind of file. Nothing can be done here."
        if loan.status != "completed":
            return "This file has not been completed yet. Underwriting starts when the application is complete."
        return ""

    # -- the page ---------------------------------------------------------------------
    def lender_choice(ctx: Ctx, loan: LoanFile, run, can_write: bool) -> str:
        results = pricing.current_results(ctx.s, loan.id)
        target = ctx.s.get(Target, loan.id)
        out = "<h2>Lender choice</h2>"
        if not results:
            return out + '<p class="hint">There are no current prices for this file yet.</p>'
        rows = []
        for r in results:
            lender, program = names(ctx, r.lender_id, r.program_id)
            in_use = run is not None and run.program_id == r.program_id and run.lender_id == r.lender_id
            used = ""
            if in_use:
                used = ("In use, chosen by " + target.chosen_by) if target is not None and \
                    target.program_id == r.program_id else "In use (best current price, no one chose it)"
            action = ""
            pinned = target is not None and target.program_id == r.program_id
            if can_write and not pinned:
                action = Raw(button_form(ctx, f"/admin/loans/{loan.id}/underwriting/choose",
                                         "Underwrite against this",
                                         {"lender_id": str(r.lender_id), "program_id": str(r.program_id)}))
            rows.append([lender, program, r.outcome, f"{r.rate_pct}%" if r.rate_pct else "no rate",
                         dollars(r.monthly_payment_cents) or "no payment", used, action])
        out += str(table(["Lender", "Program", "Outcome", "Rate", "Monthly payment", "Use", ""], rows))
        if target is not None:
            out += f'<p class="hint">A person chose a lender on {e(stamp(target.chosen_at))} ({e(target.chosen_by)}).</p>'
        return out

    def underwriting_page(ctx: Ctx, request: Request, loan: LoanFile, error: str = "", status: int = 200):
        text = unavailable(loan)
        if text:
            return blocked_page(ctx, loan, text)
        if loan.section == "consumer":
            return consumer_view(ctx, request, loan, error, status)
        can_write = ctx.can("leads.write")
        run = uw.current_run(ctx.s, loan.id)
        msg = MESSAGES.get(request.query_params.get("msg", ""))
        body = f'<p class="ok" role="status">{e(msg)}</p>' if msg and not error else ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link(f"/admin/loans/{loan.id}", f"Loan file {loan.id}")
        if run is None:
            body += '<p class="hint">Underwriting has not run on this file yet. It runs once the file is priced.</p>'
            body += lender_choice(ctx, loan, None, can_write)
            return shell(f"Underwriting for loan file {loan.id}", body, ctx, "Loans", status)
        label, meaning, colour = DECISIONS.get(run.decision, (run.decision, "", "#53616f"))
        lender, program = names(ctx, run.lender_id, run.program_id)
        body += (f'<div class="tile" style="border-left:.5rem solid {colour}" role="status">'
                 f'<span class="hint">Decision</span><b style="color:{colour}">{e(label)}</b>'
                 f'<p>{e(meaning)}</p></div>')
        body += ('<dl class="facts">' + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in (
            ("Lender", lender), ("Program", program), ("Ran", stamp(run.ran_at)), ("Why it ran", run.reason)))
            + "</dl>")
        body += f'<p><a href="/admin/loans/{loan.id}/underwriting/package">Lender package (printable)</a></p>'
        if can_write:
            body += button_form(ctx, f"/admin/loans/{loan.id}/underwriting/rerun", "Re-run underwriting")
        body += lender_choice(ctx, loan, run, can_write)
        body += findings_section(ctx, loan, uw, run, can_write)
        body += conditions_section(ctx, loan, uw, can_write)
        if can_write:
            body += lender_condition_form(ctx, loan)
        return shell(f"Underwriting for loan file {loan.id}", body, ctx, "Loans", status)

    def page_for(ctx: Ctx, request: Request):
        loan = find_loan(ctx, request.path_params["loan_id"])
        return not_found(ctx) if loan is None else underwriting_page(ctx, request, loan)
    get_route("/loans/{loan_id}/underwriting", "leads.read", page_for)

    # -- the package ------------------------------------------------------------------
    def package_page(ctx: Ctx, request: Request):
        loan = find_loan(ctx, request.path_params["loan_id"])
        if loan is None:
            return not_found(ctx)
        text = unavailable(loan)
        if text:
            return blocked_page(ctx, loan, text, "Lender package")
        pkg = pod_for(loan).package(ctx.s, loan.id)
        body = PRINT_CSS + f'<p class="noprint"><a href="/admin/loans/{loan.id}/underwriting">Back to underwriting</a></p>'
        if pkg["decision"] is None:
            return shell(f"Lender package for loan file {loan.id}",
                         body + '<p class="hint">Underwriting has not run on this file yet.</p>', ctx, "Loans")
        label = DECISIONS.get(pkg["decision"], (pkg["decision"],))[0]
        lender, program = names(ctx, pkg["lender_id"], pkg["program_id"])
        body += '<dl class="facts">' + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in (
            ("Loan file", loan.id), ("Decision", label), ("Lender", lender), ("Program", program),
            ("Underwritten", pkg["ran_at"]))) + "</dl>"
        body += "<h2>Findings</h2>" + str(table(
            ["Severity", "Finding", "Source", "Resolution"],
            [[f["severity"], f["message"], f["source"], f["resolution"] or ""] for f in pkg["findings"]]))
        body += "<h2>Conditions</h2>" + str(table(
            ["Condition", "Why", "Stage", "Status", "What the lender wants"],
            [[c["title"], c["reason"], c["stage"], c["status"], c["what_they_want"]] for c in pkg["conditions"]]))
        return shell(f"Lender package for loan file {loan.id}", body, ctx, "Loans")
    get_route("/loans/{loan_id}/underwriting/package", "leads.read", package_page)

    # -- changes ----------------------------------------------------------------------
    def change(ctx: Ctx, request: Request, form: dict, message: str, action: Callable[[LoanFile], object]):
        loan = find_loan(ctx, request.path_params["loan_id"])
        if loan is None:
            return not_found(ctx)
        loan_id = loan.id
        if unavailable(loan):
            return underwriting_page(ctx, request, loan)  # the notice, with no actions
        try:
            action(loan)
        except LookupError as gone:
            return not_found(ctx, str(gone))
        except ValueError as exc:
            ctx.s.rollback()
            return underwriting_page(ctx, request, ctx.s.get(LoanFile, loan_id), scrub(str(exc), form), 400)
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"/admin/loans/{loan_id}/underwriting?msg={message}")

    def choose(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            lender_id, program_id = to_id(form.get("lender_id", "")), to_id(form.get("program_id", ""))
            offered = {(r.lender_id, r.program_id) for r in pricing.current_results(ctx.s, loan.id)}
            if (lender_id, program_id) not in offered:
                raise ValueError("Choose a lender program from the list of current prices.")
            pod_for(loan).choose(ctx.s, loan, lender_id=lender_id, program_id=program_id, actor=ctx.user.email)
        return change(ctx, request, form, "chosen", action)
    post_route("/loans/{loan_id}/underwriting/choose", "leads.write", choose)

    def rerun(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "rerun",
                      lambda loan: pod_for(loan).underwrite(ctx.s, loan, reason="re-run by staff", force=True))
    post_route("/loans/{loan_id}/underwriting/rerun", "leads.write", rerun)

    def resolve(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            fid = to_id(request.path_params["finding_id"])
            f = ctx.s.get(Finding, fid) if fid is not None else None
            if f is None or f.loan_file_id != loan.id:
                raise LookupError("finding")
            run = pod_for(loan).current_run(ctx.s, loan.id)
            if run is None or f.run_id != run.id:
                raise ValueError("That finding is from an earlier run. Reload the page.")
            if f.resolved_by:
                raise ValueError("This finding is already resolved.")
            pod_for(loan).resolve(ctx.s, f, actor=ctx.user.email, note=text_field(form, "note", "Note", 500, required=True))
        return change(ctx, request, form, "resolved", action)
    post_route("/loans/{loan_id}/underwriting/findings/{finding_id}/resolve", "leads.write", resolve)

    def mark(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            cid = to_id(request.path_params["condition_id"])
            c = ctx.s.get(Condition, cid) if cid is not None else None
            if c is None or c.loan_file_id != loan.id or c.company_id != ctx.user.company_id:
                raise LookupError("condition")
            if c.status not in OPEN:
                raise ValueError("This condition is already closed.")
            status = choice_field(form, "status", "Status", STATUS_CHOICES, required=True)
            pod_for(loan).mark(ctx.s, c, status=status, actor=ctx.user.email,
                    note=text_field(form, "note", "Note", 500, required=True))
        return change(ctx, request, form, "marked", action)
    post_route("/loans/{loan_id}/underwriting/conditions/{condition_id}/mark", "leads.write", mark)

    def record(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            code = choice_field(form, "code", "Type", pod_for(loan).text, required=True)
            text = text_field(form, "text", "Text", 500, required=True)
            run = pod_for(loan).current_run(ctx.s, loan.id)
            pod_for(loan).record_lender_condition(ctx.s, loan, code=code, text=text, actor=ctx.user.email,
                                       lender_id=run.lender_id if run else None)
        return change(ctx, request, form, "recorded", action)
    post_route("/loans/{loan_id}/underwriting/lender-conditions", "leads.write", record)

    return router
