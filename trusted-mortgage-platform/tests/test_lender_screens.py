from datetime import timedelta

import pytest
from sqlalchemy import select

from tmap.kernel.models import AuditLog, Company
from tmap.pods.lenders.pod import GuidelineTier, Program, is_usable

from .conftest import T0
from .test_admin_screens import csrf, login, new_client

SRC = "Rate sheet dated 2026-12-01, page 3"
DISAGREE = ("Old files disagreed, more conservative value kept. min_fico: wholesale.json=700, matrix.json=680; "
            "used 700 | max_ltv: wholesale.json=80, matrix.json=75; used 75")


def post(client, path, **fields):
    return client.post(path, data={"csrf_token": csrf(client), **fields})


@pytest.fixture
def lp(registry):
    return registry.get("lenders")


def make(session, lp, company, name, slug, programs=1, states=("TX",), rows="unverified", rules=None, at=T0):
    """A lender with `programs` programs, each with one guideline row in the given state."""
    lender = lp.add_lender(session, company.id, slug=slug, name=name, channels=["broker"], states=list(states),
                           actor="import")
    tiers = []
    for n in range(programs):
        program = lp.add_program(session, lender, key=f"p{n}", name=f"Program {n}", section="investor",
                                 product_type="dscr")
        tier = lp.add_guideline(session, program, rules or {"min_fico": 680, "max_ltv": 75, "loan_max": 1_000_000},
                                source="carried over: wholesale.json", actor="import")
        if rows in ("verified", "stale"):
            lp.verify(session, "guideline", tier.id, verified_by="Pat", source=SRC, now=at)
        if rows == "stale":
            tier.status = "stale"
        tiers.append(tier)
    session.commit()
    return lender, tiers


@pytest.fixture
def acme(session, lp, company):
    """Unverified, two programs, the first with a disagreement between the old files."""
    lender, tiers = make(session, lp, company, "Acme Lending", "acme", programs=2)
    tiers[0].rules = {**tiers[0].rules, "notes": DISAGREE}
    session.commit()
    return lender, tiers


def url(lender):
    return f"/admin/lenders/{lender.id}"


def vurl(lender, tier):
    return f"/admin/lenders/{lender.id}/guidelines/{tier.id}/verify"


def reload(session, model, pk):
    session.expire_all()
    return session.get(model, pk)


def test_queue_renders_columns_sorting_and_panel(signed_in, session, lp, company, acme):
    make(session, lp, company, "Beta Capital", "beta", programs=1, rows="verified", at=T0 - timedelta(days=80))
    make(session, lp, company, "Gamma Funding", "gamma", programs=3, rows="stale", at=T0 - timedelta(days=100))
    make(session, lp, company, "Delta Bank", "delta", programs=5, rows="verified", at=T0)
    r = signed_in.get("/admin/lenders")
    assert r.status_code == 200
    for text in ("Lender", "Channels", "Programs", "Verified programs", "Guideline rows verified", "Last verified",
                 "Next re-check due", "Re-check due in the next 14 days", "0 of 2", "1 of 1", "0 of 3",
                 "Overdue since 2026-11-27", "2026-12-17", "1 lender(s) already have stale rows"):
        assert text in r.text, text
    page = r.text.split("Verification queue")[1]
    # Needs-work lenders first, most programs first; the fully verified ones last.
    order = [page.index(n) for n in ("Gamma Funding</a></td>", "Acme Lending</a></td>", "Delta Bank</a></td>",
                                     "Beta Capital</a></td>")]
    assert order == sorted(order)
    panel = r.text.split("Verification queue")[0]
    assert "Beta Capital" in panel and "Delta Bank" not in panel and "Acme Lending" not in panel
    assert f"/admin/lenders/{acme[0].id}" in page
    assert '<li><a href="/admin/lenders" aria-current="page">Lenders</a></li>' in r.text  # nav link


