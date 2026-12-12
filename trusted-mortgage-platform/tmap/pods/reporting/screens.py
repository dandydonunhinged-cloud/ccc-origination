"""Staff screens for HMDA reporting.

Built like the compensation screens (same session handling, CSRF, headers and escaping):
- Reading needs `leads.read`. Recording the action taken and the applicant's demographic answers need
  `leads.write` (owner and processor): they enter facts from the file or from the applicant.
- The CSV review file carries the demographic answers, so downloading it needs `settings.write` (owner only),
  and every download is written to the audit log.
- A loan file of another company is answered as "not found".
- Pod errors (ValueError) are shown on the page with a 400, never as a server error.

Privacy of the demographic answers (Regulation C keeps them apart from the credit decision):
- They are shown on no page at all. A recorded applicant shows only who recorded it and when, and the form always
  opens empty; recording again replaces the earlier answers.
- They travel only in the POST body. The redirect after saving carries a fixed `?msg=` word and nothing else.
- Error messages never repeat what was sent: codes are checked here first, so the pod's "unknown answer N" text
  cannot be reached, and a failed form is drawn empty.
- The only other place they leave the pod is the CSV, which is the owner-only download described above.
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
from tmap.kernel.models import audit
from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import (HEADERS, MAX_BODY, Ctx, Raw, _first, back_link, e, redirect, shell, stamp,
                                      table, to_id)
from tmap.pods.closing.screens import iso_date
from tmap.pods.intake.pod import LoanFile
from tmap.pods.intake.screens import choice_field, text_field
from tmap.pods.reporting.pod import (ACTIONS, APPLICANT_ROLES, DENIAL_REASONS, ETHNICITY, METHODS, RACE, SEX,
                                     Demographics, HmdaRecord)

MESSAGES = {"action": "Action taken recorded.", "demographics": "Answers recorded."}
STATUS_LABELS = {"pending_channel": "Waiting for the funding channel", "reportable": "Reportable",
                 "not_reportable": "Not reportable"}
CHOOSABLE_ACTIONS = {k: v for k, v in ACTIONS.items() if k not in (1, 6)}   # the pod refuses 1 and 6 here
ROLE_LABELS = {"borrower": "Applicant", "co_borrower": "Co-applicant"}
FIRST_YEAR, LAST_YEAR = 2000, 2100
CHECKBOX = 'style="width:auto;min-height:0"'
ROW = 'style="display:flex;gap:.5rem;align-items:center;font-weight:400"'


def sentence(text: str) -> str:
    return text[:1].upper() + text[1:] + ("" if text.endswith((".", "?", "!")) else ".")


def year_from(raw: str | None, default: int) -> int:
    value = (raw if raw is not None else str(default)).strip()
    if not (value.isascii() and value.isdigit() and FIRST_YEAR <= int(value) <= LAST_YEAR):
        raise ValueError(f"The year must be a four-digit year from {FIRST_YEAR} to {LAST_YEAR}.")
    return int(value)


def checked_codes(form: dict, prefix: str, allowed: dict) -> list[int]:
    """The codes ticked in a group of boxes named `<prefix><code>`. A code not on the list is refused without
    saying which one it was."""
    out = []
    for key in form:
        tail = key[len(prefix):] if key.startswith(prefix) else ""
        if tail.isascii() and tail.isdigit() and form[key]:
            if int(tail) not in allowed:
                raise ValueError("An answer sent is not on the list. Reload the page and try again.")
            out.append(int(tail))
    return sorted(set(out))


def build_reporting_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, pod, intake = registry.get("access"), registry.get("reporting"), registry.get("intake")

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

    def day(value) -> str:
        return f"{value:%a %b %d, %Y}" if value else "none"

    def action_label(code) -> str:
        return ACTIONS.get(code, "Not recorded yet") if code is not None else "Not recorded yet"

    # -- one loan ----------------------------------------------------------------------
    def summary(ctx: Ctx, loan: LoanFile, rec: HmdaRecord | None) -> str:
        if rec is None:
            return ("<h2>Record</h2><p>No HMDA record exists for this file yet. Recording the action taken "
                    "or an applicant's answers below creates it.</p>")
        reasons = ", ".join(DENIAL_REASONS.get(r, str(r)) for r in (rec.denial_reasons or [])) or "none"
        rows = [("Status", STATUS_LABELS.get(rec.status, rec.status)), ("Why", rec.reason or "not decided yet"),
                ("Application date", day(rec.application_date)), ("Action taken", action_label(rec.action)),
                ("Action date", day(rec.action_date)), ("Reasons for denial", reasons),
                ("Closed on", day(rec.closed_on)), ("Last changed", stamp(rec.updated_at))]
        out = ("<h2>Record</h2><dl class=\"facts\">"
               + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in rows) + "</dl>")
        gaps = pod.missing(ctx.s, loan)
        out += "<h2>Still missing</h2>"
        if rec.status != "reportable":
            out += '<p class="hint">Nothing is required until the file is reportable.</p>'
        elif gaps:
            out += ('<p class="err" role="alert">This record cannot go in the filing yet.</p><ul>'
                    + "".join(f"<li>{e(g)}</li>" for g in gaps) + "</ul>")
        else:
            out += '<p class="ok" role="status">Nothing is missing.</p>'
        return out

    def action_form(ctx: Ctx, loan: LoanFile, rec: HmdaRecord | None) -> str:
        if rec is not None and rec.action == 1:
            return '<h2>Action taken</h2><p class="hint">The loan was originated, so its action is settled.</p>'
        base = f"/admin/loans/{loan.id}/hmda"
        choices = "".join(f'<option value="{k}">{e(v)}</option>' for k, v in CHOOSABLE_ACTIONS.items())
        boxes = "".join(f'<label {ROW}><input type="checkbox" name="reason_{k}" value="1" {CHECKBOX}>{e(v)}</label>'
                        for k, v in DENIAL_REASONS.items())
        return ("<h2>Record the action taken</h2>"
                '<p class="hint">For a file that did not fund through us. A denial needs one to four reasons.</p>'
                f'<form class="box" method="post" action="{base}/action">{ctx.csrf()}'
                f'<label>Action taken<select name="action" required>{choices}</select></label>'
                f'<label>Action date<input type="date" name="action_date" value="{utcnow().date().isoformat()}" '
                'required></label>'
                f"<fieldset><legend>Reasons for denial (one to four)</legend>{boxes}</fieldset>"
                '<label>Describe the "Other" reason<input name="note" maxlength="200" autocomplete="off"></label>'
                '<label>Who made the credit decision<select name="company_decided" required>'
                '<option value="yes">The company made, or would have made, the decision</option>'
                '<option value="no">The lender made the decision and reports it</option></select></label>'
                "<button>Save action taken</button></form>")

    def group(prefix: str, legend: str, codes: dict) -> str:
        boxes = "".join(f'<label {ROW}><input type="checkbox" name="{prefix}_{k}" value="1" {CHECKBOX}>{e(v)}</label>'
                        for k, v in codes.items())
        return f"<fieldset><legend>{e(legend)}</legend>{boxes}</fieldset>"

    def demographics_forms(ctx: Ctx, loan: LoanFile) -> str:
        applicants = [p for p in intake.parties(ctx.s, loan) if p.role in APPLICANT_ROLES]
        out = ("<h2>Applicant demographics</h2>"
               '<p class="hint">Record what the applicant answered, including "not provided". These answers are '
               "never shown again after saving, never used in a decision, and appear only in the owner's CSV "
               "download. Saving again replaces the earlier answers.</p>")
        if not applicants:
            return out + "<p>This file has no applicant or co-applicant yet.</p>"
        have = {d.party_id: d for d in ctx.s.scalars(select(Demographics).where(Demographics.loan_file_id == loan.id))}
        for p in applicants:
            d = have.get(p.id)
            state = (f"Answers recorded {e(stamp(d.recorded_at))} by {e(d.recorded_by)}." if d
                     else "No answers recorded yet.")
            methods = "".join(f'<option value="{k}">{e(v)}</option>' for k, v in METHODS.items())
            sex = "".join(f'<label {ROW}><input type="radio" name="sex" value="{k}" {CHECKBOX}>{e(v)}</label>'
                          for k, v in SEX.items())
            out += (f"<h3>{e(ROLE_LABELS.get(p.role, p.role))}: {e(p.full_name)}</h3><p>{state}</p>"
                    f'<form class="box" method="post" action="/admin/loans/{loan.id}/hmda/demographics" '
                    f'autocomplete="off">{ctx.csrf()}<input type="hidden" name="party_id" value="{p.id}">'
                    + group("ethnicity", "Ethnicity (choose up to five)", ETHNICITY)
                    + '<label>Other Hispanic or Latino origin, if the applicant gave one'
                      '<input name="ethnicity_other" maxlength="100" autocomplete="off"></label>'
                    + group("race", "Race (choose up to five)", RACE)
                    + '<label>Other Asian or Pacific Islander race, if the applicant gave one'
                      '<input name="race_other" maxlength="100" autocomplete="off"></label>'
                    + f"<fieldset><legend>Sex</legend>{sex}</fieldset>"
                    + f'<label>How the ethnicity was collected<select name="method_ethnicity" required>{methods}'
                      "</select></label>"
                    + f'<label>How the race was collected<select name="method_race" required>{methods}</select>'
                      "</label>"
                    + f'<label>How the sex was collected<select name="method_sex" required>{methods}</select>'
                      "</label><button>Save answers</button></form>")
        return out

    def loan_page(ctx: Ctx, request: Request, loan: LoanFile, error: str = "", status: int = 200):
        msg = MESSAGES.get(request.query_params.get("msg", ""))
        body = f'<p class="ok" role="status">{e(msg)}</p>' if msg and not error else ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link(f"/admin/loans/{loan.id}", f"Loan file {loan.id}")
        body += back_link("/admin/hmda", "All HMDA records")
        rec = pod.get(ctx.s, loan.id)
        body += summary(ctx, loan, rec)
        if ctx.can("leads.write"):
            body += action_form(ctx, loan, rec) + demographics_forms(ctx, loan)
        return shell(f"HMDA for loan file {loan.id}", body, ctx, "Loans", status)

    def page_for(ctx: Ctx, request: Request):
        loan = find_loan(ctx, request.path_params["loan_id"])
        return not_found(ctx) if loan is None else loan_page(ctx, request, loan)
    get_route("/loans/{loan_id}/hmda", "leads.read", page_for)

    def change(ctx: Ctx, request: Request, message: str, action: Callable[[LoanFile], object]):
        loan = find_loan(ctx, request.path_params["loan_id"])
        if loan is None:
            return not_found(ctx)
        loan_id = loan.id
        try:
            action(loan)
        except ValueError as exc:
            ctx.s.rollback()
            return loan_page(ctx, request, ctx.s.get(LoanFile, loan_id), sentence(str(exc)), 400)
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"/admin/loans/{loan_id}/hmda?msg={message}")

    def record_action(ctx: Ctx, request: Request, form: dict):
        def action(loan: LoanFile):
            code = choice_field(form, "action", "Action taken", [str(k) for k in CHOOSABLE_ACTIONS], required=True)
            reasons = [k for k in DENIAL_REASONS if form.get(f"reason_{k}")]
            pod.record_action(ctx.s, loan, action=int(code), action_date=iso_date(form, "action_date", "Action date"),
                              actor=ctx.user.email, denial_reasons=reasons,
                              company_decided=choice_field(form, "company_decided", "Who made the decision",
                                                           ("yes", "no"), required=True) == "yes",
                              note=text_field(form, "note", "The other reason", 200) or "")
        return change(ctx, request, "action", action)
    post_route("/loans/{loan_id}/hmda/action", "leads.write", record_action)

    def record_demographics(ctx: Ctx, request: Request, form: dict):
        def action(loan: LoanFile):
            party_id = to_id(form.get("party_id", ""))
            if party_id is None:
                raise ValueError("Choose the applicant the answers are for.")
            methods = {k: choice_field(form, f"method_{k}", "How the answer was collected",
                                       [str(m) for m in METHODS], required=True)
                       for k in ("ethnicity", "race", "sex")}
            sex = form.get("sex", "").strip()
            if sex and not (sex.isascii() and sex.isdigit() and int(sex) in SEX):
                raise ValueError("An answer sent is not on the list. Reload the page and try again.")
            pod.record_demographics(
                ctx.s, loan, party_id=party_id, ethnicity=checked_codes(form, "ethnicity_", ETHNICITY),
                race=checked_codes(form, "race_", RACE), sex=[int(sex)] if sex else [],
                method_ethnicity=int(methods["ethnicity"]), method_race=int(methods["race"]),
                method_sex=int(methods["sex"]), actor=ctx.user.email,
                ethnicity_other=text_field(form, "ethnicity_other", "The other origin", 100) or "",
                race_other=text_field(form, "race_other", "The other race", 100) or "")
        return change(ctx, request, "demographics", action)
    post_route("/loans/{loan_id}/hmda/demographics", "leads.write", record_demographics)

    # -- the year's records ------------------------------------------------------------
    def year_page(ctx: Ctx, request: Request, error: str = "", status: int = 200, year: int | None = None):
        default = utcnow().year
        try:
            year = year_from(request.query_params.get("year"), default) if year is None else year
        except ValueError as exc:
            return year_page(ctx, request, str(exc), 400, default)
        rows_in = [r for r in ctx.s.scalars(select(HmdaRecord).where(HmdaRecord.company_id == ctx.user.company_id)
                                            .order_by(HmdaRecord.application_date.desc(), HmdaRecord.loan_file_id))
                   if r.application_date.year == year or (r.action_date and r.action_date.year == year)]
        rows, reportable, incomplete = [], 0, 0
        for r in rows_in:
            gaps = len(pod.missing(ctx.s, ctx.s.get(LoanFile, r.loan_file_id)))
            reportable += r.status == "reportable"
            incomplete += gaps > 0
            rows.append([Raw(f'<a href="/admin/loans/{r.loan_file_id}/hmda">Loan file {r.loan_file_id}</a>'),
                         day(r.application_date), STATUS_LABELS.get(r.status, r.status), action_label(r.action),
                         day(r.action_date), gaps if r.status == "reportable" else ""])
        body = f'<p class="err" role="alert">{e(error)}</p>' if error else ""
        body += back_link("/admin/loans", "All loan files")
        body += ('<form class="box" method="get" action="/admin/hmda">'
                 f'<label>Year<input name="year" inputmode="numeric" maxlength="4" value="{year}" required></label>'
                 "<button>Show year</button></form>")
        body += (f"<p>{len(rows_in)} record(s) for {year}: {reportable} reportable, "
                 f"{incomplete} with data still missing.</p>")
        body += str(table(["Loan", "Applied", "Status", "Action taken", "Action date", "Missing fields"], rows))
        if ctx.can("settings.write"):
            body += ("<h2>Review file</h2>"
                     '<p class="hint">Reportable records whose action date falls in the year, with the '
                     "applicants' answers. Each download is logged.</p>"
                     f'<form method="get" action="/admin/hmda/export"><input type="hidden" name="year" value="{year}">'
                     f'<button class="act">Download {year} as CSV</button></form>')
        return shell("HMDA records", body, ctx, "Loans", status)
    get_route("/hmda", "leads.read", lambda ctx, request: year_page(ctx, request))

    def download(ctx: Ctx, request: Request):
        try:
            year = year_from(request.query_params.get("year"), utcnow().year)
        except ValueError as exc:
            return year_page(ctx, request, str(exc), 400, utcnow().year)
        text = pod.export(ctx.s, ctx.user.company_id, year)
        audit(ctx.s, company_id=ctx.user.company_id, actor=ctx.user.email, entity="company",
              entity_id=ctx.user.company_id, action="hmda_export",
              after={"year": year, "records": max(text.count("\n") - 1, 0)})
        ctx.s.commit()
        return Response(text, media_type="text/csv; charset=utf-8",
                        headers={**HEADERS, "Content-Disposition": f'attachment; filename="hmda-{year}.csv"'})
    get_route("/hmda/export", "settings.write", download)

    return router
