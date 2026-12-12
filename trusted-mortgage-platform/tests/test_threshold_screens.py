from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from tmap.kernel.models import AuditLog, Company
from tmap.pods.disclosures.pod import Apor, RegThreshold
from tmap.pods.disclosures.qm import THRESHOLD_KEYS

from .test_admin_screens import csrf, login, new_client
from .test_underwriting_screens import make_user

THRESHOLDS = "/admin/compliance/thresholds"
APOR = "/admin/compliance/apor"
SOURCE = "CFPB final rule published in the Federal Register"
FIRST_KEY = next(iter(THRESHOLD_KEYS))


def post(client, path, **fields):
    return client.post(path, data={"csrf_token": csrf(client), **fields})


@pytest.fixture
def staff(client, owner):
    login(client, owner)
    return client


def threshold_fields(**extra):
    return {"key": FIRST_KEY, "year": "2026", "amount": "$128,000.00", "source": SOURCE, **extra}


def apor_fields(**extra):
    return {"effective_on": "2026-12-03", "product": "fixed", "term_years": "30", "rate_pct": "6.375",
            "source": "FFIEC rate spread table, week of 2026-12-03", **extra}


def thresholds(session):
    session.expire_all()
    return session.scalars(select(RegThreshold).order_by(RegThreshold.id)).all()


def apors(session):
    session.expire_all()
    return session.scalars(select(Apor).order_by(Apor.id)).all()


# -- thresholds ----------------------------------------------------------------------------------------------
def test_the_page_lists_every_key_and_warns_about_the_missing_ones(staff):
    r = staff.get(THRESHOLDS)
    assert r.status_code == 200
    assert f"{len(THRESHOLD_KEYS)} not verified for 2026" in r.text and 'role="alert"' in r.text
    for key, label in THRESHOLD_KEYS.items():
        assert label in r.text and f"({key})" in r.text
    assert "Not set" in r.text and "Set a threshold" in r.text and f'action="{THRESHOLDS}"' in r.text
    assert "Compliance" in staff.get("/admin/compliance").text and THRESHOLDS in staff.get("/admin/compliance").text


def test_saving_a_threshold_shows_value_source_and_who(staff, session):
    r = post(staff, THRESHOLDS, **threshold_fields())
    assert r.status_code == 303 and r.headers["location"] == THRESHOLDS + "?msg=threshold"
    page = staff.get(r.headers["location"]).text
    assert "Threshold saved." in page and "$128,000.00" in page and SOURCE in page
    assert "owner@example.com" in page and f"{len(THRESHOLD_KEYS) - 1} not verified for 2026" in page
    row = thresholds(session)[0]
    assert (row.key, row.year, row.amount_cents, row.verified_by) == (FIRST_KEY, 2026, 128_000_00, "owner@example.com")
    logged = session.scalars(select(AuditLog).where(AuditLog.action == "threshold_verified")).one()
    assert logged.after["to"] == 128_000_00


def test_saving_again_replaces_the_value_and_a_full_year_clears_the_warning(staff, session):
    for key in THRESHOLD_KEYS:
        assert post(staff, THRESHOLDS, **threshold_fields(key=key)).status_code == 303
    page = staff.get(THRESHOLDS).text
    assert f"All {len(THRESHOLD_KEYS)} thresholds are verified for 2026." in page and "not verified" not in page
    assert "Not set" not in page
    post(staff, THRESHOLDS, **threshold_fields(amount="130461"))
    rows = thresholds(session)
    assert len(rows) == len(THRESHOLD_KEYS) and rows[0].amount_cents == 130_461_00


def test_other_years_are_listed_and_only_this_year_is_flagged(staff, session):
    post(staff, THRESHOLDS, **threshold_fields(year="2025", amount="124331"))
    page = staff.get(THRESHOLDS).text
    assert "<h2>2026</h2>" in page and "<h2>2025</h2>" in page and "$124,331.00" in page
    assert page.index("<h2>2026</h2>") < page.index("<h2>2025</h2>")
    assert f"{len(THRESHOLD_KEYS)} not verified for 2026" in page
    assert page.split("<h2>2025</h2>")[1].split("</table>")[0].count('class="overdue"') == 0