def test_filters_search_and_state(signed_in, session, lp, company, acme):
    make(session, lp, company, "Beta Capital", "beta", states=("OK",), rows="verified")
    make(session, lp, company, "Gamma Funding", "gamma", rows="stale", at=T0 - timedelta(days=100))

    def names(query):
        text = signed_in.get("/admin/lenders" + query).text.split("Verification queue")[1]
        return {n for n in ("Acme Lending", "Beta Capital", "Gamma Funding") if f"{n}</a>" in text}
    assert names("") == {"Acme Lending", "Beta Capital", "Gamma Funding"}
    assert names("?status=unverified") == {"Acme Lending"}
    assert names("?status=verified") == {"Beta Capital"}
    assert names("?status=stale") == {"Gamma Funding"}
    assert names("?status=bogus") == {"Acme Lending", "Beta Capital", "Gamma Funding"}
    assert names("?q=beta") == {"Beta Capital"} and names("?q=%25") == set()
    assert names("?state=OK") == {"Beta Capital"} and names("?state=tx") == {"Acme Lending", "Gamma Funding"}
    assert names("?state=ZZ") == {"Acme Lending", "Beta Capital", "Gamma Funding"}
    assert names("?status=stale&state=OK") == set()


def test_the_queue_paginates_by_fifty(signed_in, session, lp, company):
    for n in range(55):
        lp.add_lender(session, company.id, slug=f"l{n:02}", name=f"Lender {n:02}", channels=["broker"],
                      states=["TX"], actor="t")
    session.commit()
    first = signed_in.get("/admin/lenders").text
    assert first.count("<tr><td><a") == 50 and "Page 1 of 2" in first and "page=2" in first
    second = signed_in.get("/admin/lenders?page=2").text
    assert second.count("<tr><td><a") == 5 and "Page 2 of 2" in second and "Previous" in second
    assert "Page 2 of 2" in signed_in.get("/admin/lenders?page=99").text
    assert "Page 1 of 2" in signed_in.get("/admin/lenders?page=abc").text


def test_detail_shows_figures_disagreement_gaps_and_forms(signed_in, session, acme):
    lender, tiers = acme
    r = signed_in.get(url(lender))
    assert r.status_code == 200
    for text in ("Acme Lending", "Program 0", "Program 1", "Unverified, not usable", "Gaps from the import",
                 "The two old files disagreed here", "wholesale.json=700, matrix.json=680", "Minimum credit score",
                 "Rate sheet dated 2027-01-04, page 3", "I checked every figure against the source",
                 "Verify all 1 row(s)", "Verify the whole program"):
        assert text in r.text, text
    assert 'name="min_fico" maxlength="14" inputmode="decimal" autocomplete="off" value="680"' in r.text
    assert 'name="max_ltv"' in r.text and 'value="75"' in r.text and 'name="loan_max"' in r.text
    assert f'action="{vurl(lender, tiers[0])}"' in r.text and f'action="{vurl(lender, tiers[1])}"' in r.text
    assert "1 row(s) were figures the two old files disagreed on" in r.text


def test_gaps_checklist_for_a_bare_lender(signed_in, session, lp, company):
    lender = lp.add_lender(session, company.id, slug="bare", name="Bare", channels=["broker"], states=[], actor="t")
    prog = lp.add_program(session, lender, key="x", name="No figures", section="investor", product_type="dscr")
    session.commit()
    page = signed_in.get(url(lender)).text
    assert "To do:</b> No states are listed" in page and "No guideline figures for: No figures." in page
    other = lp.add_lender(session, company.id, slug="empty", name="Empty", channels=["broker"], states=["TX"], actor="t")
    session.commit()
    assert "No program is mapped" in signed_in.get(url(other)).text and prog.id


def test_unmapped_products_from_the_import_are_listed(signed_in, session, company, acme):
    from tmap.kernel.models import audit
    audit(session, company_id=company.id, actor="import", entity="lender_import", entity_id="carryover",
          action="import", after={"unmapped_products": {"Crypto <b>Loan</b>": 2}})
    session.commit()
    page = signed_in.get(url(acme[0])).text
    assert "could not map 1 product name(s)" in page and "Crypto &lt;b&gt;Loan&lt;/b&gt;" in page


