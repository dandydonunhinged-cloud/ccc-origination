import re
from datetime import date

import pytest
from sqlalchemy import select

from tmap.kernel.models import AuditLog, Company
from tmap.pods.intake.pod import LoanFile
from tmap.pods.reporting.pod import Demographics, HmdaRecord

from .test_admin_screens import csrf, login, new_client
from .test_disclosures import consumer_application
from .test_underwriting_screens import make_user


def page_url(loan):
    return f"/admin/loans/{loan.id}/hmda"


def post(client, path, **fields):
    return client.post(path, data={"csrf_token": csrf(client), **fields})


@pytest.fixture
def loan(session, registry, company):
    loan = consumer_application(session, registry, company)
    registry.get("intake").add_party(session, loan, role="co_borrower", full_name="Kay <Buyer>", actor="owner")
    session.commit()
    return loan


@pytest.fixture
def rp(registry):
    return registry.get("reporting")


@pytest.fixture
def staff(client, owner, loan):
    login(client, owner)
    return client


def parties(session, registry, loan):
    return registry.get("intake").parties(session, loan)


def action_fields(**extra):
    return {"action": "4", "action_date": "2026-12-20", "company_decided": "yes", **extra}


def demo_fields(party, **extra):
    fields = {"party_id": str(party.id), "ethnicity_2": "1", "race_5": "1", "sex": "2",
              "method_ethnicity": "2", "method_race": "2", "method_sex": "2"}
    fields.update(extra)
    return fields


def rec(session, rp, loan):
    session.expire_all()
    return rp.get(session, loan.id)


def demos(session):
    session.expire_all()
    return session.scalars(select(Demographics)).all()


def test_page_renders_the_record_and_the_forms(staff, loan):
    r = staff.get(page_url(loan))
    assert r.status_code == 200
    for text in ("Waiting for the funding channel", "Not recorded yet", "Record the action taken",
                 "Applicant demographics", "Applicant: Sam Buyer", "Co-applicant: Kay &lt;Buyer&gt;",
                 "No answers recorded yet.", "Debt-to-income ratio", "Hispanic or Latino"):
        assert text in r.text
    assert f'action="{page_url(loan)}/action"' in r.text and f'action="{page_url(loan)}/demographics"' in r.text
    assert "Kay <Buyer>" not in r.text
    assert page_url(loan) in staff.get(f"/admin/loans/{loan.id}").text


def test_recording_a_withdrawal_makes_it_reportable_and_shows_the_gaps(staff, session, rp, loan):
    r = post(staff, page_url(loan) + "/action", **action_fields())
    assert r.status_code == 303 and r.headers["location"] == page_url(loan) + "?msg=action"
    page = staff.get(r.headers["location"]).text
    assert "Action taken recorded." in page and "Application withdrawn by applicant" in page
    assert "Reportable" in page and "the company made the credit decision" in page
    assert "Ethnicity, race and sex for Sam Buyer" in page and "Ethnicity, race and sex for Kay &lt;Buyer&gt;" in page
    assert "Action taken</li>" not in page
    got = rec(session, rp, loan)
    assert got.status == "reportable" and got.action == 4 and got.action_date == date(2026, 12, 20)
    logged = session.scalars(select(AuditLog).where(AuditLog.action == "hmda_action")).all()
    assert [x.actor for x in logged] == ["owner@example.com"]


def test_the_lender_deciding_makes_it_not_reportable(staff, session, rp, loan):
    post(staff, page_url(loan) + "/action", **action_fields(company_decided="no"))
    got = rec(session, rp, loan)
    assert got.status == "not_reportable"
    page = staff.get(page_url(loan)).text
    assert "Not reportable" in page and "Nothing is required until the file is reportable." in page


def test_a_denial_needs_one_to_four_reasons(staff, session, rp, loan):
    url = page_url(loan) + "/action"
    r = post(staff, url, **action_fields(action="3"))
    assert r.status_code == 400 and 'role="alert"' in r.text and "one to four reasons" in r.text
    five = {f"reason_{k}": "1" for k in (1, 2, 3, 4, 5)}
    assert post(staff, url, **action_fields(action="3"), **five).status_code == 400
    assert post(staff, url, **action_fields(action="3", reason_9="1")).status_code == 400
    assert rec(session, rp, loan).action is None
    r = post(staff, url, **action_fields(action="3", reason_1="1", reason_3="1"))
    assert r.status_code == 303
    page = staff.get(r.headers["location"]).text
    assert "Application denied" in page and "Debt-to-income ratio, Credit history" in page
    assert rec(session, rp, loan).denial_reasons == [1, 3]


