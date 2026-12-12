"""Staff admin screens for loan files: server-rendered HTML on top of the intake pod.

Built exactly like the access screens (same layout, session handling, CSRF, headers and escaping),
plus these rules for identifiers:
- SSN, EIN and date of birth are accepted by the add-party form and handed straight to the pod. They are
  never drawn back: a party shows only "SSN/EIN ending 1234". Forms are not refilled after an error.
- Error text that comes from the pod is scrubbed of anything that looks like a tax id or a date before it
  is shown, and nothing here logs request data or puts a value in a redirect URL.
- Reading needs `leads.read`; every change needs `leads.write` (owner and processor, not viewer).
- A file that belongs to another company is answered as "not found".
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
from tmap.kernel.db import utcnow
from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import (MAX_BODY, Ctx, Raw, _first, back_link, button_form, e, redirect, shell,
                                      stamp, table, to_id)
from tmap.pods.intake.pod import BP_DRAFT_WORDING, BP_METHODS, FINISHED, MAX_CENTS, LOAN_TYPES, OCCUPANCY, PARTY_ROLES, PURPOSES, LoanFile, Party, Property, cents, deal_totals

class Missing(Exception):
    """The named row does not exist on this file."""


MESSAGES = {
    "party_edit": "Party updated.", "party_removed": "Party removed.", "property_removed": "Property removed.",
    "party": "Party added.", "property": "Property added.", "request": "Loan request saved.",
    "complete": "The file is marked complete.",
    "certified": "The business-purpose certification is recorded.", "ended_withdrawn": "The file is closed as withdrawn.",
    "ended_incomplete": "The file is closed as incomplete.",
    "ended_denied": "The file is closed as denied. The adverse action notice is due within 30 days of the "
                    "decision, and a task has been opened for it.", "reopen": "The file is open for changes again.",
}
END_CHOICES = (("withdrawn", "Withdrawn: the borrower decided not to go ahead"),
               ("denied", "Denied: we or the lender declined the application"),
               ("incomplete", "Incomplete: the borrower never finished the application"))
ENTITY_TYPES = ("llc", "corporation", "trust", "partnership")
CITIZENSHIP = ("us_citizen", "permanent_resident", "foreign_national")
PROPERTY_MONEY = (("purchase_price", "Purchase price"), ("as_is_value", "As-is value"),
                  ("rehab_budget", "Rehab budget"), ("after_repair_value", "After-repair value"),
                  ("existing_liens", "Existing liens"), ("monthly_rent", "Monthly rent"),
                  ("annual_taxes", "Annual taxes"), ("annual_insurance", "Annual insurance"),
                  ("monthly_hoa", "Monthly HOA"))

_TAX_ID_LIKE = re.compile(r"\b\d{3}-?\d{2}-?\d{4}\b|\b\d{2}-?\d{7}\b|\b\d{9}\b")
_DATE_LIKE = re.compile(r"\b\d{4}-\d{1,2}-\d{1,2}\b")
_MIN_SECRET_LEN = 4


def dollars(value: int | None) -> str:
    if value is None:
        return ""
    return f"${value // 100:,}.{value % 100:02d}"


def scrub(text: str, form: dict[str, str]) -> str:
    """Remove submitted identifiers, and anything shaped like one, from text that is about to be shown."""
    for key in ("tax_id", "date_of_birth"):
        raw = form.get(key, "").strip()
        for secret in {raw, re.sub(r"\D", "", raw)}:
            if len(secret) >= _MIN_SECRET_LEN:
                text = text.replace(secret, "[hidden]")
    return _DATE_LIKE.sub("[hidden]", _TAX_ID_LIKE.sub("[hidden]", text))


# -- form parsing: every failure is a ValueError with a message that never repeats the input -----------------
def text_field(form: dict, key: str, label: str, limit: int, required: bool = False) -> str | None:
    value = form.get(key, "").strip()
    if len(value) > limit:
        raise ValueError(f"{label} is too long.")
    if required and not value:
        raise ValueError(f"{label} is required.")
    return value or None


def int_field(form: dict, key: str, label: str, low: int, high: int) -> int | None:
    value = form.get(key, "").strip()
    if not value:
        return None
    if not (value.isascii() and value.isdigit() and len(value) <= 9 and low <= int(value) <= high):
        raise ValueError(f"{label} must be a whole number from {low} to {high}.")
    return int(value)


def choice_field(form: dict, key: str, label: str, allowed, required: bool = False) -> str | None:
    value = form.get(key, "").strip()
    if not value:
        if required:
            raise ValueError(f"{label} is required.")
        return None
    if value not in allowed:
        raise ValueError(f"{label} is not one of the choices offered.")
    return value


def money_field(form: dict, key: str, label: str) -> str | None:
    """Returns the text for the pod to parse ("$1,250.50" is fine). Checked here so the message names the field."""
    value = form.get(key, "").strip()
    if not value:
        return None
    if len(value) > 24:
        raise ValueError(f"{label} is not a valid amount.")
    try:
        amount = cents(value)
    except ValueError:
        raise ValueError(f"{label} is not a valid amount. Use digits, like 250000 or $1,250.50.") from None
    if amount is not None and amount > MAX_CENTS:
        raise ValueError(f"{label} is too large.")
    return value


def parse_party(form: dict, edit: bool = False) -> dict:
    """Fields for the pod. On an edit only the fields the user filled in come back, so a blank box never
    wipes what is on file (the role is not editable)."""
    fields: dict = {
        "full_name": text_field(form, "full_name", "Name", 200, required=not edit),
        "email": text_field(form, "email", "Email", 320),
        "phone": text_field(form, "phone", "Phone", 20),
        "entity_type": choice_field(form, "entity_type", "Entity type", ENTITY_TYPES),
        "ownership_pct": int_field(form, "ownership_pct", "Ownership", 0, 100),
        "credit_score_estimate": int_field(form, "credit_score_estimate", "Credit score", 300, 850),
        "citizenship": choice_field(form, "citizenship", "Citizenship", CITIZENSHIP),
    }
    state = text_field(form, "entity_state", "Entity state", 2)
    if state is not None and not (len(state) == 2 and state.isalpha() and state.isascii()):
        raise ValueError("Entity state must be a two-letter code.")
    fields["entity_state"] = state.upper() if state else None
    income = money_field(form, "monthly_income", "Monthly income")
    fields["monthly_income"] = income
    employer, kind = text_field(form, "employer", "Employer", 200), text_field(form, "employment_type", "Employment type", 40)
    fields["employment"] = {k: v for k, v in (("employer", employer), ("type", kind)) if v}
    tax = form.get("tax_id", "").strip()
    if tax and len(re.sub(r"\D", "", tax)) != 9:
        raise ValueError("SSN or EIN must have nine digits.")
    fields["tax_id"] = tax or None
    dob = form.get("date_of_birth", "").strip()
    if dob:
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dob):
                raise ValueError
            date.fromisoformat(dob)
        except ValueError:
            raise ValueError("Date of birth must be a real date written year-month-day.") from None
    fields["date_of_birth"] = dob or None
    if edit:
        return {k: v for k, v in fields.items() if v is not None and v != {}}
    fields["role"] = choice_field(form, "role", "Role", PARTY_ROLES, required=True)
    return fields


def parse_property(form: dict) -> dict:
    state = text_field(form, "state", "State", 2)
    if state is not None and not (len(state) == 2 and state.isalpha() and state.isascii()):
        raise ValueError("State must be a two-letter code.")
    fields: dict = {
        "address": text_field(form, "address", "Address", 300, required=True),
        "city": text_field(form, "city", "City", 100),
        "state": state,
        "zip": text_field(form, "zip", "ZIP", 10),
        "property_type": text_field(form, "property_type", "Property type", 40),
        "units": int_field(form, "units", "Units", 1, 10000),
        "occupancy": choice_field(form, "occupancy", "Occupancy", OCCUPANCY),
        "owned": form.get("owned") == "yes",
    }
    for key, label in PROPERTY_MONEY:
        fields[key] = money_field(form, key, label)
    return fields


def parse_request(form: dict, section: str) -> dict:
    allowed = [t for t, s in LOAN_TYPES.items() if s == section]
    amount = money_field(form, "requested_amount", "Requested amount")
    if amount is None:
        raise ValueError("Requested amount is required.")
    return {
        "purpose": choice_field(form, "purpose", "Purpose", PURPOSES, required=True),
        "loan_type": choice_field(form, "loan_type", "Loan type", allowed, required=True),
        "requested_amount": amount,
        "cash_out": money_field(form, "cash_out", "Cash out"),
        "term_months": int_field(form, "term_months", "Term", 1, 600),
    }


def options(values, chosen: str | None = None, blank: bool = False) -> str:
    out = '<option value=""></option>' if blank else ""
    return out + "".join(f'<option value="{e(v)}"{" selected" if v == chosen else ""}>{e(v)}</option>' for v in values)


def build_intake_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, intake = registry.get("access"), registry.get("intake")

    def finish(s) -> None:
        s.commit()
        bus.run_cycle(s, registry, in_request=True)

    def forbidden(ctx: Ctx, text: str = "Your role does not allow this.") -> HTMLResponse:
        return shell("Not allowed", f"<p>{e(text)}</p>" + back_link("/admin", "Back to the dashboard"),
                     ctx, status=403)

    def not_found(ctx: Ctx, what: str = "loan file") -> HTMLResponse:
        return shell("Not found", f'<p class="err" role="alert">No such {e(what)}.</p>'
                     + back_link("/admin/loans", "All loan files"), ctx, "Loans", 404)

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

    def authenticate(request: Request, s) -> Ctx | Response:
        found = access.authenticate(s, request.cookies.get(COOKIE))
        if found is None:
            return redirect("/admin/sign-in")
        ctx = Ctx(s, *found)
        if ctx.staff.must_enrol:
            return redirect("/admin/second-factor")
        return ctx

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

    def post_route(path: str, permission: str, fn: Callable) -> None:
        def run(request: Request, form: dict[str, str]):
            with session_factory() as s:
                ctx = authenticate(request, s)
                if isinstance(ctx, Response):
                    return ctx
                if not hmac.compare_digest(form.get("csrf_token", "").encode(), ctx.staff.csrf_token.encode()):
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

    # -- list ----------------------------------------------------------------
    def loans_list(ctx: Ctx, request: Request):
        s, now = ctx.s, utcnow()
        loans = s.scalars(select(LoanFile).where(LoanFile.company_id == ctx.user.company_id)
                          .order_by(LoanFile.created_at.desc(), LoanFile.id.desc()).limit(200)).all()
        names: dict[int, str] = {}
        if loans:
            for p in s.scalars(select(Party).where(Party.loan_file_id.in_([l.id for l in loans]),
                                                   Party.role == "borrower").order_by(Party.id)):
                names.setdefault(p.loan_file_id, p.full_name)
        rows = [[Raw(f'<a href="/admin/loans/{l.id}">{l.id}</a>'), l.section, l.loan_type or "", names.get(l.id, ""),
                 l.status, l.step, stamp(l.last_activity_at), stamp(l.follow_up_at)] for l in loans]
        late = {i for i, l in enumerate(loans) if l.status == "started" and l.follow_up_at and l.follow_up_at < now}
        return shell("Loan files", table(
            ["File", "Section", "Loan type", "Borrower", "Status", "Step", "Last activity", "Follow up by"], rows,
            lambda i: '"overdue"' if i in late else ""), ctx, "Loans")
    get_route("/loans", "leads.read", loans_list)

    # -- one file ------------------------------------------------------------
    def party_rows(parties: list[Party]) -> list[list]:
        return [[p.role, p.full_name, p.email, p.phone,
                 " ".join(x for x in (p.entity_type, p.entity_state) if x),
                 f"{p.ownership_pct}%" if p.ownership_pct is not None else "",
                 f"SSN/EIN ending {p.tax_id_last4}" if p.tax_id_last4 else "No SSN/EIN",
                 "Date of birth on file" if p.date_of_birth_enc else "No date of birth",
                 p.credit_score_estimate, dollars(p.monthly_income_cents)] for p in parties]

    def edit_party_form(ctx: Ctx, loan: LoanFile, p: Party) -> str:
        """Prefilled with non-sensitive facts only. The identifier boxes are always empty."""
        emp = p.employment if isinstance(p.employment, dict) else {}
        income = dollars(p.monthly_income_cents).lstrip("$")
        score = e(p.credit_score_estimate)
        pct = e(p.ownership_pct)
        return f"""<details><summary>Edit {e(p.role)}: {e(p.full_name)}</summary>