def test_verify_happy_path_makes_the_row_usable_for_90_days(signed_in, session, lp, company, acme):
    lender, tiers = acme
    r = post(signed_in, vurl(lender, tiers[0]), source=SRC, min_fico="680", max_ltv="75", loan_max="1,000,000")
    assert r.status_code == 303 and r.headers["location"] == url(lender) + "?msg=verified"
    row = reload(session, GuidelineTier, tiers[0].id)
    assert row.status == "verified" and row.verified_by == "owner@example.com" and row.source == SRC
    assert row.verified_at == T0 and is_usable(row, T0)
    assert is_usable(row, T0 + timedelta(days=90)) and not is_usable(row, T0 + timedelta(days=91))
    assert [t[2].id for t in lp.usable_tiers(session, company.id, T0)] == [tiers[0].id]
    page = signed_in.get(r.headers["location"]).text
    assert "Row verified." in page and "Re-check due</dt><dd>2027-03-07" in page
    audits = session.scalars(select(AuditLog).where(AuditLog.entity == "guideline", AuditLog.action == "verify")).all()
    assert [a.actor for a in audits] == ["owner@example.com"]
    assert reload(session, GuidelineTier, tiers[1].id).status == "unverified"


def test_corrected_figures_become_a_new_verified_version(signed_in, session, lp, company, acme):
    lender, tiers = acme
    r = post(signed_in, vurl(lender, tiers[0]), source=SRC, min_fico="700", max_ltv="70", loan_max="900000",
             max_ltc="", min_dscr="1.25")
    assert r.status_code == 303 and r.headers["location"].endswith("?msg=corrected")
    session.expire_all()
    old = session.get(GuidelineTier, tiers[0].id)
    new = session.scalars(select(GuidelineTier).where(GuidelineTier.program_id == old.program_id,
                                                      GuidelineTier.version == 2)).one()
    assert old.status == "retired" and new.status == "verified" and is_usable(new, T0)
    assert new.rules["min_fico"] == 700 and new.rules["loan_max"] == 900000 and new.rules["min_dscr"] == "1.25"
    assert "Corrected when verified by owner@example.com" in new.rules["notes"] and "min_fico 680 -> 700" in new.rules["notes"]
    log = session.scalars(select(AuditLog).where(AuditLog.action == "correct_on_verify")).one()
    assert log.actor == "owner@example.com" and log.before["rules"]["min_fico"] == 680 and log.before["replaces"] == old.id
    page = signed_in.get(r.headers["location"]).text
    assert "saved as a new version" in page and "version 2" in page


@pytest.mark.parametrize("bad", [
    {"source": ""}, {"source": "short"}, {"source": "         x         "}, {"source": "carried over: old.json file"},
    {"min_fico": "abc"}, {"min_fico": "100"}, {"min_fico": "700.5"}, {"max_ltv": "0"}, {"max_ltv": "101"},
    {"loan_min": "5000000"}, {"max_ltv": "NaN"}, {"min_dscr": "9"},
])
def test_a_bad_verification_is_refused_and_nothing_changes(signed_in, session, acme, bad):
    lender, tiers = acme
    r = post(signed_in, vurl(lender, tiers[0]), **{"source": SRC, "min_fico": "680", "max_ltv": "75", "loan_max": "1000000", **bad})
    assert r.status_code == 400 and 'role="alert"' in r.text, bad
    session.expire_all()
    assert session.scalars(select(GuidelineTier)).all().__len__() == 2
    assert session.get(GuidelineTier, tiers[0].id).status == "unverified"
    assert session.scalars(select(AuditLog).where(AuditLog.action.in_(["verify", "correct_on_verify"]))).all() == []


def test_a_refused_form_keeps_what_was_typed(signed_in, acme):
    lender, tiers = acme
    r = post(signed_in, vurl(lender, tiers[0]), source="short", min_fico="705", max_ltv="75")
    assert r.status_code == 400 and 'value="705"' in r.text and 'value="short"' in r.text
    assert "at least 10 characters" in r.text


