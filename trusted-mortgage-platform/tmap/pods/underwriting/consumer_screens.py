"""Staff screens for consumer underwriting: the consumer view of the underwriting page, the consumer profile
form, and the loan-limit table.

Built like the investor underwriting screens (same session handling, CSRF, headers and escaping):
- The consumer view is drawn by the investor page handler (`build_consumer_view`) so the URL is the same;
  the mark, resolve and lender-condition forms post to the same routes the investor view uses.
- Reading needs `leads.read`; changing the profile needs `leads.write`; the limits table needs
  `settings.write` (owner only), for reading as well as recording.
- A loan file of another company is answered as "not found".
- Pod error text goes through `scrub()` before it is shown. Findings, conditions and profile values are
  escaped. Tax ids and dates of birth are never shown here.
"""
from __future__ import annotations

import hmac
import re
from datetime import date
from typing import Callable
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from tmap.kernel import bus
from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import (MAX_BODY, Ctx, Raw, _first, back_link, button_form, e, redirect, shell,
                                      stamp, table, to_id)
from tmap.pods.intake.pod import LoanFile
from tmap.pods.intake.screens import dollars, int_field, money_field, options, scrub, text_field, choice_field
from tmap.pods.underwriting.consumer import LIMIT_PROGRAMS, PROFILE_MONEY, ProgramLimit
from tmap.pods.underwriting.consumer_rules import DEROG_KINDS
from tmap.pods.underwriting.screens import (DECISIONS, MESSAGES as INVESTOR_MESSAGES, SEVERITY_LABELS,
                                            conditions_section, findings_section, lender_condition_form)
from tmap.pods.underwriting.pod import SEVERITY

MESSAGES = {**INVESTOR_MESSAGES, "profile": "Details saved. Underwriting was run again.",
            "limit": "Loan limit recorded. Open consumer files were checked again."}
MAX_DEROG_ROWS = 5
MONEY_LABELS = {"monthly_debts": "Monthly debts", "alimony_child_support": "Alimony and child support, monthly",
                "second_lien": "Second lien amount (0 if none)", "second_lien_payment": "Second lien payment, monthly (0 if none)",
                "mi_monthly": "Mortgage insurance, monthly", "closing_costs": "Closing costs estimate",
                "gift_funds": "Gift funds", "monthly_tax_withholding": "Monthly tax withholding (VA)"}
CHECKBOXES = (("va_exempt", "VA funding fee exempt"), ("va_subsequent_use", "VA subsequent use of the benefit"),
              ("employment_verified", "Employment verified (VOE recorded)"))
STATE = re.compile(r"[A-Za-z]{2}")


def _plain(cents: int | None) -> str:
    return "" if cents is None else f"{cents // 100}.{cents % 100:02d}"


def parse_profile(form: dict) -> dict:
    """Form fields for `set_profile`. Every failure is a ValueError whose message never repeats the input."""
    out: dict = {}
    for key in PROFILE_MONEY:
        out[key] = money_field(form, key, MONEY_LABELS[key])
    out["household_size"] = int_field(form, "household_size", "Household size", 1, 30)
    out["square_feet"] = int_field(form, "square_feet", "Square feet", 100, 100000)
    out["county"] = text_field(form, "county", "County", 80)
    for key, _ in CHECKBOXES:
        out[key] = form.get(key) == "1"
    ftb = choice_field(form, "first_time_buyer", "First-time buyer", ("yes", "no"))
    out["first_time_buyer"] = None if ftb is None else ftb == "yes"
    events = []
    for i in range(MAX_DEROG_ROWS):
        kind = choice_field(form, f"derog_kind_{i}", "Credit event", DEROG_KINDS)
        when = form.get(f"derog_date_{i}", "").strip()
        if kind is None and not when:
            continue
        if kind is None or not when:
            raise ValueError("A credit event needs both a kind and a completion date.")
        try:
            when = date.fromisoformat(when).isoformat()
        except ValueError:
            raise ValueError("A credit event date must be a real date (year, month, day).") from None
        events.append({"kind": kind, "completed_on": when, "extenuating": form.get(f"derog_ext_{i}") == "1"})
    out["derogatory_events"] = events
    return out