<form class="box" method="post" action="/admin/loans/{loan.id}/party/{p.id}/edit" autocomplete="off">{ctx.csrf()}
<p class="hint">Empty boxes keep what is on file.</p>
<label>Name<input name="full_name" maxlength="200" value="{e(p.full_name)}"></label>
<label>Email<input name="email" type="email" maxlength="320" value="{e(p.email)}"></label>
<label>Phone<input name="phone" maxlength="20" value="{e(p.phone)}"></label>
<label>Entity type<select name="entity_type">{options(ENTITY_TYPES, p.entity_type, blank=True)}</select></label>
<label>Entity state<input name="entity_state" maxlength="2" value="{e(p.entity_state)}"></label>
<label>Ownership of the entity, percent<input name="ownership_pct" inputmode="numeric" maxlength="3" value="{pct}"></label>
<label>SSN (person) or EIN (entity)<span class="hint">Leave blank to keep the one on file{e(f" (ending {p.tax_id_last4})" if p.tax_id_last4 else "")}.</span>
<input name="tax_id" inputmode="numeric" maxlength="11" autocomplete="off" value=""></label>
<label>Date of birth<span class="hint">Leave blank to keep the one on file.</span>
<input name="date_of_birth" type="date" autocomplete="off" value=""></label>
<label>Credit score estimate<input name="credit_score_estimate" inputmode="numeric" maxlength="3" value="{score}"></label>
<label>Citizenship<select name="citizenship">{options(CITIZENSHIP, p.citizenship, blank=True)}</select></label>
<label>Monthly income<input name="monthly_income" inputmode="decimal" maxlength="24" value="{e(income)}"></label>
<label>Employer<input name="employer" maxlength="200" value="{e(emp.get("employer"))}"></label>
<label>Employment type<input name="employment_type" maxlength="40" value="{e(emp.get("type"))}"></label>
<button>Save changes</button></form>
{button_form(ctx, f"/admin/loans/{loan.id}/party/{p.id}/remove", f"Remove {p.full_name}")}</details>"""

    def party_form(ctx: Ctx, loan: LoanFile) -> str:
        return f"""<details><summary>Add a party</summary>