def test_bulk_verify_needs_the_confirm_box_and_a_source(signed_in, session, acme):
    lender, tiers = acme
    purl = f"/admin/lenders/{lender.id}/programs/{tiers[0].program_id}/verify"
    for fields in ({"source": SRC}, {"source": SRC, "confirm": "no"}, {"confirm": "yes"},
                   {"confirm": "yes", "source": "too short"}):
        r = post(signed_in, purl, **fields)
        assert r.status_code == 400 and 'role="alert"' in r.text, fields
    assert reload(session, GuidelineTier, tiers[0].id).status == "unverified"
    r = post(signed_in, purl, source=SRC, confirm="yes")
    assert r.status_code == 303 and r.headers["location"] == url(lender) + "?msg=program"
    assert reload(session, GuidelineTier, tiers[0].id).status == "verified"
    assert reload(session, GuidelineTier, tiers[1].id).status == "unverified"  # another program is untouched
    assert post(signed_in, purl, source=SRC, confirm="yes").status_code == 400  # nothing left to verify
    page = signed_in.get(url(lender)).text
    assert page.count("Verify the whole program") == 1


def test_bulk_verify_covers_stale_rows_and_is_all_or_nothing(signed_in, session, lp, company):
    lender, tiers = make(session, lp, company, "Multi", "multi", programs=1)
    program = session.get(Program, tiers[0].program_id)
    lp.add_guideline(session, program, {"max_ltv": 60}, source="carried over: x.json", actor="t", name="second")
    stale = lp.add_guideline(session, program, {"max_ltv": 55}, source=SRC, actor="t", name="third")
    lp.verify(session, "guideline", stale.id, verified_by="Pat", source=SRC, now=T0 - timedelta(days=120))
    session.commit()
    purl = f"/admin/lenders/{lender.id}/programs/{program.id}/verify"
    assert post(signed_in, purl, source=SRC, confirm="yes").status_code == 303
    session.expire_all()
    assert {t.status for t in session.scalars(select(GuidelineTier))} == {"verified"}
    assert all(t.verified_at == T0 for t in session.scalars(select(GuidelineTier)))


def test_csrf_is_required(signed_in, session, acme):
    lender, tiers = acme
    purl = f"/admin/lenders/{lender.id}/programs/{tiers[0].program_id}/verify"
    for path in (vurl(lender, tiers[0]), purl):
        data = {"source": SRC, "confirm": "yes", "min_fico": "680"}
        assert signed_in.post(path, data=data).status_code == 403
        assert signed_in.post(path, data={"csrf_token": "wrong", **data}).status_code == 403
    assert reload(session, GuidelineTier, tiers[0].id).status == "unverified"


def test_a_viewer_can_read_but_not_verify(client, session, viewer, acme):
    lender, tiers = acme
    login(client, viewer)
    r = client.get(url(lender))
    assert r.status_code == 200 and "Acme Lending" in r.text and "Minimum credit score" in r.text
    assert "can read this page but not verify" in r.text
    assert "<form" not in r.text.split("</nav>")[-1].replace('action="/admin/sign-out"', "")
    assert client.get("/admin/lenders").status_code == 200
    purl = f"/admin/lenders/{lender.id}/programs/{tiers[0].program_id}/verify"
    assert post(client, vurl(lender, tiers[0]), source=SRC).status_code == 403
    assert post(client, purl, source=SRC, confirm="yes").status_code == 403
    assert reload(session, GuidelineTier, tiers[0].id).status == "unverified"


def test_a_processor_reads_but_cannot_verify(client, session, company, registry, acme):
    from .test_underwriting_screens import make_user
    lender, tiers = acme
    login(client, make_user(session, company, registry, "proc@example.com", "processor"))
    assert client.get(url(lender)).status_code == 200
    assert post(client, vurl(lender, tiers[0]), source=SRC).status_code == 403