def build_consumer_view(registry) -> Callable:
    """The consumer half of the underwriting page. Called by the investor page handler for consumer files."""
    uw = registry.get("underwriting_consumer")

    def lender_names(ctx: Ctx, run) -> tuple[str, str]:
        from tmap.pods.lenders.pod import Lender, Program
        lender = ctx.s.get(Lender, run.lender_id) if run.lender_id else None
        program = ctx.s.get(Program, run.program_id) if run.program_id else None
        if lender is not None and lender.company_id != ctx.user.company_id:
            lender = None
        return (lender.name if lender else "none", program.name if program else "none")

    def derog_rows(events: list[dict], can_write: bool) -> str:
        rows = ""
        kinds = lambda chosen: options(DEROG_KINDS, chosen, blank=True)  # noqa: E731
        for i in range(MAX_DEROG_ROWS):
            ev = events[i] if i < len(events) else {}
            rows += (f'<div class="inline"><label class="hint">Kind<select name="derog_kind_{i}">'
                     f'{kinds(ev.get("kind"))}</select></label>'
                     f'<label class="hint">Completed on<input type="date" name="derog_date_{i}" '
                     f'value="{e(ev.get("completed_on", ""))}"></label>'
                     f'<label class="hint"><input type="checkbox" name="derog_ext_{i}" value="1"'
                     f'{" checked" if ev.get("extenuating") else ""}> Extenuating circumstances</label></div>')
        return rows

    def profile_form(ctx: Ctx, loan: LoanFile, form: dict | None) -> str:
        prof = uw.profile(ctx.s, loan)
        if form is not None:
            val = lambda k: form.get(k, "")  # noqa: E731
            checked = lambda k: form.get(k) == "1"  # noqa: E731
            ftb = form.get("first_time_buyer", "")
            events = [{"kind": form.get(f"derog_kind_{i}", ""), "completed_on": form.get(f"derog_date_{i}", ""),
                       "extenuating": form.get(f"derog_ext_{i}") == "1"} for i in range(MAX_DEROG_ROWS)]
        else:
            def val(k):
                if prof is None:
                    return ""
                if k in PROFILE_MONEY:
                    return _plain(getattr(prof, f"{k}_cents"))
                v = getattr(prof, k)
                return "" if v is None else str(v)
            checked = lambda k: bool(prof is not None and getattr(prof, k))  # noqa: E731
            ftb = "" if prof is None or prof.first_time_buyer is None else ("yes" if prof.first_time_buyer else "no")
            events = list(prof.derogatory_events or []) if prof is not None else []
        money = "".join(f'<label>{e(MONEY_LABELS[k])}<input name="{k}" value="{e(val(k))}" maxlength="24" '
                        f'inputmode="decimal" autocomplete="off"></label>' for k in PROFILE_MONEY)
        boxes = "".join(f'<label><input type="checkbox" name="{k}" value="1"{" checked" if checked(k) else ""}> '
                        f'{e(label)}</label>' for k, label in CHECKBOXES)
        sel = "".join(f'<option value="{v}"{" selected" if v == ftb else ""}>{t}</option>'
                      for v, t in (("", "Not known"), ("yes", "Yes"), ("no", "No")))
        return (f'<h2>Consumer details</h2><p class="hint">Figures stated here count only until a document '
                f'confirms them. Saving runs underwriting again.</p>'
                f'<form class="box" method="post" action="/admin/loans/{loan.id}/underwriting/profile">{ctx.csrf()}'
                f'{money}<label>Household size<input name="household_size" value="{e(val("household_size"))}" '
                f'maxlength="9" inputmode="numeric"></label>'
                f'<label>County<input name="county" value="{e(val("county"))}" maxlength="80"></label>'
                f'<label>Square feet<input name="square_feet" value="{e(val("square_feet"))}" maxlength="9" '
                f'inputmode="numeric"></label>'
                f'<label>First-time buyer<select name="first_time_buyer">{sel}</select></label>{boxes}'
                f'<fieldset><legend>Credit events (bankruptcy, foreclosure, short sale, deed in lieu)</legend>'
                f'{derog_rows(events, True)}</fieldset><button>Save details</button></form>')

    def yes_section(ctx: Ctx, run) -> str:
        yes = [f for f in uw.findings(ctx.s, run.id) if f.key.startswith("yes:")]
        out = "<h2>What would get this to yes</h2>"
        if not yes:
            return out + '<p class="hint">Nothing to change: no shortfall has a fix to suggest.</p>'
        return out + "<ul>" + "".join(f"<li>{e(f.message)}</li>" for f in yes) + "</ul>"

    def view(ctx: Ctx, request: Request, loan: LoanFile, error: str = "", status: int = 200,
             form: dict | None = None):
        can_write = ctx.can("leads.write")
        run = uw.current_run(ctx.s, loan.id)
        msg = MESSAGES.get(request.query_params.get("msg", ""))
        body = f'<p class="ok" role="status">{e(msg)}</p>' if msg and not error else ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link(f"/admin/loans/{loan.id}", f"Loan file {loan.id}")
        if ctx.can("settings.write"):
            body += '<p><a href="/admin/underwriting/limits">Loan limits</a></p>'
        if run is None:
            body += '<p class="hint">Underwriting has not run on this file yet. It runs once the file is complete.</p>'
        else:
            label, meaning, colour = DECISIONS.get(run.decision, (run.decision, "", "#53616f"))
            lender, program = lender_names(ctx, run)
            body += (f'<div class="tile" style="border-left:.5rem solid {colour}" role="status">'
                     f'<span class="hint">Decision</span><b style="color:{colour}">{e(label)}</b>'
                     f'<p>{e(meaning)}</p></div>')
            body += ('<dl class="facts">' + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in (
                ("Loan type", loan.loan_type or "not set"), ("Lender", lender), ("Program", program),
                ("Ran", stamp(run.ran_at)), ("Why it ran", run.reason))) + "</dl>")
            body += f'<p><a href="/admin/loans/{loan.id}/underwriting/package">Lender package (printable)</a></p>'
            if can_write:
                body += button_form(ctx, f"/admin/loans/{loan.id}/underwriting/rerun", "Re-run underwriting")
            body += yes_section(ctx, run)
            body += findings_section(ctx, loan, uw, run, can_write, skip=lambda f: f.key.startswith("yes:"))
            body += conditions_section(ctx, loan, uw, can_write)
            if can_write:
                body += lender_condition_form(ctx, loan, uw.text)
        if can_write:
            body += profile_form(ctx, loan, form)
        return shell(f"Underwriting for loan file {loan.id}", body, ctx, "Loans", status)

    view.profile_form = profile_form
    return view