<form class="box" method="post" action="/admin/loans/{loan.id}/party" autocomplete="off">{ctx.csrf()}
<label>Role<select name="role" required>{options(PARTY_ROLES)}</select></label>
<label>Name (or the entity's legal name)<input name="full_name" required maxlength="200"></label>
<label>Email<input name="email" type="email" maxlength="320"></label>
<label>Phone<input name="phone" maxlength="20"></label>
<label>Entity type<select name="entity_type">{options(ENTITY_TYPES, blank=True)}</select></label>
<label>Entity state<input name="entity_state" maxlength="2"></label>
<label>Ownership of the entity, percent<input name="ownership_pct" inputmode="numeric" maxlength="3"></label>
<label>SSN (person) or EIN (entity)<span class="hint">Nine digits. Stored encrypted; only the last four are ever shown.</span>
<input name="tax_id" inputmode="numeric" maxlength="11" autocomplete="off"></label>
<label>Date of birth<span class="hint">Stored encrypted and never shown.</span>
<input name="date_of_birth" type="date" autocomplete="off"></label>
<label>Credit score estimate<input name="credit_score_estimate" inputmode="numeric" maxlength="3"></label>
<label>Citizenship<select name="citizenship">{options(CITIZENSHIP, blank=True)}</select></label>
<label>Monthly income<input name="monthly_income" inputmode="decimal" maxlength="24"></label>
<label>Employer<input name="employer" maxlength="200"></label>
<label>Employment type<input name="employment_type" maxlength="40"></label>
<button>Add party</button></form></details>"""

    def property_form(ctx: Ctx, loan: LoanFile) -> str:
        money = "".join(f'<label>{e(label)}<input name="{key}" inputmode="decimal" maxlength="24"></label>'
                        for key, label in PROPERTY_MONEY)
        return f"""<details><summary>Add a property</summary>
<form class="box" method="post" action="/admin/loans/{loan.id}/property">{ctx.csrf()}
<label>Address<input name="address" required maxlength="300"></label>
<label>City<input name="city" maxlength="100"></label>
<label>State<input name="state" maxlength="2"></label>
<label>ZIP<input name="zip" maxlength="10"></label>
<label>Property type<span class="hint">For example sfr, condo, 2-4 unit, multifamily.</span>
<input name="property_type" maxlength="40"></label>
<label>Units<input name="units" inputmode="numeric" maxlength="5"></label>
<label>Occupancy<select name="occupancy">{options(OCCUPANCY, blank=True)}</select></label>
<label><span><input name="owned" type="checkbox" value="yes" style="width:auto;min-height:0"> Already owned by the borrower</span></label>
{money}<button>Add property</button></form></details>"""

    def request_form(ctx: Ctx, loan: LoanFile) -> str:
        types = [t for t, s in LOAN_TYPES.items() if s == loan.section]
        amount = f"{loan.requested_amount_cents // 100}" if loan.requested_amount_cents is not None else ""
        cash = f"{loan.cash_out_cents // 100}" if loan.cash_out_cents is not None else ""
        return f"""<details><summary>Set the loan request</summary>
<form class="box" method="post" action="/admin/loans/{loan.id}/request">{ctx.csrf()}
<label>Purpose<select name="purpose" required>{options(PURPOSES, loan.purpose, blank=True)}</select></label>
<label>Loan type<select name="loan_type" required>{options(types, loan.loan_type, blank=True)}</select></label>
<label>Requested amount<input name="requested_amount" inputmode="decimal" required maxlength="24" value="{e(amount)}"></label>
<label>Cash out<input name="cash_out" inputmode="decimal" maxlength="24" value="{e(cash)}"></label>
<label>Term in months<input name="term_months" inputmode="numeric" maxlength="3" value="{e(loan.term_months)}"></label>
<button>Save request</button></form></details>"""

    def end_form(ctx: Ctx, loan: LoanFile) -> str:
        radios = "".join(f'<label><span><input type="radio" name="outcome" value="{k}" required '
                         f'style="width:auto;min-height:0"> {e(text)}</span></label>' for k, text in END_CHOICES)
        return f"""<h2>End this file</h2>
<p class="hint">Use this when the loan will not fund. It stops the work on this file, and cannot be undone.</p>
<form class="box" method="post" action="/admin/loans/{loan.id}/end">{ctx.csrf()}
{radios}
<label>Why is the file ending? (5 to 500 characters)<input name="reason" maxlength="500" required></label>
<label><span><input type="checkbox" name="confirm" value="yes" required style="width:auto;min-height:0"> I confirm this file will not fund</span></label>
<button>End this file</button></form>"""

    def loan_page(ctx: Ctx, request: Request, loan_id: int, error: str = "", status: int = 200):
        s = ctx.s
        loan = s.get(LoanFile, loan_id)
        if loan is None or loan.company_id != ctx.user.company_id:
            return not_found(ctx)
        parties, props = intake.parties(s, loan), intake.properties(s, loan)
        totals, missing = deal_totals(props), intake.missing_facts(s, loan)
        text = MESSAGES.get(request.query_params.get("msg", ""))
        body = f'<p class="ok" role="status">{e(text)}</p>' if text and not error else ""
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link("/admin/loans", "All loan files")
        body += back_link(f"/admin/loans/{loan.id}/documents", "Documents for this file")
        if loan.section in ("investor", "commercial"):
            body += back_link(f"/admin/loans/{loan.id}/underwriting", "Underwriting for this file")
        if loan.section == "consumer":
            body += back_link(f"/admin/loans/{loan.id}/disclosures", "Disclosures for this file")
        body += back_link(f"/admin/loans/{loan.id}/closing", "Closing for this file")
        body += back_link(f"/admin/loans/{loan.id}/funding", "Funding for this file")
        body += back_link(f"/admin/loans/{loan.id}/compensation", "Compensation")
        body += back_link(f"/admin/loans/{loan.id}/after-closing", "After closing")
        body += back_link(f"/admin/loans/{loan.id}/hmda", "HMDA reporting")
        if loan.lead_id is not None:
            body += back_link(f"/admin/leads/{loan.lead_id}", "The lead this file came from")
        facts = [("Section", loan.section), ("Status", loan.status), ("Step", loan.step),
                 ("Created", stamp(loan.created_at)), ("Last activity", stamp(loan.last_activity_at)),
                 ("Follow up by", stamp(loan.follow_up_at)), ("Completed", stamp(loan.completed_at))]
        body += '<dl class="facts">' + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in facts) + "</dl>"
        body += "<h2>Loan request</h2>" + '<dl class="facts">' + "".join(
            f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in (
                ("Purpose", loan.purpose or "not set"), ("Loan type", loan.loan_type or "not set"),
                ("Requested amount", dollars(loan.requested_amount_cents) or "not set"),
                ("Cash out", dollars(loan.cash_out_cents)),
                ("Term", f"{loan.term_months} months" if loan.term_months else ""))) + "</dl>"
        body += "<h2>Parties</h2>" + table(
            ["Role", "Name", "Email", "Phone", "Entity", "Ownership", "SSN/EIN", "Date of birth",
             "Credit score", "Monthly income"], party_rows(parties))
        body += "<h2>Properties</h2>" + table(
            ["Address", "Type", "Units", "Occupancy", "Owned"] + [label for _, label in PROPERTY_MONEY],
            [[", ".join(x for x in (p.address, p.city, " ".join(y for y in (p.state, p.zip) if y)) if x),
              p.property_type, p.units, p.occupancy, "yes" if p.owned else "no"]
             + [dollars(getattr(p, f"{key}_cents")) for key, _ in PROPERTY_MONEY] for p in props])
        body += "<h2>Deal totals</h2>" + '<dl class="facts">' + "".join(
            f"<dt>{e(label)}</dt><dd>{e(value)}</dd>" for label, value in (
                ("Properties", totals["properties"]), ("Purchase price", dollars(totals["purchase_price"])),
                ("As-is value", dollars(totals["as_is_value"])), ("Rehab budget", dollars(totals["rehab_budget"])),
                ("After-repair value", dollars(totals["after_repair_value"])),
                ("Existing liens", dollars(totals["existing_liens"])),
                ("Monthly rent", dollars(totals["monthly_rent"])),
                ("Equity in owned properties", dollars(totals["owned_equity"])))) + "</dl>"
        body += "<h2>Still missing</h2>" + (
            "<ul>" + "".join(f"<li>{e(m)}</li>" for m in missing) + "</ul>" if missing
            else "<p>Nothing is missing.</p>")
        if loan.section != "consumer":
            body += "<h2>Business purpose</h2>" + (
                f"<p>Certified by {e(loan.bp_certified_by)} ({e(BP_METHODS.get(loan.bp_method, loan.bp_method))}) "
                f"on {e(loan.bp_signed_on.isoformat())}, wording version {e(loan.bp_wording_version)}.</p>"
                if loan.bp_certified_by else
                '<p class="hint">Not yet certified. The borrower must sign that the loan is for business or '
                "investment use and that no one in their family lives in the property.</p>")
        if loan.status in FINISHED:
            label = {"funded": "funded"}.get(loan.status, f"ended as {loan.status}")
            when = stamp(loan.ended_at) if loan.ended_at else ""
            note = f" on {e(when)}" if when else ""
            reason = f" Reason: {e(loan.end_reason)}" if loan.end_reason else ""
            body = (f'<p class="ok" role="status"><b>This file {e(label)}</b>{note}.{reason}</p>') + body
        if ctx.can("leads.write") and loan.status not in FINISHED:
            body += "<h2>Change this file</h2>"
            if loan.status == "started":
                body += "<h3>Edit or remove</h3>" + "".join(edit_party_form(ctx, loan, p) for p in parties)
                body += "".join(button_form(ctx, f"/admin/loans/{loan.id}/property/{p.id}/remove",
                                            f"Remove property: {p.address or p.id}") for p in props)
                body += party_form(ctx, loan) + property_form(ctx, loan) + request_form(ctx, loan)
                if loan.section != "consumer":
                    body += certification_form(ctx, loan, parties)
                body += button_form(ctx, f"/admin/loans/{loan.id}/complete", "Mark complete")
            else:
                body += f'<p class="hint">This file is {e(loan.status)}. Reopen it to change it.</p>'
                body += button_form(ctx, f"/admin/loans/{loan.id}/reopen", "Reopen")
            body += end_form(ctx, loan)
        return shell(f"Loan file {loan.id}", body, ctx, "Loans", status)

    def loan_detail(ctx: Ctx, request: Request):
        loan = find_loan(ctx, request.path_params["loan_id"])
        return not_found(ctx) if loan is None else loan_page(ctx, request, loan.id)
    get_route("/loans/{loan_id}", "leads.read", loan_detail)

    # -- changes -------------------------------------------------------------
    def change(ctx: Ctx, request: Request, form: dict, message: str, action: Callable[[LoanFile], object],
               message_after: Callable[[], str] | None = None):
        loan = find_loan(ctx, request.path_params["loan_id"])
        if loan is None:
            return not_found(ctx)
        loan_id = loan.id
        try:
            action(loan)
        except Missing as gone:
            return not_found(ctx, str(gone))
        except ValueError as exc:
            ctx.s.rollback()  # the pod may have touched the file before it refused
            return loan_page(ctx, request, loan_id, scrub(str(exc), form), 400)
        finish(ctx.s)
        return redirect(f"/admin/loans/{loan_id}?msg={message_after() if message_after else message}")

    def on_file(ctx: Ctx, model, raw_id: str, loan: LoanFile, what: str):
        """A party or property of this file, else Missing (404): another file's rows are never reachable."""
        row_id = to_id(raw_id)
        row = ctx.s.get(model, row_id) if row_id is not None else None
        if row is None or row.loan_file_id != loan.id:
            raise Missing(what)
        return row

    def edit_party(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            party = on_file(ctx, Party, request.path_params["party_id"], loan, "party")
            fields = parse_party(form, edit=True)
            if "employment" in fields:
                fields["employment"] = {**(party.employment or {}), **fields["employment"]}
            intake.update_party(ctx.s, loan, party, actor=ctx.user.email, **fields)
        return change(ctx, request, form, "party_edit", action)
    post_route("/loans/{loan_id}/party/{party_id}/edit", "leads.write", edit_party)

    def remove_party(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            party = on_file(ctx, Party, request.path_params["party_id"], loan, "party")
            intake.remove_party(ctx.s, loan, party, actor=ctx.user.email)
        return change(ctx, request, form, "party_removed", action)
    post_route("/loans/{loan_id}/party/{party_id}/remove", "leads.write", remove_party)

    def remove_property(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            prop = on_file(ctx, Property, request.path_params["property_id"], loan, "property")
            intake.remove_property(ctx.s, loan, prop, actor=ctx.user.email)
        return change(ctx, request, form, "property_removed", action)
    post_route("/loans/{loan_id}/property/{property_id}/remove", "leads.write", remove_property)

    def add_party(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            intake.add_party(ctx.s, loan, actor=ctx.user.email, **parse_party(form))
        return change(ctx, request, form, "party", action)
    post_route("/loans/{loan_id}/party", "leads.write", add_party)

    def add_property(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            intake.add_property(ctx.s, loan, actor=ctx.user.email, **parse_property(form))
        return change(ctx, request, form, "property", action)
    post_route("/loans/{loan_id}/property", "leads.write", add_property)

    def set_request(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            intake.set_request(ctx.s, loan, actor=ctx.user.email, **parse_request(form, loan.section))
        return change(ctx, request, form, "request", action)
    post_route("/loans/{loan_id}/request", "leads.write", set_request)

    def certification_form(ctx: Ctx, loan: LoanFile, parties) -> str:
        wording = registry.get("compliance").wording(ctx.s, loan.company_id, "business_purpose_certification")
        text = wording.text if wording else BP_DRAFT_WORDING
        signers = [p.full_name for p in parties if p.role in ("borrower", "co_borrower", "guarantor")]
        names = "".join(f'<option value="{e(n)}">{e(n)}</option>' for n in signers)
        methods = "".join(f'<option value="{k}">{e(v)}</option>' for k, v in BP_METHODS.items())
        return (f'<h3>Record the business-purpose certification</h3><blockquote>{e(text)}</blockquote>'
                + ("" if wording else '<p class="hint">Draft wording: publish approved wording under Compliance.</p>')
                + f'<form class="box" method="post" action="/admin/loans/{loan.id}/business-purpose">{ctx.csrf()}'
                f'<label>Signed by<select name="certified_by" required>{names}</select></label>'
                f'<label>How<select name="method" required>{methods}</select></label>'
                f'<label>Signed on<input type="date" name="signed_on" required></label>'
                "<button>Record certification</button></form>")

    def certify(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            raw = (form.get("signed_on") or "").strip()
            try:
                signed = date.fromisoformat(raw)
            except ValueError:
                raise ValueError("Signed on must be a date.") from None
            intake.certify_business_purpose(ctx.s, loan, certified_by=form.get("certified_by") or "",
                                            method=form.get("method") or "", signed_on=signed, actor=ctx.user.email)
        return change(ctx, request, form, "certified", action)
    post_route("/loans/{loan_id}/business-purpose", "leads.write", certify)

    def complete(ctx: Ctx, request: Request, form: dict):
        return change(ctx, request, form, "complete", lambda loan: intake.complete(ctx.s, loan, actor=ctx.user.email))
    post_route("/loans/{loan_id}/complete", "leads.write", complete)

    def reopen(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            if loan.status == "started":
                raise ValueError("The file is already open.")
            intake.reopen(ctx.s, loan, actor=ctx.user.email)
        return change(ctx, request, form, "reopen", action)
    post_route("/loans/{loan_id}/reopen", "leads.write", reopen)

    def end(ctx: Ctx, request: Request, form: dict):
        chosen: list[str] = []

        def action(loan):
            outcome = choice_field(form, "outcome", "Outcome", [k for k, _ in END_CHOICES], required=True)
            reason = text_field(form, "reason", "Reason", 500, required=True)
            if len(reason) < 5:
                raise ValueError("Reason must be at least 5 characters.")
            if form.get("confirm") != "yes":
                raise ValueError("Tick the box to confirm that this file will not fund.")
            intake.end_file(ctx.s, loan, outcome=outcome, reason=reason, actor=ctx.user.email)
            chosen.append(outcome)
        return change(ctx, request, form, "", action, lambda: f"ended_{chosen[0]}")
    post_route("/loans/{loan_id}/end", "leads.write", end)

    return router
