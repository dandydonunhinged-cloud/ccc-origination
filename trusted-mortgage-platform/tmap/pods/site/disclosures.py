"""The one set of disclosures every public page carries.

DRAFT WORDING, NOT LEGAL ADVICE. Counsel must approve it before the site goes
live; until then the site runs in "preview" mode (see `site_mode`), which marks
every page as a test, keeps it out of search engines, and says no loans are offered.

The owner's personal NMLS number is never shown here. A company NMLS number is
shown only once it is set in the `company_nmls_id` setting.
"""
from __future__ import annotations

from html import escape

from sqlalchemy.orm import Session

from tmap.kernel.models import Company, get_setting

# Markers the self-check looks for on every page. Changing wording keeps the marker.
REQUIRED_MARKERS = ("data-disclosure=\"equal-housing\"", "data-disclosure=\"not-commitment\"",
                    "data-disclosure=\"licensing\"")
PREVIEW_MARKER = "data-site-mode=\"preview\""


def site_mode(session: Session, company_id: int) -> str:
    """'preview' until the owner switches the site to 'live'."""
    return get_setting(session, company_id, "site_mode", "preview")


def head_tags(session: Session, company_id: int) -> str:
    if site_mode(session, company_id) == "preview":
        return '<meta name="robots" content="noindex, nofollow">'
    return ""


def banner_html(session: Session, company_id: int) -> str:
    if site_mode(session, company_id) != "preview":
        return ""
    return (f'<div class="preview-banner" role="note" {PREVIEW_MARKER}>Test site. Nothing here is an offer '
            "of credit, and no applications are being taken. Information you send is used only to test "
            "this system.</div>")


def footer_html(session: Session, company_id: int) -> str:
    company = session.get(Company, company_id)
    name = escape(company.name)
    nmls = get_setting(session, company_id, "company_nmls_id")
    address = get_setting(session, company_id, "company_postal_address")
    licence_line = (f"{name}, NMLS #{escape(str(nmls))}. "
                    '<a href="https://www.nmlsconsumeraccess.org/">NMLS Consumer Access</a>.'
                    if nmls else f"{name}. Licensing information will be published here before any "
                    "loan is offered.")
    return f"""<footer class="disclosures">
  <p data-disclosure="licensing">{licence_line}{' ' + escape(address) if address else ''}</p>
  <p data-disclosure="equal-housing">Equal Housing Opportunity. We do business in accordance with the
  Federal Fair Housing Act and the Equal Credit Opportunity Act.</p>
  <p data-disclosure="not-commitment">This is not a commitment to lend. All loans are subject to credit
  approval, property review and the terms of the lender that funds them. Rates, terms and programs
  change without notice and may not be available in every state. Calculator results are estimates
  for illustration only.</p>
  <p data-disclosure="business-purpose">Investor and commercial programs are for business-purpose
  loans on non-owner-occupied property only.</p>
</footer>"""


def missing_markers(html: str, mode: str) -> list[str]:
    need = list(REQUIRED_MARKERS) + ([PREVIEW_MARKER] if mode == "preview" else [])
    return [m for m in need if m not in html]
