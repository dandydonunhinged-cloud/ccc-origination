"""Partner-facing screens under /partners, and the free analysis tools at /tools (no sign-in).

The partner side copies the borrower portal's security model exactly:
- the session cookie `tmap_partner` is HttpOnly, SameSite=Lax, limited to /partners, Secure on https and lives at
  most eight hours; it is a different cookie from the portal's and from staff sign-in, and none of them opens
  another's pages; every POST except the sign-in-link request and the link confirmation carries the partner
  session's CSRF token;
- a sign-in link in the address bar only opens a page with a button; only the button (a POST) signs in;
- asking for a link always gives the same page, whether or not the address belongs to a partner;
- a referral or listing that is not the partner's is answered exactly as one that does not exist;
- what a partner sees about a referral is exactly what `my_referrals` returns, nothing read from any other table;
- every response is `no-store` and carries the staff screens' security headers; no scripts, no external requests,
  no staff navigation.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Callable
from urllib.parse import parse_qs, quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from tmap.kernel import bus
from tmap.kernel.models import get_setting
from tmap.kernel.web import client_ip, is_https
from tmap.pods.access.screens import HEADERS, MAX_BODY, _first, e
from tmap.pods.intake.screens import choice_field, dollars, int_field, money_field, text_field
from tmap.pods.partners import tools
from tmap.pods.partners.pod import ABSOLUTE, LISTING_TYPES, SEGMENTS, Partner
from tmap.pods.portal.screens import CSS as PORTAL_CSS
from tmap.pods.site import render as site_render

COOKIE = "tmap_partner"
MAX_TOKEN = 200
SENT = "If that address belongs to a partner account, we have emailed a sign-in link."
EXPIRED = "This link has expired or was already used."
MESSAGES = {"referred": "Thank you. We received your referral and will contact the person.",
            "listing": "Listing added.", "status": "Listing status changed."}
PURPOSES = ("purchase", "refinance", "cash_out")
STATUSES = ("active", "pending", "sold", "withdrawn")
SEGMENT_LABELS = {"investor": "Investment property", "commercial": "Commercial or multifamily",
                  "consumer": "A home to live in"}

CSS = PORTAL_CSS + """
header nav{display:flex;flex-wrap:wrap;gap:.3rem 1rem}
header nav a{color:#fff}
main{max-width:56rem}
table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #d9e0e7}
th,td{text-align:left;padding:.4rem .6rem;border-bottom:1px solid #e3e8ee;vertical-align:top;font-size:1rem}
th{background:#eef2f6}
.wrap{overflow-x:auto}
form.box .check{display:flex;gap:.6rem;align-items:flex-start;font-weight:400}
form.box .check input{width:1.3rem;min-height:0;height:1.3rem;margin-top:.25rem;flex:none}
form.inline{display:flex;gap:.4rem;margin:0}
form.inline select{min-height:2.5rem;width:auto;font:inherit}
form.inline button{width:auto;min-height:2.5rem;padding:.3rem .8rem;font:inherit;border:0;border-radius:.4rem;background:#0b4f8a;color:#fff}
dl.result{display:grid;gap:.4rem;margin:.6rem 0}
dl.result div{display:flex;justify-content:space-between;gap:1rem;border-bottom:1px solid #e3e8ee;padding:.3rem 0}
dl.result dd{margin:0;font-weight:700}
code{background:#eef2f6;padding:.1rem .3rem;border-radius:.2rem;word-break:break-all}
"""

# The four tools: key -> (title, intro, [(field, label, default, hint)], checkbox label or None).
TOOLS = {
    "payment": ("Monthly payment", "The principal and interest payment on a loan.",
                [("amount", "Loan amount", "", ""), ("rate_pct", "Rate (% a year)", "", ""),
                 ("term_months", "Term (months)", "360", "")], "Interest only"),
    "dscr": ("Rental coverage (DSCR)", "Monthly rent over the full monthly housing cost.",
             [("rent", "Monthly rent", "", ""), ("taxes_yearly", "Property taxes (a year)", "", ""),
              ("insurance_yearly", "Insurance (a year)", "", ""), ("hoa_monthly", "HOA dues (a month)", "0", ""),
              ("amount", "Loan amount", "", ""), ("rate_pct", "Rate (% a year)", "", ""),
              ("term_months", "Term (months)", "360", "")], "Interest only"),
    "max-price": ("Maximum purchase price", "The price that keeps total debt to income at your limit.",
                  [("monthly_income", "Gross monthly income", "", ""), ("monthly_debts", "Monthly debts", "0", ""),
                   ("rate_pct", "Rate (% a year)", "", ""), ("down_payment_pct", "Down payment (%)", "20", ""),
                   ("taxes_insurance_pct_yearly", "Taxes and insurance (% of price a year)", "2.5", ""),
                   ("dti_pct", "Debt-to-income limit (%)", "43", ""), ("term_months", "Term (months)", "360", "")],
                  None),
    "flip": ("Fix and flip", "Cash needed, carrying cost and profit on a short-term renovation.",
             [("purchase", "Purchase price", "", ""), ("rehab", "Rehab budget", "", ""),
              ("after_repair_value", "After-repair value", "", ""), ("months", "Months held", "6", ""),
              ("rate_pct", "Rate (% a year)", "", ""), ("points_pct", "Points (%)", "2", ""),
              ("closing_costs_pct", "Closing costs (% of purchase)", "3", ""),
              ("selling_costs_pct", "Selling costs (% of value)", "8", ""),
              ("ltc_pct", "Loan to cost (%)", "90", "")], None),
}


def money(value) -> str:
    return f"${Decimal(str(value)):,.2f}"


def run_tool(key: str, form: dict[str, str]) -> list[tuple[str, str]]:
    """Runs one tool on typed text and returns the labelled results. Bad input raises ValueError."""
    f = {k: form.get(k, "").strip() for k in (name for name, *_ in TOOLS[key][2])}
    io = "interest_only" in form
    try:
        if key == "payment":
            return [("Monthly payment", money(tools.payment(f["amount"], f["rate_pct"], f["term_months"], io)))]
        if key == "dscr":
            d = tools.dscr(rent=f["rent"], taxes_yearly=f["taxes_yearly"], insurance_yearly=f["insurance_yearly"],
                           hoa_monthly=f["hoa_monthly"] or "0", amount=f["amount"], rate_pct=f["rate_pct"],
                           term_months=f["term_months"], interest_only=io)
            return [("Principal and interest", money(d["principal_and_interest"])),
                    ("Monthly housing cost", money(d["monthly_housing_cost"])),
                    ("DSCR", d["dscr"] or "n/a"), ("Reading", d["reading"] or "n/a")]
        if key == "max-price":
            f["monthly_debts"] = f["monthly_debts"] or "0"
            m = tools.max_purchase(**f)
            out = [("Maximum purchase price", money(m["max_price"])), ("Maximum monthly payment",
                                                                         money(m["max_payment"]))]
            return out + ([("Loan amount", money(m["loan_amount"]))] if "loan_amount" in m else [])
        r = tools.flip(**f)
        return [("Loan amount", money(r["loan_amount"])), ("Cash needed", money(r["cash_needed"])),
                ("Interest carry", money(r["interest_carry"])), ("Profit", money(r["profit"])),
                ("Return on cash", f"{r['return_on_cash_pct']}%" if r["return_on_cash_pct"] else "n/a"),
                ("Loan to after-repair value", f"{r['arv_ltv_pct']}%" if r["arv_ltv_pct"] else "n/a")]
    except ArithmeticError:
        raise ValueError("those figures are out of range") from None


def tools_sections(prefix: str, csrf: str = "", shown: str = "", values: dict | None = None,
                   results: list | None = None, error: str = "") -> str:
    """The four tool forms on one page; the one just run shows its values, results or error."""
    out = (f'<p class="hint">{e(tools.NOTICE)}</p>')
    for key, (title, intro, fields, check) in TOOLS.items():
        mine = shown == key
        vals = values if mine and values else {}
        rows = "".join(
            f'<label>{e(label)}<input name="{name}" inputmode="decimal" autocomplete="off" maxlength="24" '
            f'value="{e(vals.get(name, default))}"></label>' for name, label, default, _ in fields)
        if check:
            rows += (f'<label class="check"><input type="checkbox" name="interest_only" value="on"'
                     f'{" checked" if vals.get("interest_only") else ""}><span>{e(check)}</span></label>')
        hidden = f'<input type="hidden" name="csrf_token" value="{e(csrf)}">' if csrf else ""
        res = ""
        if mine and error:
            res = f'<p class="err" role="alert">{e(error)}</p>'
        elif mine and results is not None:
            res = ('<section aria-live="polite"><h3>Result</h3><dl class="result">'
                   + "".join(f"<div><dt>{e(k)}</dt><dd>{e(v)}</dd></div>" for k, v in results)
                   + f'</dl><p class="hint">{e(tools.NOTICE)}</p></section>')
        out += (f'<section id="{key}"><h2>{e(title)}</h2><p>{e(intro)}</p>{res}'
                f'<form class="box calc" method="post" action="{prefix}/{key}">{hidden}{rows}'
                f'<button>Calculate</button></form></section>')
    return out


def build_partner_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter()
    pp = registry.get("partners")

    # -- layout --------------------------------------------------------------------
    def company_name() -> str:
        with session_factory() as s:
            return str(get_setting(s, company_id, "company_name", None) or "Your loan team")

    def page(title: str, body: str, ps=None, status: int = 200) -> HTMLResponse:
        nav = out = ""
        if ps is not None:
            nav = ('<nav aria-label="Partner"><a href="/partners">Dashboard</a> '
                   '<a href="/partners/listings">Listings</a> <a href="/partners/tools">Tools</a></nav>')
            out = (f'<form method="post" action="/partners/sign-out">'
                   f'<input type="hidden" name="csrf_token" value="{e(ps.csrf_token)}">'
                   f'<button>Sign out</button></form>')
        return HTMLResponse(
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="robots" content="noindex, nofollow">'
            f'<title>{e(title)}</title><style>{CSS}</style></head><body>'
            f'<header><div class="bar"><strong>{e(company_name())} partners</strong>{nav}{out}</div></header>'
            f'<main><h1>{e(title)}</h1>{body}</main></body></html>', status_code=status, headers=HEADERS)

    def go(url: str, cookie: str | None = None, request: Request | None = None, clear: bool = False):
        r = RedirectResponse(url, status_code=303, headers=HEADERS)
        if cookie is not None and request is not None:
            r.set_cookie(COOKIE, cookie, max_age=int(ABSOLUTE.total_seconds()), httponly=True,
                         secure=is_https(request), samesite="lax", path="/partners")
        if clear:
            r.delete_cookie(COOKIE, path="/partners", httponly=True, samesite="lax")
        return r

    def sign_in_form() -> str:
        return ('<form class="box card" method="post" action="/partners/sign-in">'
                '<label>Your email address<input name="email" type="email" required maxlength="320" '
                'autocomplete="email" inputmode="email"></label>'
                '<button>Email me a sign-in link</button></form>')

    def not_found(ps) -> HTMLResponse:
        return page("Not found", '<p class="err" role="alert">We could not find that page.</p>'
                    '<p><a href="/partners">Back to your dashboard</a></p>', ps, 404)

    def expired_page() -> HTMLResponse:
        return page("Link not valid", f'<p class="err" role="alert">{e(EXPIRED)}</p>'
                    '<p>Enter your email address and we will send you a new one.</p>' + sign_in_form())

    def csrf_failed(ps) -> HTMLResponse:
        return page("Not allowed", '<p>That form has expired or was not sent from this site. '
                    'Go back, reload the page and try again.</p><p><a href="/partners">Back to your dashboard</a></p>',
                    ps, 403)

    # -- request plumbing --------------------------------------------------------------
    async def read_form(request: Request) -> dict[str, str]:
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_BODY:
            raise HTTPException(413, "request too large")
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
                raise HTTPException(413, "request too large")
        return _first(parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True))

    def signed_in(request: Request, s):
        return pp.authenticate(s, company_id, request.cookies.get(COOKIE))

    def get_route(path: str, fn: Callable, need_session: bool = True) -> None:
        def endpoint(request: Request):
            with session_factory() as s:
                ps = signed_in(request, s)
                if ps is None and need_session:
                    return go("/partners")
                response = fn(s, ps, request)
                s.commit()  # keeps the session's last-seen time
                return response
        router.add_api_route("/partners" + path, endpoint, methods=["GET"], response_class=HTMLResponse,
                             include_in_schema=False)

    def post_route(path: str, fn: Callable, need_csrf: bool = True) -> None:
        def run(request: Request, form: dict[str, str]):
            with session_factory() as s:
                ps = signed_in(request, s)
                if need_csrf:
                    if ps is None:
                        return go("/partners")
                    if not pp.csrf_ok(ps, form.get("csrf_token")):
                        return csrf_failed(ps)
                return fn(s, ps, request, form)

        async def endpoint(request: Request):
            form = await read_form(request)
            return await run_in_threadpool(run, request, form)
        router.add_api_route("/partners" + path, endpoint, methods=["POST"], response_class=HTMLResponse,
                             include_in_schema=False)

    def settle(s) -> None:
        s.commit()
        bus.run_cycle(s, registry, in_request=True)

    # -- sign-in ----------------------------------------------------------------------
    def home(s, ps, request: Request):
        if ps is None:
            return page("Partner sign-in", "<p>Enter the email address we have on file for you and we will "
                        "email you a link to sign in. There is no password.</p>" + sign_in_form())
        return dashboard(s, ps, request)
    get_route("", home, need_session=False)

    def ask_for_link(s, ps, request: Request, form: dict):
        pp.request_link(s, company_id, form.get("email", ""), ip=client_ip(request))
        settle(s)
        return page("Check your email", f"<p>{e(SENT)}</p><p class=\"hint\">The link works once and expires "
                    "in 15 minutes. It may take a minute to arrive; check your spam folder.</p>")
    post_route("/sign-in", ask_for_link, need_csrf=False)
    get_route("/sign-in", lambda s, ps, request: go("/partners"), need_session=False)

    def link_ok(token: str) -> bool:
        return 0 < len(token) <= MAX_TOKEN

    def link_page(s, ps, request: Request):
        token = request.path_params["token"]
        if not link_ok(token) or not pp.link_is_open(s, company_id, token):
            return expired_page()
        return page("Sign in", '<p>Press the button to open your partner dashboard.</p>'
                    f'<form class="box" method="post" action="/partners/link/{quote(token, safe="")}">'
                    '<button>Continue</button></form>')
    get_route("/link/{token}", link_page, need_session=False)

    def redeem(s, ps, request: Request, form: dict):
        token = request.path_params["token"]
        found = pp.redeem(s, company_id, token) if link_ok(token) else None
        s.commit()  # a link that was tried is used up, whatever came of it
        if found is None:
            return expired_page()
        return go("/partners", cookie=found[1], request=request)
    post_route("/link/{token}", redeem, need_csrf=False)  # the unguessable link is the secret

    def sign_out(s, ps, request: Request, form: dict):
        pp.sign_out(s, ps)
        s.commit()
        return go("/partners", clear=True)
    post_route("/sign-out", sign_out)

    # -- dashboard and referrals ---------------------------------------------------------
    def referral_form(ps, draft: dict) -> str:
        def opts(values, labels, chosen, blank=""):
            first = f'<option value="">{e(blank)}</option>' if blank else ""
            return first + "".join(f'<option value="{v}"{" selected" if v == chosen else ""}>{e(labels.get(v, v))}'
                                   f"</option>" for v in values)
        d = draft.get
        return ('<form class="box card" method="post" action="/partners/referrals">'
                f'<input type="hidden" name="csrf_token" value="{e(ps.csrf_token)}">'
                f'<label>Name<input name="full_name" required maxlength="200" value="{e(d("full_name", ""))}"></label>'
                f'<label>Email<input name="email" type="email" required maxlength="320" '
                f'value="{e(d("email", ""))}"></label>'
                f'<label>Phone<input name="phone" type="tel" maxlength="30" value="{e(d("phone", ""))}"></label>'
                f'<label>State (two letters)<input name="state" maxlength="2" value="{e(d("state", ""))}"></label>'
                f'<label>Kind of loan<select name="segment" required>'
                f'{opts(SEGMENTS, SEGMENT_LABELS, d("segment", ""))}</select></label>'
                f'<label>Purpose<select name="purpose">'
                f'{opts(PURPOSES, {"cash_out": "cash out"}, d("purpose", ""), "Not sure")}</select></label>'
                f'<label>Note for us<textarea name="note" rows="3" maxlength="1000">{e(d("note", ""))}</textarea>'
                '</label>'
                '<label class="check"><input type="checkbox" name="borrower_asked" value="on" required>'
                '<span>This person asked me to have you contact them</span></label>'
                '<button>Send referral</button></form>')

    def dashboard(s, ps, request: Request, error: str = "", draft: dict | None = None, status: int = 200):
        partner = s.get(Partner, ps.partner_id)
        key = request.query_params.get("msg", "")
        body = (f'<p class="err" role="alert">{e(error)}</p>' if error else
                f'<p class="ok" role="status">{e(MESSAGES[key])}</p>' if key in ("referred",) else "")
        body += ('<div class="card"><h3>Your referral link and code</h3>'
                 f'<p>Link: <code>{e(pp.referral_link(s, partner))}</code></p>'
                 f'<p>Code: <code>{e(partner.code)}</code></p></div>')
        body += "<h2>Your referrals</h2>"
        rows = pp.my_referrals(s, ps)
        if rows:
            body += ('<div class="wrap"><table><thead><tr><th>Name</th><th>Referred on</th><th>Status</th>'
                     '<th>Updated</th><th>Status shared</th></tr></thead><tbody>'
                     + "".join(f'<tr><td>{e(r["name"])}</td><td>{e(r["referred_on"])}</td><td>{e(r["status"])}</td>'
                               f'<td>{e(r["updated_on"])}</td><td>{"Yes" if r["shared"] else "No"}</td></tr>'
                               for r in rows) + "</tbody></table></div>")
            body += ('<p class="hint">You see the stage of a loan only after the borrower has agreed to share it '
                     "with you. Until then the status is Received.</p>")
        else:
            body += "<p>No referrals yet.</p>"
        body += "<h2>Refer someone</h2>" + referral_form(ps, draft or {})
        return page("Your dashboard", body, ps, status)

    def refer(s, ps, request: Request, form: dict):
        try:
            text_field(form, "full_name", "Name", 200, required=True)
            pp.submit_referral(
                s, ps, full_name=form.get("full_name", ""), email=text_field(form, "email", "Email", 320),
                phone=text_field(form, "phone", "Phone", 30), state=text_field(form, "state", "State", 2),
                segment=choice_field(form, "segment", "Kind of loan", SEGMENTS, required=True),
                purpose=choice_field(form, "purpose", "Purpose", PURPOSES),
                note=text_field(form, "note", "Note", 1000), borrower_asked="borrower_asked" in form)
        except ValueError as exc:
            s.rollback()
            return dashboard(s, ps, request, str(exc), form, 400)
        settle(s)
        return go("/partners?msg=referred")
    post_route("/referrals", refer)

    # -- listings --------------------------------------------------------------------------
    def listings_page(s, ps, request: Request, error: str = "", draft: dict | None = None, status: int = 200):
        key = request.query_params.get("msg", "")
        body = (f'<p class="err" role="alert">{e(error)}</p>' if error else
                f'<p class="ok" role="status">{e(MESSAGES[key])}</p>' if key in ("listing", "status") else "")
        rows = ""
        for x in pp.my_listings(s, ps):
            opts = "".join(f'<option value="{v}"{" selected" if v == x.status else ""}>{v}</option>'
                           for v in STATUSES)
            rows += (f"<tr><td>{e(x.address)}, {e(x.city)}, {e(x.state)} {e(x.zip)}</td><td>{e(x.property_type)}</td>"
                     f"<td>{x.units}</td><td>{e(dollars(x.price_cents))}</td>"
                     f"<td>{e(dollars(x.rent_cents)) if x.rent_cents else ''}</td><td>"
                     f'<form class="inline" method="post" action="/partners/listings/{x.id}/status">'
                     f'<input type="hidden" name="csrf_token" value="{e(ps.csrf_token)}">'
                     f'<select name="status" aria-label="Status">{opts}</select><button>Change</button></form>'
                     "</td></tr>")
        body += ('<div class="wrap"><table><thead><tr><th>Property</th><th>Type</th><th>Units</th><th>Price</th>'
                 f'<th>Monthly rent</th><th>Status</th></tr></thead><tbody>{rows}</tbody></table></div>'
                 if rows else "<p>You have no listings yet.</p>")
        d = (draft or {}).get
        types = "".join(f'<option value="{t}"{" selected" if t == d("property_type", "") else ""}>{e(t)}</option>'
                        for t in LISTING_TYPES)
        body += ("<h2>Add a listing</h2>"
                 '<form class="box card" method="post" action="/partners/listings">'
                 f'<input type="hidden" name="csrf_token" value="{e(ps.csrf_token)}">'
                 f'<label>Street address<input name="address" required maxlength="200" '
                 f'value="{e(d("address", ""))}"></label>'
                 f'<label>City<input name="city" required maxlength="80" value="{e(d("city", ""))}"></label>'
                 f'<label>State (two letters)<input name="state" required maxlength="2" '
                 f'value="{e(d("state", ""))}"></label>'
                 f'<label>ZIP<input name="zip" required maxlength="10" value="{e(d("zip", ""))}"></label>'
                 f'<label>Property type<select name="property_type" required>{types}</select></label>'
                 f'<label>Units<input name="units" inputmode="numeric" maxlength="4" '
                 f'value="{e(d("units", "1"))}"></label>'
                 f'<label>List price<input name="price" required inputmode="decimal" maxlength="24" '
                 f'value="{e(d("price", ""))}"></label>'
                 f'<label>Monthly market rent (optional)<input name="rent" inputmode="decimal" maxlength="24" '
                 f'value="{e(d("rent", ""))}"></label><button>Add listing</button></form>')
        return page("Your listings", body, ps, status)
    get_route("/listings", listings_page)

    def add_listing(s, ps, request: Request, form: dict):
        try:
            pp.add_listing(
                s, ps, address=text_field(form, "address", "Address", 200, required=True) or "",
                city=text_field(form, "city", "City", 80, required=True) or "",
                state=text_field(form, "state", "State", 2, required=True) or "",
                zip=text_field(form, "zip", "ZIP", 10, required=True) or "",
                property_type=choice_field(form, "property_type", "Property type", LISTING_TYPES, required=True),
                units=int_field(form, "units", "Units", 1, 1000) or 1,
                price=money_field(form, "price", "List price"), rent=money_field(form, "rent", "Monthly rent"))
        except ValueError as exc:
            s.rollback()
            return listings_page(s, ps, request, str(exc), form, 400)
        s.commit()
        return go("/partners/listings?msg=listing")
    post_route("/listings", add_listing)

    def listing_status(s, ps, request: Request, form: dict):
        try:
            new = choice_field(form, "status", "Status", STATUSES, required=True)
        except ValueError as exc:
            return listings_page(s, ps, request, str(exc), None, 400)
        try:
            pp.set_listing_status(s, ps, request.path_params["listing_id"], new)
        except ValueError:   # not theirs, or no such listing: the same answer
            s.rollback()
            return not_found(ps)
        s.commit()
        return go("/partners/listings?msg=status")
    post_route("/listings/{listing_id}/status", listing_status)

    # -- tools (signed in) ---------------------------------------------------------------------
    def tools_view(s, ps, request: Request, shown: str = "", form: dict | None = None, results=None,
                   error: str = "", status: int = 200):
        return page("Analysis tools", tools_sections("/partners/tools", ps.csrf_token, shown, form, results, error),
                    ps, status)
    get_route("/tools", tools_view)

    def tool_run(s, ps, request: Request, form: dict):
        key = request.path_params["tool"]
        if key not in TOOLS:
            return not_found(ps)
        try:
            return tools_view(s, ps, request, key, form, run_tool(key, form))
        except ValueError as exc:
            return tools_view(s, ps, request, key, form, None, str(exc), 400)
    post_route("/tools/{tool}", tool_run)

    # -- the same tools, open to everyone ---------------------------------------------------------
    def public_tools(shown: str = "", form: dict | None = None, results=None, error: str = "", status: int = 200):
        with session_factory() as s:
            ctx = site_render.make_ctx(s, registry, company_id)
            body = ("<h1>Free analysis tools</h1><p class=\"lede\">Payment, rental coverage, maximum price and "
                    "fix-and-flip estimates. Nothing you type is stored.</p>"
                    + tools_sections("/tools", "", shown, form, results, error))
            return HTMLResponse(site_render.layout(ctx, "Analysis tools", body, tools.NOTICE),
                                status_code=status, headers=HEADERS)

    @router.get("/tools", response_class=HTMLResponse, include_in_schema=False)
    def tools_public():
        return public_tools()

    @router.post("/tools/{tool}", response_class=HTMLResponse, include_in_schema=False)
    async def tools_public_run(tool: str, request: Request):
        if tool not in TOOLS:
            raise HTTPException(404, "page not found")
        form = await read_form(request)
        try:
            return await run_in_threadpool(public_tools, tool, form, run_tool(tool, form))
        except ValueError as exc:
            return await run_in_threadpool(public_tools, tool, form, None, str(exc), 422)

    return router