def test_a_bad_action_is_refused_and_nothing_is_written(staff, session, rp, loan):
    for bad in ({"action": ""}, {"action": "1"}, {"action": "6"}, {"action": "99"}, {"action": "x"},
                {"action_date": ""}, {"action_date": "2026-13-45"}, {"action_date": "2000-01-01"},
                {"company_decided": "maybe"}, {"company_decided": ""}, {"note": "n" * 201}):
        r = post(staff, page_url(loan) + "/action", **action_fields(**bad))
        assert r.status_code == 400 and 'role="alert"' in r.text, bad
    assert rec(session, rp, loan).action is None and rec(session, rp, loan).status == "pending_channel"
    assert session.scalars(select(AuditLog).where(AuditLog.action == "hmda_action")).all() == []


def test_demographics_are_saved_and_never_shown_or_echoed(staff, session, rp, registry, loan):
    sam, kay = parties(session, registry, loan)
    r = post(staff, page_url(loan) + "/demographics",
             **demo_fields(sam, ethnicity_other="Zxqtown origin", race_other="Zxqrace", race_21="1"))
    assert r.status_code == 303 and r.headers["location"] == page_url(loan) + "?msg=demographics"
    assert "?" in r.headers["location"] and r.headers["location"].count("=") == 1
    page = staff.get(r.headers["location"]).text
    assert "Answers recorded." in page and "Answers recorded 2026-12-07" in page and "by owner@example.com" in page
    row = demos(session)[0]
    assert row.party_id == sam.id and row.ethnicity == [2] and row.race == [5, 21] and row.sex == [2]
    assert row.ethnicity_other == "Zxqtown origin" and row.method_race == 2
    # nothing the applicant said is drawn back: no box is ticked, no field is filled in
    assert " checked" not in page and "Zxqtown" not in page and "Zxqrace" not in page
    assert "<option" in page and not re.search(r"<option[^>]* selected", page)
    # the other applicant is still outstanding, and saving again replaces rather than adds
    assert page.count("No answers recorded yet.") == 1
    post(staff, page_url(loan) + "/demographics", **demo_fields(sam, ethnicity_2="", ethnicity_3="1", race_5="",
                                                                race_6="1", sex="3"))
    again = demos(session)
    assert len(again) == 1 and again[0].ethnicity == [3] and again[0].race == [6] and again[0].sex == [3]
    logged = session.scalars(select(AuditLog).where(AuditLog.action == "hmda_demographics")).all()
    assert len(logged) == 2 and all("Zxq" not in str(x.after) for x in logged)
    assert kay.id not in {d.party_id for d in demos(session)}


def test_bad_demographics_are_refused_without_repeating_the_answers(staff, session, registry, loan):
    sam = parties(session, registry, loan)[0]
    url = page_url(loan) + "/demographics"
    cases = [
        demo_fields(sam, ethnicity_999="1"),                           # not a code
        demo_fields(sam, race_77="1"),
        demo_fields(sam, sex="9"),
        demo_fields(sam, ethnicity_3="1"),                             # "not provided" with another answer
        demo_fields(sam, race_1="1", race_2="1", race_3="1", race_21="1", race_22="1", race_4="1"),  # six
        {k: v for k, v in demo_fields(sam).items() if k != "sex"},      # no sex
        {k: v for k, v in demo_fields(sam).items() if k != "ethnicity_2"},   # no ethnicity
        demo_fields(sam, method_race="7"),
        demo_fields(sam, method_sex=""),
        demo_fields(sam, party_id="abc"),
        demo_fields(sam, party_id="99999"),
        demo_fields(sam, ethnicity_other="x" * 101),
        demo_fields(sam, ethnicity_2="", ethnicity_3="1", race_5="", race_6="1", sex="3", method_race="1"),
    ]
    for fields in cases:
        r = post(staff, url, **fields)
        assert r.status_code == 400 and 'role="alert"' in r.text, fields
        assert " checked" not in r.text and "999" not in r.text and "77" not in r.text.split("<form")[0]
        assert "?" not in r.text.split('role="alert"')[1].split("</p>")[0]
    assert demos(session) == []


