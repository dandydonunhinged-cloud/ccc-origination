"""Site pod: the public website. It emits and consumes nothing yet.

Live rates from the pricing pod are not wired in, so there is no `rates.published` subscription
and the site never shows a rate. Page views are recorded here; leads are counted from capture
submissions whose `source` is `site:<path>`.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from html.parser import HTMLParser

from sqlalchemy import ForeignKey, String, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import Company, set_setting
from tmap.kernel.pod import Check, CheckResult, Pod
from tmap.pods.capture.pod import LeadIn, LeadSubmission
from tmap.pods.site import disclosures, render

REVIEW_DAYS = 7
PROPOSAL_MIN_VIEWS = 100
REQUIRED_FORM_FIELDS = {"full_name", "email", "segment"}
# Routes the site serves. build_router replaces this with what is actually registered.
DEFAULT_ROUTES = frozenset({("POST", "/apply"), ("POST", "/calculators/{name}")})


class SiteView(Base):
    __tablename__ = "site_views"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    path: Mapped[str] = mapped_column(String(200), index=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)


class _FormScanner(HTMLParser):
    """Collects each lead form: its method, action, field names and any pre-checked box."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict] = []
        self._open: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._open = {"lead": "data-lead-form" in a, "method": (a.get("method") or "get").upper(),
                          "action": a.get("action") or "", "names": set(), "prechecked": []}
            self.forms.append(self._open)
        elif self._open is not None and tag in ("input", "select", "textarea") and a.get("name"):
            self._open["names"].add(a["name"])
            if a.get("type") == "checkbox" and "checked" in a:
                self._open["prechecked"].append(a["name"])

    def handle_endtag(self, tag):
        if tag == "form":
            self._open = None


def scan_forms(html: str) -> list[dict]:
    scanner = _FormScanner()
    scanner.feed(html)
    return [f for f in scanner.forms if f["lead"]]


class SitePod(Pod):
    name = "site"
    emits = frozenset()

    def __init__(self) -> None:
        super().__init__()
        self.known_routes: frozenset[tuple[str, str]] = DEFAULT_ROUTES

    # -- rendering ---------------------------------------------------------------------------------
    def render_all(self, session: Session, company_id: int) -> dict[str, str]:
        """Every page the site serves, by path. Writes nothing, so it is safe in checks."""
        ctx = render.make_ctx(session, self.registry, company_id)
        return {path: render.render_page(ctx, path) for path in render.page_paths()}

    def _route_exists(self, method: str, path: str) -> bool:
        parts = path.split("/")
        for m, template in self.known_routes:
            want = template.split("/")
            if m == method and len(want) == len(parts) and all(
                    w.startswith("{") or w == p for w, p in zip(want, parts)):
                return True
        return False

    # -- checks ------------------------------------------------------------------------------------
    @staticmethod
    def _company_ids(session: Session) -> list[int]:
        return list(session.scalars(select(Company.id)))

    def _pages_missing_disclosures(self, session: Session) -> list[str]:
        out = []
        for company_id in self._company_ids(session):
            mode = disclosures.site_mode(session, company_id)
            for path, html in self.render_all(session, company_id).items():
                missing = disclosures.missing_markers(html, mode)
                if missing:
                    out.append(f"company {company_id} {path}: {', '.join(missing)}")
        return out

    def _form_problems(self, session: Session, company_id: int) -> list[str]:
        accepted = set(LeadIn.model_fields) | {"consent_version"}
        problems = []
        for path, html in self.render_all(session, company_id).items():
            for form in scan_forms(html):
                if form["method"] != "POST" or not self._route_exists("POST", form["action"]):
                    problems.append(f"{path}: form posts {form['method']} {form['action']!r}, which is not served")
                unknown = sorted(form["names"] - accepted)
                if unknown:
                    problems.append(f"{path}: fields not accepted by the lead form: {', '.join(unknown)}")
                missing = sorted(REQUIRED_FORM_FIELDS - form["names"])
                if missing:
                    problems.append(f"{path}: required fields missing: {', '.join(missing)}")
                if form["prechecked"]:
                    problems.append(f"{path}: consent box checked by default: {', '.join(form['prechecked'])}")
        return problems

    def _forms_broken(self, session: Session, now: datetime) -> CheckResult:
        problems = [f"company {c}: {p}" for c in self._company_ids(session) for p in self._form_problems(session, c)]
        return CheckResult(not problems, "; ".join(problems[:5]) + (f" (+{len(problems) - 5} more)" if len(problems) > 5 else ""))

    def _use_plain_form(self, session: Session, now: datetime) -> None:
        for company_id in self._company_ids(session):
            if self._form_problems(session, company_id):
                set_setting(session, company_id, render.FALLBACK_SETTING, True, actor="site")

    def checks(self) -> list[Check]:
        def disclosures_present(session, now):
            bad = self._pages_missing_disclosures(session)
            return CheckResult(not bad, f"{len(bad)} page(s) missing a required disclosure: " + "; ".join(bad[:5]))

        return [
            # No remedy: disclosure wording is counsel's to change, so a failure goes to a person.
            Check("pages_missing_disclosures", disclosures_present, None,
                  "Every public page carries the required disclosures."),
            Check("forms_broken", self._forms_broken, self._use_plain_form,
                  "Every lead form posts to a route that exists and sends only fields the lead endpoint accepts."),
        ]

    # -- weekly review -----------------------------------------------------------------------------
    def optimize(self, session: Session, now: datetime) -> list[dict]:
        since = now - timedelta(days=REVIEW_DAYS)
        findings: list[dict] = []
        form_paths = set(render.form_page_paths())
        for company_id in self._company_ids(session):
            views = dict(session.execute(
                select(SiteView.path, func.count()).where(SiteView.company_id == company_id, SiteView.at >= since)
                .group_by(SiteView.path)).all())
            leads = {src[len(render.SOURCE_PREFIX):]: n for src, n in session.execute(
                select(LeadSubmission.source, func.count()).where(
                    LeadSubmission.company_id == company_id, LeadSubmission.status == "accepted",
                    LeadSubmission.received_at >= since, LeadSubmission.source.like(render.SOURCE_PREFIX + "%"))
                .group_by(LeadSubmission.source)).all()}
            rows = []
            for path in sorted(set(views) | set(leads)):
                v, n = views.get(path, 0), leads.get(path, 0)
                rows.append({"path": path, "views": v, "leads": n,
                             "conversion_pct": round(100 * n / v, 2) if v else None})
            findings.append({"kind": "conversion_by_page", "company_id": company_id, "days": REVIEW_DAYS,
                             "rows": rows})
            for row in rows:
                if row["path"] in form_paths and row["views"] >= PROPOSAL_MIN_VIEWS and row["leads"] == 0:
                    findings.append({
                        "kind": "proposal", "company_id": company_id, "path": row["path"], "views": row["views"],
                        "proposal": f"{row['path']} had {row['views']} views in {REVIEW_DAYS} days and no leads. "
                                    "Review the page copy and the form; wording changes need counsel."})
        return findings