def test_signed_out_is_sent_to_sign_in(factory, registry, acme):
    anon = new_client(factory, registry)
    lender, tiers = acme
    assert anon.get("/admin/lenders").headers["location"] == "/admin/sign-in"
    assert anon.get(url(lender)).headers["location"] == "/admin/sign-in"
    assert anon.post(vurl(lender, tiers[0]), data={}).headers["location"] == "/admin/sign-in"


def test_another_companys_lender_is_not_found(signed_in, session, lp, acme):
    other = Company(slug="other", name="Other Co")
    session.add(other)
    session.commit()
    foreign, ftiers = make(session, lp, other, "Foreign Bank", "foreign")
    lender, tiers = acme
    assert signed_in.get(url(foreign)).status_code == 404
    assert post(signed_in, vurl(foreign, ftiers[0]), source=SRC).status_code == 404
    purl = f"/admin/lenders/{foreign.id}/programs/{ftiers[0].program_id}/verify"
    assert post(signed_in, purl, source=SRC, confirm="yes").status_code == 404
    # A row of another company cannot be reached through one of our own lenders either.
    assert post(signed_in, vurl(lender, ftiers[0]), source=SRC).status_code == 404
    assert post(signed_in, f"/admin/lenders/{lender.id}/programs/{ftiers[0].program_id}/verify",
                source=SRC, confirm="yes").status_code == 404
    assert signed_in.get("/admin/lenders/abc").status_code == 404
    assert "Foreign Bank" not in signed_in.get("/admin/lenders").text
    assert reload(session, GuidelineTier, ftiers[0].id).status == "unverified"


def test_everything_typed_or_imported_is_escaped(signed_in, session, lp, company):
    lender, tiers = make(session, lp, company, "<script>alert(1)</script> Bank", "evil")
    tiers[0].rules = {**tiers[0].rules, "notes": "<img src=x onerror=alert(2)>"}
    session.commit()
    assert "<script>alert(1)</script>" not in signed_in.get("/admin/lenders").text
    page = signed_in.get(url(lender)).text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    r = post(signed_in, vurl(lender, tiers[0]), source="<script>alert(3)</script> sheet", min_fico="abc<i>")
    assert r.status_code == 400 and "<script>alert(3)" not in r.text and "&lt;script&gt;alert(3)" in r.text
    ok = post(signed_in, vurl(lender, tiers[0]), source="<b>Rate sheet</b> of 2026-12-01", min_fico="680")
    assert ok.status_code == 303
    assert "<b>Rate sheet</b>" not in signed_in.get(url(lender)).text
    assert "&lt;b&gt;Rate sheet&lt;/b&gt;" in signed_in.get(url(lender)).text


def test_a_stale_row_is_shown_and_can_be_rechecked(signed_in, session, lp, company):
    lender, tiers = make(session, lp, company, "Old Bank", "old", rows="stale", at=T0 - timedelta(days=100))
    page = signed_in.get(url(lender)).text
    assert "Stale, blocked until re-checked" in page and "Re-check due</dt><dd>2026-11-27" in page
    assert post(signed_in, vurl(lender, tiers[0]), source=SRC, min_fico="680", max_ltv="75",
                loan_max="1000000").status_code == 303
    row = reload(session, GuidelineTier, tiers[0].id)
    assert row.status == "verified" and row.verified_at == T0 and row.id == tiers[0].id
    assert "Fully verified" in signed_in.get("/admin/lenders?status=verified").text
    assert "Old Bank</a>" in signed_in.get("/admin/lenders?status=verified").text


def test_a_row_past_90_days_but_not_yet_flagged_counts_as_stale(signed_in, session, lp, company):
    lender, tiers = make(session, lp, company, "Lapsed Bank", "lapsed", rows="verified", at=T0 - timedelta(days=95))
    assert tiers[0].status == "verified"
    assert "Lapsed Bank</a>" in signed_in.get("/admin/lenders?status=stale").text
    assert "Stale, blocked until re-checked" in signed_in.get(url(lender)).text