def test_other_party_roles_cannot_be_given_demographics(staff, session, registry, loan):
    guarantor = registry.get("intake").add_party(session, loan, role="guarantor", full_name="Gus Guarantor",
                                                 actor="owner")
    session.commit()
    r = post(staff, page_url(loan) + "/demographics", **demo_fields(guarantor))
    assert r.status_code == 400 and "borrower and co-borrower only" in r.text
    assert "Gus Guarantor" not in staff.get(page_url(loan)).text.split("Applicant demographics")[1]
    assert demos(session) == []


def test_the_list_and_loan_file_pages_never_carry_the_answers(staff, session, registry, rp, loan):
    sam = parties(session, registry, loan)[0]
    post(staff, page_url(loan) + "/action", **action_fields())
    post(staff, page_url(loan) + "/demographics",
         **demo_fields(sam, ethnicity_other="Zxqtown origin", race_other="Zxqrace", race_22="1", sex="1"))
    labels = ("Not Hispanic or Latino", "Female", "Chinese", "White", "Zxqtown", "Zxqrace")
    for path in ("/admin/hmda?year=2026", "/admin/hmda", f"/admin/loans/{loan.id}", "/admin/loans", "/admin",
                 "/admin/compliance", "/admin/compensation", f"/admin/loans/{loan.id}/compensation"):
        r = staff.get(path)
        assert r.status_code == 200, path
        for text in labels:
            assert text not in r.text, (path, text)
    # the form on the HMDA page itself lists the choices but ticks none of them
    own = staff.get(page_url(loan)).text
    assert " checked" not in own and "Zxq" not in own
    # the CSV is the one other place the answers go, and it is owner only
    csv = staff.get("/admin/hmda/export?year=2026")
    assert csv.status_code == 200 and "2;22;1" not in csv.text and "applicant_race" in csv.text


def test_the_year_list_shows_status_and_missing_counts(staff, session, rp, registry, loan):
    page = staff.get("/admin/hmda?year=2026").text
    assert "1 record(s) for 2026: 0 reportable, 0 with data still missing." in page
    assert f'href="{page_url(loan)}"' in page and "Waiting for the funding channel" in page
    post(staff, page_url(loan) + "/action", **action_fields())
    page = staff.get("/admin/hmda?year=2026").text
    assert "1 reportable, 1 with data still missing" in page and "Application withdrawn by applicant" in page
    assert "<td>3</td>" in page      # two applicants' answers and the property ZIP code are still missing
    sam, kay = parties(session, registry, loan)
    for p in (sam, kay):
        post(staff, page_url(loan) + "/demographics", **demo_fields(p))
    page = staff.get("/admin/hmda?year=2026").text
    assert "1 reportable, 1 with data still missing" in page and "<td>1</td>" in page
    registry.get("intake").properties(session, loan)[0].zip = "75001"
    session.commit()
    page = staff.get("/admin/hmda?year=2026").text
    assert "1 reportable, 0 with data still missing" in page and "<td>0</td>" in page
    assert "0 record(s) for 2025" in staff.get("/admin/hmda?year=2025").text
    assert "1 record(s) for 2026" in staff.get("/admin/hmda").text
    for bad in ("abc", "1999", "20260", "", "-1"):
        r = staff.get(f"/admin/hmda?year={bad}")
        assert r.status_code == 400 and 'role="alert"' in r.text and "four-digit year" in r.text, bad


def test_the_download_is_an_attachment_for_the_owner_only(client, session, rp, registry, company, owner, viewer, loan):
    login(client, owner)
    sam, kay = parties(session, registry, loan)
    post(client, page_url(loan) + "/action", **action_fields(action="4"))
    for p in (sam, kay):
        post(client, page_url(loan) + "/demographics", **demo_fields(p))
    page = client.get("/admin/hmda?year=2026").text
    assert 'action="/admin/hmda/export"' in page and "Download 2026 as CSV" in page
    r = client.get("/admin/hmda/export?year=2026")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert r.headers["content-disposition"] == 'attachment; filename="hmda-2026.csv"'
    assert r.headers["cache-control"] == "no-store" and r.headers["x-content-type-options"] == "nosniff"
    lines = r.text.splitlines()
    assert lines[0].startswith("loan_file_id,application_date") and len(lines) == 2
    row = dict(zip(lines[0].split(","), lines[1].split(",")))
    assert row["loan_file_id"] == str(loan.id) and row["action_taken"] == "4" and row["applicant_race"] == "5"
    assert row["applicant_ethnicity"] == "2" and row["co_applicant_sex"] == "2"
    assert client.get("/admin/hmda/export?year=2027").text.count("\n") == 1
    assert client.get("/admin/hmda/export").headers["content-disposition"].endswith('hmda-2026.csv"')
    assert client.get("/admin/hmda/export?year=abc").status_code == 400
    logged = session.scalars(select(AuditLog).where(AuditLog.action == "hmda_export")).all()
    assert len(logged) == 3 and logged[0].after == {"year": 2026, "records": 1}


