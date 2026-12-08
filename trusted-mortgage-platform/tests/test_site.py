import re
from decimal import Decimal
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tmap.app import create_app
from tmap.kernel import sentinel
from tmap.kernel.models import Fault, Task, get_setting, set_setting
from tmap.pods.capture.pod import LeadIn, LeadSubmission
from tmap.pods.crm.pod import Lead
from tmap.pods.site import calc, content, disclosures, render
from tmap.pods.site.pod import SiteView, scan_forms

from .conftest import T0

PROGRAM_PATHS = [p.path for p in content.PROGRAMS]
FORM_PATHS = PROGRAM_PATHS + [s.path for s in content.SECTIONS]
GET_PATHS = render.page_paths()
FORBIDDEN_WORDS = ("guaranteed", "pre-approved", "preapproved", "no credit check", "clickclickclose",
                   "find your yes")
LEAD = dict(full_name="Pat Example", email="pat@example.com", phone="214-555-0100", state="TX")


@pytest.fixture
def client(factory, registry):
    return TestClient(create_app(factory, registry))


@pytest.fixture
def site(registry):
    return registry.get("site")


def go_live(session, company):
    set_setting(session, company.id, "site_mode", "live")
    session.commit()


def leads(session):
    return session.scalars(select(Lead).order_by(Lead.id)).all()


def submissions(session):
    return session.scalars(select(LeadSubmission).order_by(LeadSubmission.id)).all()


def apply(client, path="/programs/dscr-rental", **over):
    program = content.PROGRAM_BY_KEY.get(path.removeprefix("/programs/"))
    data = {**LEAD, "segment": program.segment if program else "investor",
            "source": f"site:{path}", **({"purpose": program.purpose} if program else {}), **over}
    return client.post("/apply", data={k: v for k, v in data.items() if v is not None}, follow_redirects=False)


# -- pages ---------------------------------------------------------------------------------------
def test_pod_declares_no_events_and_the_wiring_is_valid(registry, site):
    assert site.emits == frozenset() and site.consumes() == {}
    assert registry.validate() == []


@pytest.mark.parametrize("path", GET_PATHS)
def test_every_page_is_served_with_disclosures_banner_and_noindex_in_preview(client, session, company, path):
    r = client.get(path)
    assert r.status_code == 200
    assert disclosures.missing_markers(r.text, "preview") == []
    assert 'name="robots" content="noindex, nofollow"' in r.text
    assert 'role="note"' in r.text and "Test site" in r.text
    assert r.headers["x-robots-tag"] == "noindex, nofollow"
    assert company.name in r.text
    assert "<script" not in r.text and "http://" not in r.text.replace("http://www.sitemaps", "")


def test_unknown_pages_are_404(client):
    assert client.get("/programs/nope").status_code == 404
    assert client.get("/calculators/nope").status_code == 404
    assert client.get("/nothing-here").status_code == 404


def test_robots_and_sitemap_in_preview(client):
    assert "Disallow: /" in client.get("/robots.txt").text
    assert client.get("/sitemap.xml").status_code == 404


@pytest.mark.parametrize("path", ["/", "/investor", "/programs/fha", "/calculators/dscr", "/thank-you"])
def test_live_mode_drops_banner_and_noindex(client, session, company, path):
    go_live(session, company)
    r = client.get(path)
    assert r.status_code == 200
    assert disclosures.missing_markers(r.text, "live") == []
    assert "noindex" not in r.text and "preview-banner\"" not in r.text and "x-robots-tag" not in r.headers


def test_live_mode_serves_sitemap_and_open_robots(client, session, company):
    go_live(session, company)
    xml = client.get("/sitemap.xml")
    assert xml.status_code == 200 and xml.headers["content-type"].startswith("application/xml")
    assert "/programs/dscr-rental</loc>" in xml.text and "/thank-you" not in xml.text
    robots = client.get("/robots.txt").text
    assert "Disallow: /\n" not in robots and "Sitemap:" in robots
    set_setting(session, company.id, "public_base_url", "https://www.example.org/")
    session.commit()
    assert "<loc>https://www.example.org/investor</loc>" in client.get("/sitemap.xml").text