def test_bad_thresholds_are_refused_and_nothing_is_written(staff, session):
    for bad in ({"key": ""}, {"key": "made_up"}, {"year": ""}, {"year": "abc"}, {"year": "2013"}, {"year": "2028"},
                {"year": "-1"}, {"amount": ""}, {"amount": "abc"}, {"amount": "0"}, {"amount": "-5"},
                {"amount": "1" * 30}, {"amount": "99999999999999"}, {"source": ""}, {"source": "short"},
                {"source": "s" * 301}):
        r = post(staff, THRESHOLDS, **threshold_fields(**bad))
        assert r.status_code == 400 and 'role="alert"' in r.text, bad
    assert thresholds(session) == []
    assert session.scalars(select(AuditLog).where(AuditLog.action == "threshold_verified")).all() == []
    assert "Source must be at least 10 characters" in post(staff, THRESHOLDS, **threshold_fields(source="short")).text


def test_text_is_escaped(staff, session):
    post(staff, THRESHOLDS, **threshold_fields(source="<script>alert(1)</script> notice 2026"))
    page = staff.get(THRESHOLDS).text
    assert "<script>alert" not in page and "&lt;script&gt;alert(1)&lt;/script&gt; notice 2026" in page


def test_viewer_can_read_but_not_change_thresholds(client, session, viewer):
    login(client, viewer)
    r = client.get(THRESHOLDS)
    assert r.status_code == 200 and "Set a threshold" not in r.text and "not verified" in r.text
    assert post(client, THRESHOLDS, **threshold_fields()).status_code == 403
    assert thresholds(session) == []


def test_a_processor_cannot_change_thresholds_or_rates(factory, session, company, registry):
    proc = make_user(session, company, registry, "proc@example.com", "processor")
    c = new_client(factory, registry)
    login(c, proc)
    assert c.get(THRESHOLDS).status_code == 200 and c.get(APOR).status_code == 200
    assert "<form" not in c.get(APOR).text.split("</nav>")[-1].replace('action="/admin/sign-out"', "")
    assert post(c, THRESHOLDS, **threshold_fields()).status_code == 403
    assert post(c, APOR, **apor_fields()).status_code == 403
    assert thresholds(session) == [] and apors(session) == []


def test_csrf_is_required(staff, session):
    for path, data in ((THRESHOLDS, threshold_fields()), (APOR, apor_fields())):
        assert staff.post(path, data=data).status_code == 403
        assert staff.post(path, data={"csrf_token": "wrong", **data}).status_code == 403
    assert thresholds(session) == [] and apors(session) == []


def test_signed_out_is_sent_to_sign_in(factory, registry, staff):
    anon = new_client(factory, registry)
    for path in (THRESHOLDS, APOR):
        assert anon.get(path).headers["location"] == "/admin/sign-in"
        assert anon.post(path, data={}).headers["location"] == "/admin/sign-in"


def test_another_companys_figures_are_not_shown_or_counted(staff, session, company):
    other = Company(slug="other", name="Other")
    session.add(other)
    session.commit()
    session.add(RegThreshold(company_id=other.id, key=FIRST_KEY, year=2026, amount_cents=1_00, source="x" * 12,
                             verified_by="boss@other.example", verified_at=company.created_at))
    session.add(Apor(company_id=other.id, effective_on=date(2026, 12, 3), product="fixed", term_years=30,
                     rate_pct="9.999", source="elsewhere", entered_by="boss@other.example"))
    session.commit()
    page = staff.get(THRESHOLDS).text
    assert "boss@other.example" not in page and f"{len(THRESHOLD_KEYS)} not verified for 2026" in page
    assert "boss@other.example" not in staff.get(APOR).text and "0 rate(s)" in staff.get(APOR).text
    assert post(staff, APOR, **apor_fields()).status_code == 303 and len(apors(session)) == 2


# -- APOR ----------------------------------------------------------------------------------------------------
def test_the_apor_page_starts_empty_with_a_form(staff):
    r = staff.get(APOR)
    assert r.status_code == 200 and "0 rate(s). Page 1 of 1." in r.text and "Nothing to show." in r.text
    assert "Add a rate" in r.text and f'action="{APOR}"' in r.text


def test_adding_a_rate_lists_it_and_the_pod_uses_it(staff, session, registry, company):
    r = post(staff, APOR, **apor_fields())
    assert r.status_code == 303 and r.headers["location"] == APOR + "?msg=apor"
    page = staff.get(r.headers["location"]).text
    assert "Rate added." in page and "6.375%" in page and "Fixed rate" in page and "Thu Dec 03, 2026" in page
    assert "FFIEC rate spread table" in page and "owner@example.com" in page and "1 rate(s)" in page
    row = apors(session)[0]
    assert (row.effective_on, row.product, row.term_years, row.rate_pct) == (date(2026, 12, 3), "fixed", 30, "6.375")
    got = registry.get("disclosures").apor_for(session, company.id, rate_set_on=date(2026, 12, 7), product="fixed",
                                               term_years=30)
    assert got == Decimal("6.375")