def test_a_viewer_and_a_processor_cannot_download(client, session, company, registry, viewer, loan):
    login(client, viewer)
    assert client.get("/admin/hmda/export?year=2026").status_code == 403
    assert "Download" not in client.get("/admin/hmda?year=2026").text
    assert client.get("/admin/hmda").status_code == 200


def test_a_processor_records_but_cannot_download(factory, session, company, registry, loan):
    proc = make_user(session, company, registry, "proc@example.com", "processor")
    c = new_client(factory, registry)
    login(c, proc)
    assert post(c, page_url(loan) + "/action", **action_fields()).status_code == 303
    assert post(c, page_url(loan) + "/demographics", **demo_fields(parties(session, registry, loan)[0])
                ).status_code == 303
    assert c.get("/admin/hmda/export?year=2026").status_code == 403
    assert "Download" not in c.get("/admin/hmda").text


def test_viewer_can_read_but_not_change(client, session, rp, registry, viewer, loan):
    login(client, viewer)
    r = client.get(page_url(loan))
    assert r.status_code == 200 and "Still missing" in r.text and "<form" not in r.text.split("</nav>")[-1].replace(
        'action="/admin/sign-out"', "")
    sam = parties(session, registry, loan)[0]
    assert post(client, page_url(loan) + "/action", **action_fields()).status_code == 403
    assert post(client, page_url(loan) + "/demographics", **demo_fields(sam)).status_code == 403
    assert rec(session, rp, loan).action is None and demos(session) == []
    assert client.get("/admin/hmda").status_code == 200


def test_csrf_is_required(staff, session, rp, registry, loan):
    sam = parties(session, registry, loan)[0]
    for path, data in (("action", action_fields()), ("demographics", demo_fields(sam))):
        assert staff.post(f"{page_url(loan)}/{path}", data=data).status_code == 403
        assert staff.post(f"{page_url(loan)}/{path}", data={"csrf_token": "wrong", **data}).status_code == 403
    assert rec(session, rp, loan).action is None and demos(session) == []


def test_signed_out_and_other_company(factory, registry, staff, session, rp, loan):
    anon = new_client(factory, registry)
    assert anon.get(page_url(loan)).headers["location"] == "/admin/sign-in"
    assert anon.get("/admin/hmda").headers["location"] == "/admin/sign-in"
    assert anon.get("/admin/hmda/export").headers["location"] == "/admin/sign-in"
    assert anon.post(page_url(loan) + "/action", data={}).headers["location"] == "/admin/sign-in"
    sam = parties(session, registry, loan)[0]
    other = Company(slug="other", name="Other")
    session.add(other)
    session.commit()
    session.get(LoanFile, loan.id).company_id = other.id
    session.get(HmdaRecord, loan.id).company_id = other.id
    session.commit()
    assert staff.get(page_url(loan)).status_code == 404
    assert post(staff, page_url(loan) + "/action", **action_fields()).status_code == 404
    assert post(staff, page_url(loan) + "/demographics", **demo_fields(sam)).status_code == 404
    assert staff.get("/admin/loans/99999/hmda").status_code == 404 and staff.get("/admin/loans/x/hmda").status_code == 404
    assert "0 record(s)" in staff.get("/admin/hmda?year=2026").text
    assert staff.get("/admin/hmda/export?year=2026").text.count("\n") == 1
    session.expire_all()
    assert rec(session, rp, loan).action is None and demos(session) == []


def test_an_originated_loan_has_no_action_form(staff, session, rp, registry, company):
    from .test_funding import sold_setup
    from datetime import timedelta
    from tmap.kernel import bus
    from .conftest import T0
    own, fp, inv, wl = sold_setup(session, registry, company)
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(days=7))
    page = staff.get(page_url(own)).text
    assert "Loan originated" in page and "its action is settled" in page and "Record the action taken" not in page
    assert post(staff, page_url(own) + "/action", **action_fields()).status_code == 400
    assert "Action taken</li>" not in page and "Ethnicity, race and sex for" in page