def test_there_is_a_page_for_each_required_program(client):
    required = {"investor": {"dscr-rental", "fix-and-flip", "bridge", "portfolio-blanket", "short-term-rental"},
                "commercial": {"multifamily-5plus", "mixed-use", "small-balance-commercial"},
                "consumer": {"conventional", "fha", "va", "jumbo"}}
    for section, keys in required.items():
        assert keys <= {p.key for p in content.programs_in(section)}
    for path in ("/investor", "/commercial", "/home-loans"):
        assert client.get(path).status_code == 200


@pytest.mark.parametrize("path", PROGRAM_PATHS)
def test_program_pages_advertise_no_rates_and_use_no_banned_words(client, path):
    text = client.get(path).text
    assert not re.search(r"\d\s*%", text), "a digit followed by a percent sign could read as an advertised rate"
    assert "$" not in text.replace(" ", " "), "no dollar amounts on program pages"
    assert not re.search(r"\bAPR\b", text)
    lowered = text.lower()
    assert not [w for w in FORBIDDEN_WORDS if w in lowered]


# -- the lead form -------------------------------------------------------------------------------
@pytest.mark.parametrize("path", FORM_PATHS)
def test_each_program_and_section_page_has_one_working_form(client, path):
    forms = scan_forms(client.get(path).text)
    assert len(forms) == 1
    form = forms[0]
    assert form["method"] == "POST" and form["action"] == "/apply"
    assert form["names"] <= set(LeadIn.model_fields) | {"consent_version"}
    assert {"website", "consent_email", "consent_sms", "source", "segment"} <= form["names"]
    assert form["prechecked"] == []


def test_form_has_hidden_honeypot_labels_and_no_script(client):
    text = client.get("/programs/dscr-rental").text
    assert re.search(r'<input type="text" name="website" tabindex="-1" autocomplete="off"', text)
    assert 'class="hp" aria-hidden="true"' in text and "left:-10000px" in text
    assert text.count("<label") >= 8 and "required" in text


def test_consent_boxes_are_unchecked_with_fallback_wording(client):
    text = client.get("/programs/dscr-rental").text
    boxes = re.findall(r'<input type="checkbox"[^>]*>', text)
    assert len(boxes) == 2 and not [b for b in boxes if "checked" in b]
    assert "Email me about my request." in text
    assert "Text me about my request. Message and data rates may apply. Reply STOP to opt out." in text


def test_consent_labels_use_published_compliance_wording(client, session, company, registry):
    registry.get("compliance").publish_wording(session, company.id, "consent_email",
                                               "Send me email about this loan request.", "Counsel Name")
    registry.get("compliance").publish_wording(session, company.id, "consent_sms",
                                               "Text me about it. Reply STOP to end.", "Counsel Name")
    session.commit()
    text = client.get("/programs/dscr-rental").text
    assert "Send me email about this loan request." in text and "Text me about it. Reply STOP to end." in text
    assert "Email me about my request." not in text


def test_program_form_creates_a_crm_lead_with_segment_purpose_and_source(client, session):
    r = apply(client, "/programs/fix-and-flip")
    assert r.status_code == 303 and r.headers["location"] == "/thank-you"
    [lead] = leads(session)
    assert (lead.segment, lead.purpose, lead.source, lead.state) == ("investor", "fix_and_flip",
                                                                    "site:/programs/fix-and-flip", "TX")
    assert client.get("/thank-you").status_code == 200


@pytest.mark.parametrize("path,segment", [("/commercial", "commercial"), ("/home-loans", "consumer")])
def test_section_form_posts_its_segment(client, session, path, segment):
    set_setting(session, 1, "enabled_markets", [{"state": "TX", "segment": segment}])
    session.commit()
    assert apply(client, path, segment=segment).status_code == 303
    [lead] = leads(session)
    assert (lead.segment, lead.purpose, lead.source) == (segment, None, f"site:{path}")


def test_consent_is_recorded_only_for_boxes_that_were_checked(client, session):
    apply(client, "/programs/dscr-rental")
    apply(client, "/programs/dscr-rental", email="two@example.com", consent_email="on")
    apply(client, "/programs/dscr-rental", email="three@example.com", consent_email="on", consent_sms="on")
    assert [(s.consent_email, s.consent_sms) for s in submissions(session)] == [
        (False, False), (True, False), (True, True)]


def test_honeypot_creates_no_lead_but_still_redirects(client, session):
    r = apply(client, "/programs/dscr-rental", website="http://spam.example")
    assert r.status_code == 303 and r.headers["location"] == "/thank-you"
    assert leads(session) == []
    assert [s.status for s in submissions(session)] == ["rejected"]
    bad = apply(client, "/programs/dscr-rental", website="x", email="not-an-email")
    assert bad.status_code == 303 and leads(session) == []