def build_consumer_underwriting_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, uw = registry.get("access"), registry.get("underwriting_consumer")
    view = build_consumer_view(registry)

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

    # -- the profile ------------------------------------------------------------------
    def save_profile(ctx: Ctx, request: Request, form: dict):
        raw_id = to_id(request.path_params["loan_id"])
        loan = ctx.s.get(LoanFile, raw_id) if raw_id is not None else None
        if loan is None or loan.company_id != ctx.user.company_id or loan.section != "consumer":
            return not_found(ctx)
        loan_id = loan.id
        if loan.status != "completed":
            return redirect(f"/admin/loans/{loan_id}/underwriting")  # the page explains why nothing can change
        try:
            uw.set_profile(ctx.s, loan, actor=ctx.user.email, **parse_profile(form))
        except ValueError as exc:
            ctx.s.rollback()
            return view(ctx, request, ctx.s.get(LoanFile, loan_id), scrub(str(exc), form), 400, form)
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"/admin/loans/{loan_id}/underwriting?msg=profile")
    post_route("/loans/{loan_id}/underwriting/profile", "leads.write", save_profile)

    # -- the limits -------------------------------------------------------------------
    def limits_page(ctx: Ctx, request: Request, error: str = "", status: int = 200, form: dict | None = None):
        form = form or {}
        msg = MESSAGES.get(request.query_params.get("msg", ""))
        body = f'<p class="ok" role="status">{e(msg)}</p>' if msg and not error else ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link("/admin", "Back to the dashboard")
        rows = ctx.s.scalars(select(ProgramLimit).where(ProgramLimit.company_id == ctx.user.company_id)
                             .order_by(ProgramLimit.year.desc(), ProgramLimit.program, ProgramLimit.state,
                                       ProgramLimit.county, ProgramLimit.units)).all()
        body += "<h2>Recorded limits</h2>" + str(table(
            ["Year", "Program", "State", "County", "Units", "Limit", "Source", "Recorded by", "Recorded"],
            [[r.year, r.program, r.state, r.county.title(), r.units, dollars(r.limit_cents), r.source,
              r.verified_by, stamp(r.verified_at)] for r in rows]))
        v = lambda k: e(form.get(k, ""))  # noqa: E731
        body += (f'<h2>Record a limit</h2><p class="hint">Copy the published FHFA or HUD figure and say where it '
                 f'came from. Recording the same year, program, county and units again replaces it. Open consumer '
                 f'files are checked again.</p>'
                 f'<form class="box" method="post" action="/admin/underwriting/limits">{ctx.csrf()}'
                 f'<label>Year<input name="year" value="{v("year") or date.today().year}" required maxlength="4" '
                 f'inputmode="numeric"></label>'
                 f'<label>Program<select name="program" required>{options(LIMIT_PROGRAMS, form.get("program"))}'
                 f'</select></label>'
                 f'<label>State<input name="state" value="{v("state")}" required maxlength="2"></label>'
                 f'<label>County<input name="county" value="{v("county")}" required maxlength="80"></label>'
                 f'<label>Units<select name="units" required>{options(("1", "2", "3", "4"), form.get("units"))}'
                 f'</select></label>'
                 f'<label>Limit<input name="limit" value="{v("limit")}" required maxlength="24" '
                 f'inputmode="decimal" autocomplete="off"></label>'
                 f'<label>Where it was published<input name="source" value="{v("source")}" required '
                 f'maxlength="300"></label><button>Record limit</button></form>')
        return shell("Loan limits", body, ctx, "Loans", status)
    get_route("/underwriting/limits", "settings.write", limits_page)

    def record_limit(ctx: Ctx, request: Request, form: dict):
        try:
            year = int_field(form, "year", "Year", 2000, 2100)
            if year is None:
                raise ValueError("Year is required.")
            state = text_field(form, "state", "State", 2, required=True)
            if not STATE.fullmatch(state):
                raise ValueError("State must be two letters.")
            amount = money_field(form, "limit", "Limit")
            if amount is None:
                raise ValueError("Limit is required.")
            uw.record_limit(ctx.s, company_id=ctx.user.company_id, year=year,
                            program=choice_field(form, "program", "Program", LIMIT_PROGRAMS, required=True),
                            state=state, county=text_field(form, "county", "County", 80, required=True),
                            units=int_field(form, "units", "Units", 1, 4) or 0, limit=amount,
                            source=text_field(form, "source", "Source", 300, required=True) or "",
                            actor=ctx.user.email)
        except ValueError as exc:
            ctx.s.rollback()
            return limits_page(ctx, request, scrub(str(exc), form), 400, form)
        ctx.s.commit()
        bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect("/admin/underwriting/limits?msg=limit")
    post_route("/underwriting/limits", "settings.write", record_limit)

    return router