def test_rates_are_listed_most_recent_first(staff, session):
    for day, rate in (("2026-11-19", "6.100"), ("2026-12-03", "6.375"), ("2026-11-26", "6.250")):
        post(staff, APOR, **apor_fields(effective_on=day, rate_pct=rate))
    page = staff.get(APOR).text
    assert page.index("6.375%") < page.index("6.25%") < page.index("6.1%")  # stored as published, no padding
    post(staff, APOR, **apor_fields(product="variable", term_years="5", rate_pct="5.9"))
    page = staff.get(APOR).text
    assert "Adjustable rate" in page and "5.9%" in page and page.index("6.375%") < page.index("6.25%")


def test_the_list_is_paginated_by_fifty(staff, session, company):
    start = date(2020, 1, 2)
    for n in range(120):
        session.add(Apor(company_id=company.id, effective_on=date.fromordinal(start.toordinal() + 7 * n),
                         product="fixed", term_years=30, rate_pct="6.5", source="seed", entered_by="seed"))
    session.commit()
    first = staff.get(APOR).text
    assert "120 rate(s). Page 1 of 3." in first and first.count("<tr>") == 50 + 1 and "Older" in first
    assert "Newer" not in first
    last_day = date.fromordinal(start.toordinal() + 7 * 119)
    assert f"{last_day:%a %b %d, %Y}" in first
    third = staff.get(APOR + "?page=3").text
    assert "Page 3 of 3." in third and third.count("<tr>") == 20 + 1 and "Older" not in third and "Newer" in third
    assert f"{start:%a %b %d, %Y}" in third
    for odd in ("0", "9", "abc", "-1", ""):
        assert staff.get(APOR + f"?page={odd}").status_code == 200
    assert "Page 3 of 3." in staff.get(APOR + "?page=9").text and "Page 1 of 3." in staff.get(APOR + "?page=abc").text


def test_bad_rates_are_refused_with_friendly_messages_and_nothing_is_written(staff, session):
    expected = {"effective_on": ("", "2026-13-45", "not a date", "2009-12-31", "2027-06-01"),
                "product": ("", "balloon"), "term_years": ("", "0", "51", "abc", "-3", "2.5"),
                "rate_pct": ("", "0", "0.0", "25", "25.5", "-1", "abc", "NaN", "Infinity", "1e1", "6.12345",
                             "100", "6,5", " "),
                "source": ("", "   ")}
    for field, values in expected.items():
        for bad in values:
            r = post(staff, APOR, **apor_fields(**{field: bad}))
            assert r.status_code == 400 and 'role="alert"' in r.text, (field, bad)
            assert "Traceback" not in r.text
    assert apors(session) == []
    assert "more than 0 and under 25" in post(staff, APOR, **apor_fields(rate_pct="30")).text
    assert "Term" in post(staff, APOR, **apor_fields(term_years="99")).text
    assert "real date" in post(staff, APOR, **apor_fields(effective_on="2026-02-30")).text


def test_the_rate_limits_are_accepted(staff, session):
    for rate, term in (("0.0001", "1"), ("24.9999", "50"), ("7", "15")):
        r = post(staff, APOR, **apor_fields(rate_pct=rate, term_years=term, effective_on="2026-12-10"))
        assert r.status_code == 303, rate
    assert len(apors(session)) == 3


def test_a_second_rate_for_the_same_week_product_and_term_is_refused(staff, session):
    assert post(staff, APOR, **apor_fields()).status_code == 303
    r = post(staff, APOR, **apor_fields(rate_pct="7.1"))
    assert r.status_code == 400 and "already has a rate" in r.text
    assert post(staff, APOR, **apor_fields(term_years="15")).status_code == 303
    assert len(apors(session)) == 2


def test_rate_text_is_escaped(staff, session):
    post(staff, APOR, **apor_fields(source="<b>FFIEC</b> & co table"))
    page = staff.get(APOR).text
    assert "<b>FFIEC</b>" not in page and "&lt;b&gt;FFIEC&lt;/b&gt; &amp; co table" in page


def test_viewer_can_read_rates_but_not_add(client, session, viewer):
    login(client, viewer)
    r = client.get(APOR)
    assert r.status_code == 200 and "Add a rate" not in r.text
    assert post(client, APOR, **apor_fields()).status_code == 403 and apors(session) == []