def test_invalid_email_rerenders_the_form_with_values_and_a_message(client, session):
    r = apply(client, "/programs/dscr-rental", email="not-an-email", full_name="Pat <b>Example</b>",
              consent_email="on")
    assert r.status_code in (200, 422)
    assert "Enter a valid email address" in r.text and 'role="alert"' in r.text
    assert 'value="Pat &lt;b&gt;Example&lt;/b&gt;"' in r.text and "<b>Example" not in r.text
    assert 'value="not-an-email"' in r.text
    assert re.search(r'name="consent_email" value="on" checked', r.text)
    assert disclosures.missing_markers(r.text, "preview") == []
    assert leads(session) == [] and submissions(session) == []


@pytest.mark.parametrize("over", [{"full_name": ""}, {"state": "Texas"}, {"segment": "nonsense"},
                                  {"credit_range": "great"}, {"segment": None}])
def test_other_bad_input_never_gives_a_500(client, session, over):
    r = apply(client, "/programs/dscr-rental", **over)
    assert r.status_code == 422 and 'class="err"' in r.text
    assert leads(session) == []


def test_unknown_source_page_still_works(client, session):
    assert apply(client, "/somewhere-else").status_code == 303
    assert leads(session)[0].source == "site:/"
    assert apply(client, "/x", email="bad").status_code == 422


# -- calculator math -----------------------------------------------------------------------------
@pytest.mark.parametrize("args,expected", [
    ((300000, 7, 30), "1995.91"),
    ((300000, 7, 30, True), "1750.00"),
    ((120000, 0, 10), "1000.00"),
    (("$250,000", "6.5", "15"), "2177.77"),
    ((Decimal("100000"), 0, 30, True), "0.00"),
])
def test_monthly_payment(args, expected):
    assert calc.monthly_payment(*args) == Decimal(expected)


def test_dscr_and_pitia():
    assert calc.dscr(2500, 2000) == Decimal("1.25")
    assert calc.dscr(0, 2000) == Decimal("0.00")
    assert calc.dscr(1000, 3) == Decimal("333.33")
    # 1000 a month interest only + 1200 / 12 taxes + 600 / 12 insurance + 50 HOA
    assert calc.pitia(200000, 6, 30, 1200, 600, 50, interest_only=True) == Decimal("1200.00")
    assert calc.pitia(120000, 0, 10) == Decimal("1000.00")
    assert calc.dscr(2500, calc.pitia(120000, 0, 10, 12000, 0, 0)) == Decimal("1.25")


def test_rounding_is_half_up_at_the_end_only():
    assert calc.money(Decimal("2.675")) == Decimal("2.68")
    assert calc.dscr(1, 8) == Decimal("0.13")  # 0.125 rounds up
    assert calc.monthly_payment(100, 12, 1, True) == Decimal("1.00")


def test_fix_and_flip():
    out = calc.fix_and_flip(purchase=200000, rehab=50000, arv=350000, loan_to_cost_pct=90, months=6,
                            annual_rate_pct=12, closing_cost_pct=2)
    assert out["total_cost"] == Decimal("250000.00")
    assert out["loan_amount"] == Decimal("225000.00")
    assert out["closing_costs"] == Decimal("4000.00")
    assert out["cash_needed"] == Decimal("29000.00")       # 250000 - 225000 + 4000
    assert out["holding_interest"] == Decimal("13500.00")  # 225000 * 12 / 1200 * 6
    assert out["profit_estimate"] == Decimal("82500.00")   # 350000 - 250000 - 4000 - 13500
    assert out["arv_ratio_pct"] == Decimal("71.43") and out["loan_to_arv_pct"] == Decimal("64.29")
    assert calc.fix_and_flip(200000, 50000, 240000, 100, 12, 0, 0)["profit_estimate"] == Decimal("-10000.00")


def test_cash_to_close():
    out = calc.cash_to_close(400000, 20, 3, 2000)
    assert out == {"down_payment": Decimal("80000.00"), "closing_costs": Decimal("12000.00"),
                   "credits": Decimal("2000.00"), "cash_to_close": Decimal("90000.00"),
                   "loan_amount": Decimal("320000.00")}
    assert calc.cash_to_close(100000, 0, 0, 0)["cash_to_close"] == Decimal("0.00")
    assert calc.cash_to_close(100000, 0, 1, 1000)["cash_to_close"] == Decimal("0.00")


