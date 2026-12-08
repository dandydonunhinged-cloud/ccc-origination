"""Server-rendered pages: plain HTML, small inline CSS, no scripts, no external requests.

Every page goes through `layout`, which adds the head tags, preview banner and footer from
`disclosures`. The CSS must not contain a digit followed by a percent sign: a test keeps
advertised-rate language off the program pages and that test reads the whole page.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from html import escape
from typing import Mapping

from sqlalchemy.orm import Session

from tmap.kernel.models import Company, get_setting
from tmap.pods.site import calc, content, disclosures

SOURCE_PREFIX = "site:"
THANK_YOU = "/thank-you"
APPLY_ACTION = "/apply"
FALLBACK_SETTING = "site_form_fallback"
FALLBACK_CONSENT_EMAIL = "Email me about my request."
FALLBACK_CONSENT_SMS = "Text me about my request. Message and data rates may apply. Reply STOP to opt out."

CSS = """
*{box-sizing:border-box}
body{margin:0;font:1rem/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:#1d2733;background:#fff}
a{color:#0b4f8a}
.skip{position:absolute;left:-999px}
.skip:focus{left:1rem;top:.5rem;background:#fff;padding:.5rem;z-index:5}
.preview-banner{background:#fff3cd;color:#4d3b00;border-bottom:1px solid #e0c46c;padding:.6rem 1rem;text-align:center;font-size:.9rem}
header.top{border-bottom:1px solid #d9e0e7;padding:.75rem 1rem}
header.top .bar{max-width:60rem;margin:0 auto;display:flex;flex-wrap:wrap;gap:.5rem 1.25rem;align-items:center;justify-content:space-between}
header.top .brand{font-weight:700;text-decoration:none;color:#12304d}
nav ul{list-style:none;margin:0;padding:0;display:flex;flex-wrap:wrap;gap:.25rem 1rem}
main{max-width:60rem;margin:0 auto;padding:1.25rem 1rem 2rem}
h1{font-size:1.75rem;line-height:1.2;margin:.5rem 0 .75rem}
h2{font-size:1.25rem;margin:1.75rem 0 .5rem}
.lede{font-size:1.1rem;color:#33414f}
.cards{display:grid;gap:1rem;grid-template-columns:repeat(auto-fit,minmax(15rem,1fr));padding:0;list-style:none}
.cards li{border:1px solid #d9e0e7;border-radius:.5rem;padding:1rem}
.cards h3{margin:.1rem 0 .4rem;font-size:1.05rem}
form.lead,form.calc{display:grid;gap:.85rem;max-width:34rem;border:1px solid #d9e0e7;border-radius:.5rem;padding:1rem;margin:1rem 0}
form label{display:grid;gap:.25rem;font-weight:600}
form input,form select,form textarea{font:inherit;padding:.55rem;border:1px solid #8a97a5;border-radius:.3rem;min-height:2.6rem}
form .check{display:flex;gap:.6rem;align-items:flex-start;font-weight:400}
form .check input{min-height:0;margin-top:.3rem;flex:none;width:1.1rem;height:1.1rem}
form button{font:inherit;font-weight:700;padding:.7rem 1.1rem;border:0;border-radius:.3rem;background:#0b4f8a;color:#fff;cursor:pointer}
.hint{font-weight:400;color:#53616f;font-size:.9rem}
.err{color:#9b1c1c;font-weight:600;margin:.1rem 0}
.hp{position:absolute;left:-10000px;top:auto;width:1px;height:1px;overflow:hidden}
dl.result{display:grid;gap:.5rem;max-width:34rem;margin:1rem 0}
dl.result div{display:flex;justify-content:space-between;gap:1rem;border-bottom:1px solid #e3e8ee;padding:.35rem 0}
dl.result dt{color:#33414f}
dl.result dd{margin:0;font-weight:700}
footer.disclosures{border-top:1px solid #d9e0e7;background:#f5f7f9;color:#3b4856;font-size:.85rem;padding:1rem}
footer.disclosures p{max-width:60rem;margin:.4rem auto}
"""

# The full lead form. Names must be LeadIn fields; a site check compares them.
# (name, label, input kind, extra attributes)
FULL_FIELDS: list[tuple[str, str, str, str]] = [
    ("full_name", "Your name", "text", 'required autocomplete="name"'),
    ("email", "Email", "email", 'required autocomplete="email"'),
    ("phone", "Phone", "tel", 'autocomplete="tel"'),
    ("state", "Property state (two letters)", "text", 'maxlength="2" autocomplete="address-level1"'),
    ("credit_range", "Estimated credit score", "select", ""),
    ("message", "Anything we should know?", "textarea", 'maxlength="2000" rows="4"'),
]
CREDIT_CHOICES = [("unknown", "Not sure"), ("740+", "740 or higher"), ("700-739", "700 to 739"),
                  ("660-699", "660 to 699"), ("620-659", "620 to 659"), ("below-620", "Below 620")]
FALLBACK_FIELDS: list[tuple[str, str, str, str]] = [
    ("full_name", "Your name", "text", 'required autocomplete="name"'),
    ("email", "Email", "email", 'required autocomplete="email"'),
    ("phone", "Phone", "tel", 'autocomplete="tel"'),
    ("state", "Property state (two letters)", "text", 'maxlength="2" autocomplete="address-level1"'),
]
SEGMENT_CHOICES = [("investor", "Investment property"), ("commercial", "Commercial or multifamily"),
                   ("consumer", "A home to live in")]
FIELD_ERRORS = {
    "full_name": "Enter your name.",
    "email": "Enter a valid email address, such as name@example.com.",
    "phone": "Check the phone number.",
    "state": "Use a two-letter state code, such as TX.",
    "segment": "Choose the kind of loan you are asking about.",
    "credit_range": "Choose one of the listed ranges.",
    "message": "That message is too long.",
}


@dataclass
class Ctx:
    session: Session
    company_id: int
    name: str
    mode: str
    fallback: bool
    consent_email: str
    consent_sms: str
    consent_version: str = "email:draft;sms:draft"


@dataclass
class FormState:
    values: Mapping[str, str] = field(default_factory=dict)
    errors: Mapping[str, str] = field(default_factory=dict)


def make_ctx(session: Session, registry, company_id: int) -> Ctx:
    def wording(key: str, default: str) -> tuple[str, str]:
        try:
            row = registry.get("compliance").wording(session, company_id, key)
        except KeyError:
            row = None
        return (row.text, str(row.version)) if row else (default, "draft")

    (email_text, email_v), (sms_text, sms_v) = (wording("consent_email", FALLBACK_CONSENT_EMAIL),
                                                wording("consent_sms", FALLBACK_CONSENT_SMS))
    return Ctx(session, company_id, session.get(Company, company_id).name,
               disclosures.site_mode(session, company_id),
               bool(get_setting(session, company_id, FALLBACK_SETTING, False)),
               email_text, sms_text, consent_version_label(email_v, sms_v))


def consent_version_label(email_v: str, sms_v: str) -> str:
    """Which consent wording a form showed, e.g. 'email:3;sms:2' ('draft' = the built-in text)."""
    return f"email:{email_v};sms:{sms_v}"


# -- shared pieces ------------------------------------------------------------------------------
def layout(ctx: Ctx, title: str, body: str, description: str = "") -> str:
    head = disclosures.head_tags(ctx.session, ctx.company_id)
    meta = f'<meta name="description" content="{escape(description, quote=True)}">' if description else ""
    nav = "".join(f'<li><a href="{href}">{escape(label)}</a></li>' for href, label in (
        ("/investor", "Investors"), ("/commercial", "Commercial"), ("/home-loans", "Home loans"),
        ("/calculators", "Calculators")))
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} | {escape(ctx.name)}</title>
{meta}
{head}
<style>{CSS}</style>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
{disclosures.banner_html(ctx.session, ctx.company_id)}
<header class="top"><div class="bar"><a class="brand" href="/">{escape(ctx.name)}</a>
<nav aria-label="Main"><ul>{nav}</ul></nav></div></header>
<main id="main">
{body}
</main>
{disclosures.footer_html(ctx.session, ctx.company_id)}
</body>
</html>"""


def _bullets(items) -> str:
    return "<ul>" + "".join(f"<li>{escape(i)}</li>" for i in items) + "</ul>"


def _err(state: FormState, name: str) -> str:
    msg = state.errors.get(name)
    return f'<p class="err" id="err-{name}" role="alert">{escape(msg)}</p>' if msg else ""


def _input(state: FormState, name: str, label: str, kind: str, attrs: str) -> str:
    value = state.values.get(name, "")
    invalid = f' aria-invalid="true" aria-describedby="err-{name}"' if name in state.errors else ""
    if kind == "textarea":
        control = f'<textarea name="{name}" {attrs}{invalid}>{escape(value)}</textarea>'
    elif kind == "select":
        control = f'<select name="{name}"{invalid}>' + "".join(
            f'<option value="{v}"{" selected" if v == (value or "unknown") else ""}>{escape(t)}</option>'
            for v, t in CREDIT_CHOICES) + "</select>"
    else:
        control = f'<input type="{kind}" name="{name}" value="{escape(value, quote=True)}" {attrs}{invalid}>'
    return f"<label>{escape(label)}{control}</label>{_err(state, name)}"


def lead_form(ctx: Ctx, source_path: str, segment: str | None, purpose: str | None,
              state: FormState | None = None) -> str:
    """The form on program and section pages. Posts to /apply with no JavaScript needed."""
    state = state or FormState()
    fallback = ctx.fallback
    fields = FALLBACK_FIELDS if fallback else FULL_FIELDS
    parts = [f'<form class="lead" method="post" action="{APPLY_ACTION}" data-lead-form '
             f'data-form-kind="{"plain" if fallback else "program"}" aria-labelledby="form-title">',
             '<h2 id="form-title">Tell us about your loan</h2>']
    if state.errors:
        parts.append('<p class="err" role="alert">Please fix the items marked below and send again.</p>')
    parts += [_input(state, *f) for f in fields]
    if fallback:
        chosen = state.values.get("segment") or segment or ""
        options = "".join(f'<option value="{v}"{" selected" if v == chosen else ""}>{escape(t)}</option>'
                          for v, t in SEGMENT_CHOICES)
        invalid = ' aria-invalid="true" aria-describedby="err-segment"' if "segment" in state.errors else ""
        parts.append(f'<label>What kind of loan?<select name="segment" required{invalid}>{options}</select></label>'
                     + _err(state, "segment"))
    else:
        parts.append(f'<input type="hidden" name="segment" value="{escape(segment or "", quote=True)}">')
        if purpose:
            parts.append(f'<input type="hidden" name="purpose" value="{escape(purpose, quote=True)}">')
    parts.append(f'<input type="hidden" name="source" value="{escape(SOURCE_PREFIX + source_path, quote=True)}">')
    parts.append(f'<input type="hidden" name="consent_version" value="{escape(ctx.consent_version, quote=True)}">')
    parts.append('<div class="hp" aria-hidden="true"><label>Leave this field empty'
                 '<input type="text" name="website" tabindex="-1" autocomplete="off" value=""></label></div>')
    for name, text in (("consent_email", ctx.consent_email), ("consent_sms", ctx.consent_sms)):
        checked = " checked" if state.values.get(name) else ""
        parts.append(f'<label class="check"><input type="checkbox" name="{name}" value="on"{checked}>'
                     f"<span>{escape(text)}</span></label>")
    parts.append('<p class="hint">Agreeing to email or text messages is optional. You can still send your '
                 "request without it.</p>")
    parts.append("<button type=\"submit\">Send my request</button></form>")
    return "\n".join(parts)


# -- pages --------------------------------------------------------------------------------------
def home(ctx: Ctx) -> str:
    cards = "".join(
        f'<li><h3><a href="{s.path}">{escape(s.title)}</a></h3><p>{escape(s.intro)}</p></li>'
        for s in content.SECTIONS)
    body = f"""<h1>{escape(ctx.name)}</h1>
<p class="lede">Mortgage financing for investors, commercial property owners and home buyers.
Tell us about your deal and a person will go over your options with you.</p>
<ul class="cards">{cards}</ul>
<h2>Try the numbers first</h2>
<p>Our <a href="/calculators">calculators</a> work out payments, rental coverage, renovation deals and cash to close.
They give estimates only.</p>"""
    return layout(ctx, "Mortgage loans for investors, commercial and home buyers", body,
                  f"{ctx.name}: loan programs for investors, commercial property and home buyers.")


def section_page(ctx: Ctx, section: content.Section, state: FormState | None = None) -> str:
    cards = "".join(f'<li><h3><a href="{p.path}">{escape(p.title)}</a></h3><p>{escape(p.summary)}</p></li>'
                    for p in content.programs_in(section.key))
    body = f"""<h1>{escape(section.title)}</h1>
<p class="lede">{escape(section.intro)}</p>
{_bullets(section.points)}
<h2>Programs</h2>
<ul class="cards">{cards}</ul>
{lead_form(ctx, section.path, section.key, None, state)}"""
    return layout(ctx, section.title, body, section.intro)


def program_page(ctx: Ctx, program: content.Program, state: FormState | None = None) -> str:
    section = content.SECTION_BY_KEY[program.section]
    tools = "".join(f'<li><a href="/calculators/{k}">{escape(calc.CALCULATORS[k].title)}</a></li>'
                    for k in program.calculators)
    body = f"""<p><a href="{section.path}">{escape(section.title)}</a></p>
<h1>{escape(program.title)}</h1>
<p class="lede">{escape(program.summary)}</p>
<h2>Who it is for</h2>
{_bullets(program.audience)}
<h2>How it works</h2>
{_bullets(program.how_it_works)}
<h2>Typical uses</h2>
{_bullets(program.uses)}
<h2>Related calculators</h2>
<ul>{tools}</ul>
{lead_form(ctx, program.path, program.segment, program.purpose, state)}"""
    return layout(ctx, program.title, body, program.summary)


def calculators_index(ctx: Ctx) -> str:
    items = "".join(f'<li><h3><a href="/calculators/{c.key}">{escape(c.title)}</a></h3><p>{escape(c.intro)}</p></li>'
                    for c in calc.CALCULATORS.values())
    body = f"""<h1>Calculators</h1>
<p class="lede">Quick estimates you can run before you talk to anyone. Results are estimates for illustration
only and are not an offer or a quote.</p>
<ul class="cards">{items}</ul>"""
    return layout(ctx, "Calculators", body, "Payment, rental coverage, fix and flip and cash to close calculators.")


def calculator_page(ctx: Ctx, key: str, values: Mapping[str, str] | None = None,
                    result: Mapping | None = None, error: str | None = None) -> str:
    c = calc.CALCULATORS[key]
    values = values or {}
    rows = []
    for f in c.fields:
        if f.kind == "checkbox":
            checked = " checked" if values.get(f.name) else ""
            rows.append(f'<label class="check"><input type="checkbox" name="{f.name}" value="on"{checked}>'
                        f"<span>{escape(f.label)}</span></label>")
            continue
        hint = f' <span class="hint">{escape(f.hint)}</span>' if f.hint else ""
        rows.append(f'<label>{escape(f.label)}{hint}<input type="text" inputmode="decimal" name="{f.name}" '
                    f'value="{escape(values.get(f.name, ""), quote=True)}"{" required" if f.required else ""}></label>')
    err = f'<p class="err" role="alert">{escape(error)}</p>' if error else ""
    out = ""
    if result is not None:
        out = ('<section aria-live="polite" aria-label="Result"><h2>Result</h2><dl class="result">'
               + "".join(f"<div><dt>{escape(label)}</dt><dd>{escape(calc.display(k, result[k]))}</dd></div>"
                         for k, label in c.labels.items() if k in result)
               + '</dl><p class="hint">An estimate from the figures you entered. It is not an offer, a quote or '
                 "a commitment to lend.</p></section>")
    body = f"""<p><a href="/calculators">All calculators</a></p>
<h1>{escape(c.title)}</h1>
<p class="lede">{escape(c.intro)}</p>
{err}
<form class="calc" method="post" action="/calculators/{key}">
{"".join(rows)}
<button type="submit">Calculate</button>
</form>
{out}"""
    return layout(ctx, c.title, body, c.intro)


def thank_you(ctx: Ctx) -> str:
    body = """<h1>Thank you</h1>
<p class="lede">We received your request.</p>
<p>You can keep looking around while you wait. Here are some places to start:</p>
<ul><li><a href="/calculators">Calculators</a></li><li><a href="/">Home</a></li></ul>"""
    return layout(ctx, "Thank you", body)


def plain_apply_error(ctx: Ctx, state: FormState) -> str:
    """Shown when a request arrives from a page that has no form of its own."""
    body = f"<h1>Check your details</h1>{lead_form(ctx, '/', None, None, state)}"
    return layout(ctx, "Check your details", body)


# -- dispatch -----------------------------------------------------------------------------------
def page_paths() -> list[str]:
    return (["/"] + [s.path for s in content.SECTIONS] + [p.path for p in content.PROGRAMS]
            + ["/calculators"] + [f"/calculators/{k}" for k in calc.CALCULATORS] + [THANK_YOU])


def form_page_paths() -> list[str]:
    return [s.path for s in content.SECTIONS] + [p.path for p in content.PROGRAMS]


def render_page(ctx: Ctx, path: str, state: FormState | None = None) -> str | None:
    """HTML for a known path, or None."""
    if path == "/":
        return home(ctx)
    if path in content.SECTION_BY_PATH:
        return section_page(ctx, content.SECTION_BY_PATH[path], state)
    if path.startswith("/programs/") and path[len("/programs/"):] in content.PROGRAM_BY_KEY:
        return program_page(ctx, content.PROGRAM_BY_KEY[path[len("/programs/"):]], state)
    if path == "/calculators":
        return calculators_index(ctx)
    if path.startswith("/calculators/") and path[len("/calculators/"):] in calc.CALCULATORS:
        return calculator_page(ctx, path[len("/calculators/"):])
    if path == THANK_YOU:
        return thank_you(ctx)
    return None