@pytest.mark.parametrize("call", [
    lambda: calc.monthly_payment(0, 7, 30), lambda: calc.monthly_payment(-5, 7, 30),
    lambda: calc.monthly_payment(1000, -1, 30), lambda: calc.monthly_payment(1000, 31, 30),
    lambda: calc.monthly_payment(1000, 7, 0), lambda: calc.monthly_payment(1000, 7, 51),
    lambda: calc.monthly_payment(1000, 7, "2.51"), lambda: calc.monthly_payment("abc", 7, 30),
    lambda: calc.monthly_payment("", 7, 30), lambda: calc.monthly_payment("NaN", 7, 30),
    lambda: calc.monthly_payment("Infinity", 7, 30), lambda: calc.monthly_payment(True, 7, 30),
    lambda: calc.monthly_payment(None, 7, 30), lambda: calc.monthly_payment("1e30", 7, 30),
    lambda: calc.dscr(1000, 0), lambda: calc.dscr(-1, 100),
    lambda: calc.pitia(1000, 7, 30, -1), lambda: calc.fix_and_flip(1, 0, 0, 90, 6, 10, 2),
    lambda: calc.fix_and_flip(1, 0, 1, 101, 6, 10, 2), lambda: calc.fix_and_flip(1, 0, 1, 90, 0, 10, 2),
    lambda: calc.cash_to_close(100000, 101, 3), lambda: calc.cash_to_close(100000, 20, 3, 100001),
])
def test_invalid_input_raises_value_error(call):
    with pytest.raises(ValueError):
        call()


def test_calculator_page_renders_a_result_without_javascript(client):
    r = client.post("/calculators/payment", data={"principal": "$300,000", "rate": "7", "years": "30"})
    assert r.status_code == 200 and "$1,995.91" in r.text
    assert 'value="$300,000"' in r.text and disclosures.missing_markers(r.text, "preview") == []
    r = client.post("/calculators/payment", data={"principal": "300000", "rate": "7", "years": "30",
                                                  "interest_only": "on"})
    assert "$1,750.00" in r.text and "checked" in r.text
    r = client.post("/calculators/dscr", data={"rent": "2500", "principal": "120000", "rate": "0", "years": "10"})
    assert "1.25" in r.text and "$1,000.00" in r.text
    r = client.post("/calculators/fix-and-flip", data={"purchase": "200000", "rehab": "50000", "arv": "350000",
                                                       "ltc": "90", "months": "6", "rate": "12", "closing": "2"})
    assert "$82,500.00" in r.text and "71.43%" in r.text
    r = client.post("/calculators/cash-to-close", data={"price": "400000", "down": "20", "closing": "3"})
    assert "$92,000.00" in r.text


@pytest.mark.parametrize("name,data", [
    ("payment", {"principal": "300000", "rate": "99", "years": "30"}),
    ("payment", {"principal": "abc", "rate": "7", "years": "30"}),
    ("payment", {}),
    ("dscr", {"rent": "1", "principal": "1", "rate": "1", "years": "1", "taxes": "-5"}),
])
def test_calculator_page_shows_an_error_for_bad_input(client, name, data):
    r = client.post(f"/calculators/{name}", data=data)
    assert r.status_code == 422 and 'class="err"' in r.text and "Result" not in r.text
    assert disclosures.missing_markers(r.text, "preview") == []


def test_calculator_post_to_unknown_name_is_404(client):
    assert client.post("/calculators/nope", data={}).status_code == 404
    assert client.post("/api/calc/nope", json={}).status_code == 404


def test_json_endpoint_matches_the_functions(client):
    r = client.post("/api/calc/payment", json={"principal": 300000, "rate": 7, "years": 30})
    assert r.status_code == 200
    assert r.json()["result"]["monthly_payment"] == str(calc.monthly_payment(300000, 7, 30))
    r = client.post("/api/calc/dscr", json={"rent": 2500, "principal": 120000, "rate": 0, "years": 10})
    assert r.json()["result"] == {"monthly_pitia": "1000.00", "dscr": "2.50"}
    r = client.post("/api/calc/cash-to-close", json={"price": "400000", "down": 20, "closing": 3})
    assert r.json()["result"]["cash_to_close"] == "92000.00"
    flip = {"purchase": 200000, "rehab": 50000, "arv": 350000, "ltc": 90, "months": 6, "rate": 12, "closing": 2}
    assert r.status_code == 200 and client.post("/api/calc/fix-and-flip", json=flip).json()["result"] == {
        k: str(v) for k, v in calc.fix_and_flip(200000, 50000, 350000, 90, 6, 12, 2).items()}


@pytest.mark.parametrize("body", [{"principal": 0, "rate": 7, "years": 30}, {}, [1, 2], "x"])
def test_json_endpoint_rejects_bad_input_with_422(client, body):
    r = client.post("/api/calc/payment", json=body)
    assert r.status_code == 422 and "error" in r.json()
    assert client.post("/api/calc/payment", content=b"{not json").status_code == 422


# -- self-checks ---------------------------------------------------------------------------------
def check(name, site):
    return next(c for c in site.checks() if c.name == name)


def test_render_all_covers_every_page(session, company, site):
    pages = site.render_all(session, company.id)
    assert set(pages) == set(GET_PATHS) and all(pages.values())
    assert session.scalar(select(SiteView.id)) is None, "rendering for checks must not count as a view"


def test_checks_pass_on_a_healthy_site(session, company, site, registry):
    assert all(c.fn(session, T0).ok for c in site.checks())
    assert sentinel.run_checks(session, registry, T0)["escalated"] == 0


def test_pages_missing_disclosures_fails_without_a_remedy_and_escalates(session, company, site, registry, monkeypatch):
    c = check("pages_missing_disclosures", site)
    assert c.remedy is None
    monkeypatch.setattr(disclosures, "footer_html", lambda s, cid: "<footer></footer>")
    result = c.fn(session, T0)
    assert not result.ok and "/programs/dscr-rental" in result.detail and "equal-housing" in result.detail
    out = sentinel.run_checks(session, registry, T0)
    assert out["escalated"] >= 1
    assert session.scalars(select(Task).where(Task.pod == "site")).all()
    assert session.scalars(select(Fault).where(Fault.check_name == "pages_missing_disclosures",
                                               Fault.resolved_at.is_(None))).one().escalated


def test_pages_missing_the_preview_marker_are_caught(session, company, site, monkeypatch):
    monkeypatch.setattr(disclosures, "banner_html", lambda s, cid: "")
    assert not check("pages_missing_disclosures", site).fn(session, T0).ok


def test_forms_broken_catches_a_bad_field_and_falls_back_to_the_plain_form(session, company, site, registry,
                                                                           client, monkeypatch):
    bad = [("fullname" if f[0] == "full_name" else f[0], *f[1:]) for f in render.FULL_FIELDS]
    monkeypatch.setattr(render, "FULL_FIELDS", bad)
    c = check("forms_broken", site)
    result = c.fn(session, T0)
    assert not result.ok and "fullname" in result.detail
    assert 'data-form-kind="program"' in client.get("/programs/dscr-rental").text

    out = sentinel.run_checks(session, registry, T0)
    assert out["auto_corrected"] == 1 and out["escalated"] == 0
    session.expire_all()
    assert get_setting(session, company.id, "site_form_fallback") is True
    assert c.fn(session, T0).ok

    text = client.get("/programs/dscr-rental").text
    assert 'data-form-kind="plain"' in text
    names = scan_forms(text)[0]["names"]
    assert {"full_name", "email", "phone", "state", "segment", "consent_email", "consent_sms", "website",
            "source"} <= names
    assert not {"message", "credit_range", "purpose"} & names
    assert re.findall(r'<input type="checkbox"[^>]*>', text) and "checked" not in "".join(
        re.findall(r'<input type="checkbox"[^>]*>', text))
    assert disclosures.missing_markers(text, "preview") == []


def test_the_plain_form_still_creates_a_lead(client, session, company):
    set_setting(session, company.id, "site_form_fallback", True)
    session.commit()
    r = client.post("/apply", data={**LEAD, "segment": "investor", "source": "site:/programs/bridge",
                                    "consent_email": "on"}, follow_redirects=False)
    assert r.status_code == 303
    [lead] = leads(session)
    assert (lead.segment, lead.source) == ("investor", "site:/programs/bridge")
    bad = client.post("/apply", data={**LEAD, "email": "x", "segment": "investor", "source": "site:/investor"})
    assert bad.status_code == 422 and 'data-form-kind="plain"' in bad.text and "Enter a valid email" in bad.text


def test_forms_broken_catches_a_missing_route_and_a_prechecked_consent_box(session, company, site, monkeypatch):
    c = check("forms_broken", site)
    monkeypatch.setattr(site, "known_routes", frozenset())
    assert "not served" in c.fn(session, T0).detail
    monkeypatch.undo()
    original = render.lead_form
    monkeypatch.setattr(render, "lead_form", lambda *a, **k: original(*a, **k).replace(
        'name="consent_sms" value="on"', 'name="consent_sms" value="on" checked'))
    assert "checked by default" in c.fn(session, T0).detail


def test_the_app_registers_its_real_routes_with_the_pod(client, site):
    assert ("POST", "/apply") in site.known_routes and ("GET", "/programs/{key}") in site.known_routes
    assert site._route_exists("POST", "/calculators/dscr") and not site._route_exists("POST", "/nowhere")


# -- views and the weekly review -----------------------------------------------------------------
def test_page_views_are_recorded_for_known_pages_only(client, session):
    client.get("/programs/dscr-rental")
    client.get("/programs/dscr-rental")
    client.get("/programs/nope")
    rows = session.scalars(select(SiteView)).all()
    assert [r.path for r in rows] == ["/programs/dscr-rental"] * 2
    assert rows[0].at == T0


def test_weekly_review_reports_conversion_and_proposes_fixes(session, company, site, registry):
    now = T0 + timedelta(days=1)
    for path, n in (("/programs/dscr-rental", 120), ("/programs/bridge", 150), ("/calculators/dscr", 300),
                    ("/programs/fha", 20)):
        session.add_all(SiteView(company_id=company.id, path=path, at=T0) for _ in range(n))
    session.add(SiteView(company_id=company.id, path="/programs/old", at=T0 - timedelta(days=30)))
    session.commit()
    for i in range(3):
        registry.get("capture").submit(session, company.id, LeadIn(
            **LEAD | {"email": f"p{i}@example.com"}, segment="investor", source="site:/programs/dscr-rental"))
    registry.get("capture").submit(session, company.id, LeadIn(
        **LEAD | {"email": "bot@example.com"}, segment="investor", source="site:/programs/dscr-rental",
        website="spam"))
    session.commit()
    findings = site.optimize(session, now)
    [conv] = [f for f in findings if f["kind"] == "conversion_by_page"]
    rows = {r["path"]: r for r in conv["rows"]}
    assert rows["/programs/dscr-rental"] == {"path": "/programs/dscr-rental", "views": 120, "leads": 3,
                                             "conversion_pct": 2.5}
    assert rows["/programs/bridge"]["leads"] == 0 and "/programs/old" not in rows
    proposals = [f["path"] for f in findings if f["kind"] == "proposal"]
    assert proposals == ["/programs/bridge"], "needs 100 views, no leads, and a form on the page"


def test_each_submission_records_the_consent_wording_it_showed(factory, registry, session, company):
    from fastapi.testclient import TestClient as _Client

    from tmap.app import create_app as _create_app
    from tmap.pods.capture.pod import LeadSubmission

    client = _Client(_create_app(factory, registry))
    form = {"full_name": "Pat Example", "email": "pat@example.com", "state": "TX", "segment": "investor",
            "source": "site:/programs/dscr-rental", "consent_sms": "on"}
    page = client.get("/programs/dscr-rental").text
    assert 'name="consent_version" value="email:draft;sms:draft"' in page
    client.post("/apply", data={**form, "consent_version": "email:draft;sms:draft"}, follow_redirects=False)

    compliance = registry.get("compliance")
    compliance.publish_wording(session, company.id, "consent_sms", "Approved text wording. Reply STOP.",
                               approved_by="Counsel A")
    session.commit()
    assert 'value="email:draft;sms:1"' in client.get("/programs/dscr-rental").text
    # A form shown before publication still records the draft it displayed.
    client.post("/apply", data={**form, "email": "b@example.com", "consent_version": "email:draft;sms:draft"},
                follow_redirects=False)
    # A made-up version is not trusted: the version current now is recorded.
    client.post("/apply", data={**form, "email": "c@example.com", "consent_version": "email:9;sms:99"},
                follow_redirects=False)
    session.expire_all()
    got = [s.consent_text_version for s in session.scalars(select(LeadSubmission).order_by(LeadSubmission.id))]
    assert got == ["email:draft;sms:draft", "email:draft;sms:draft", "email:draft;sms:1"]
