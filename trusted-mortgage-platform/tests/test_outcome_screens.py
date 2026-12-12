import itertools
from datetime import timedelta

import pytest
from sqlalchemy import select

from tmap.kernel.db import freeze_clock
from tmap.kernel.models import AuditLog, Company, Event, Task
from tmap.pods.crm.pod import Contact, Lead
from tmap.pods.intake.pod import LoanFile

from .conftest import T0
from .test_admin_screens import csrf, login, new_client
from .test_funding import closed_loan
from .test_intake import lead_to_application

NOW = T0 + timedelta(days=1)
REASON = "Borrower found a cheaper lender"


def end_url(loan):
    return f"/admin/loans/{loan.id}/end"


def post(client, path, **fields):
    return client.post(path, data={"csrf_token": csrf(client), **fields})


def end(client, loan, outcome="withdrawn", reason=REASON, confirm="yes"):
    fields = {"outcome": outcome, "reason": reason}
    if confirm:
        fields["confirm"] = confirm
    return post(client, end_url(loan), **fields)


def sign_in(client, user):
    freeze_clock(NOW)
    login(client, user)
    return client


@pytest.fixture
def lead(session, registry, company):
    return lead_to_application(session, registry, company)


@pytest.fixture
def loan(session, lead):
    return session.scalars(select(LoanFile)).one()


@pytest.fixture
def staff(client, owner, loan):
    return sign_in(client, owner)


def fresh(session, model, row_id):
    session.expire_all()
    return session.get(model, row_id)


def test_open_file_shows_the_end_section(staff, loan):
    page = staff.get(f"/admin/loans/{loan.id}").text
    assert "End this file" in page and f'action="{end_url(loan)}"' in page
    for value in ("withdrawn", "denied", "incomplete"):
        assert f'name="outcome" value="{value}"' in page
    assert 'name="confirm"' in page and 'maxlength="500"' in page


@pytest.mark.parametrize("outcome", ["withdrawn", "denied", "incomplete"])
def test_each_outcome_ends_the_file_and_updates_the_lead(staff, session, lead, loan, outcome):
    r = end(staff, loan, outcome)
    assert r.status_code == 303 and r.headers["location"] == f"/admin/loans/{loan.id}?msg=ended_{outcome}"
    row = fresh(session, LoanFile, loan.id)
    assert (row.status, row.end_reason) == (outcome, REASON) and row.ended_at is not None
    assert session.scalars(select(Event).where(Event.type == "loan.ended")).one().payload["outcome"] == outcome
    assert session.scalars(select(AuditLog).where(AuditLog.entity == "loan_file", AuditLog.action == "ended")).one()
    # The bus ran inside the request, so the lead already knows.
    assert (fresh(session, Lead, lead.id).outcome, fresh(session, Lead, lead.id).outcome_reason) == (outcome, REASON)
    page = staff.get(r.headers["location"]).text
    assert f"This file ended as {outcome}" in page and REASON in page
    assert "End this file" not in page and "Mark complete" not in page and "Add a party" not in page
    assert "Reopen" not in page


def test_denial_message_mentions_the_notice_and_opens_a_task(staff, session, loan):
    page = staff.get(end(staff, loan, "denied").headers["location"]).text
    assert "adverse action notice is due within 30 days" in page and "a task has been opened" in page
    task = session.scalars(select(Task).where(Task.kind == "adverse_action_notice",
                                              Task.entity_id == str(loan.id))).one()
    assert task.done_at is None


def test_a_completed_file_can_be_ended(staff, session, loan):
    loan.status = "completed"
    session.commit()
    assert "End this file" in staff.get(f"/admin/loans/{loan.id}").text
    assert end(staff, loan, "incomplete").status_code == 303
    assert fresh(session, LoanFile, loan.id).status == "incomplete"


def test_validation_refuses_and_changes_nothing(staff, session, lead, loan):
    bad = ({"outcome": ""}, {"outcome": "funded"}, {"outcome": "bogus"}, {"reason": ""}, {"reason": "    "},
           {"reason": "no"}, {"reason": "x" * 501}, {"confirm": ""})
    for change in bad:
        fields = {"outcome": "denied", "reason": REASON, "confirm": "yes", **change}
        if fields["confirm"] == "":
            del fields["confirm"]
        r = post(staff, end_url(loan), **fields)
        assert r.status_code == 400 and 'role="alert"' in r.text, change
    row = fresh(session, LoanFile, loan.id)
    assert (row.status, row.ended_at, row.end_reason) == ("started", None, None)
    assert fresh(session, Lead, lead.id).outcome is None
    assert session.scalars(select(Event).where(Event.type == "loan.ended")).all() == []


def test_a_file_cannot_be_ended_twice(staff, session, loan):
    assert end(staff, loan, "withdrawn").status_code == 303
    r = end(staff, loan, "denied", reason="Changed our mind entirely")
    assert r.status_code == 400 and "already withdrawn" in r.text
    row = fresh(session, LoanFile, loan.id)
    assert (row.status, row.end_reason) == ("withdrawn", REASON)
    assert len(session.scalars(select(Event).where(Event.type == "loan.ended")).all()) == 1


def test_a_closed_loan_cannot_be_ended(client, owner, session, registry, company):
    closed = closed_loan(session, registry, company)
    sign_in(client, owner)
    page = client.get(f"/admin/loans/{closed.id}")
    assert page.status_code == 200
    r = end(client, closed)
    assert r.status_code == 400 and "rescission" in r.text
    assert fresh(session, LoanFile, closed.id).status != "withdrawn"


def test_a_funded_file_shows_a_banner_and_no_forms(client, owner, session, loan):
    loan.status, loan.ended_at = "funded", NOW
    session.commit()
    sign_in(client, owner)
    page = client.get(f"/admin/loans/{loan.id}").text
    assert "This file funded" in page
    assert "End this file" not in page and "Mark complete" not in page and "Set the loan request" not in page
    assert end(client, loan).status_code == 400
    assert fresh(session, LoanFile, loan.id).status == "funded"


def test_viewer_can_read_but_not_end(client, viewer, session, loan):
    sign_in(client, viewer)
    page = client.get(f"/admin/loans/{loan.id}")
    assert page.status_code == 200 and "End this file" not in page.text
    assert end(client, loan).status_code == 403
    assert fresh(session, LoanFile, loan.id).status == "started"


def test_csrf_is_required(staff, session, loan):
    data = {"outcome": "withdrawn", "reason": REASON, "confirm": "yes"}
    assert staff.post(end_url(loan), data=data).status_code == 403
    assert staff.post(end_url(loan), data={"csrf_token": "wrong", **data}).status_code == 403
    assert fresh(session, LoanFile, loan.id).status == "started"


def test_signed_out_and_other_company(factory, registry, staff, session, loan):
    anon = new_client(factory, registry)
    assert anon.post(end_url(loan), data={}).headers["location"] == "/admin/sign-in"
    other = Company(slug="other", name="Other")
    session.add(other)
    session.commit()
    session.get(LoanFile, loan.id).company_id = other.id
    session.commit()
    assert end(staff, loan).status_code == 404
    assert staff.get(f"/admin/loans/{loan.id}").status_code == 404
    assert fresh(session, LoanFile, loan.id).status == "started"


def test_the_reason_is_escaped_on_the_loan_and_lead_pages(staff, session, lead, loan):
    evil = '<script>alert("x")</script> & more'
    r = end(staff, loan, "denied", reason=evil)
    assert r.status_code == 303
    for url in (r.headers["location"], f"/admin/leads/{lead.id}"):
        page = staff.get(url).text
        assert "<script>alert" not in page and "&lt;script&gt;alert" in page


def test_the_lead_page_shows_the_outcome(staff, session, lead, loan):
    assert "Outcome" not in staff.get(f"/admin/leads/{lead.id}").text.split("</nav>")[-1].split("<h2>")[0]
    end(staff, loan, "withdrawn")
    page = staff.get(f"/admin/leads/{lead.id}").text
    assert "Withdrawn by the borrower" in page and REASON in page and "Outcome reason" in page


def test_the_lead_page_shows_a_funded_lead(client, owner, session, registry, lead, loan):
    registry.get("crm").on_loan_funded(session, type("E", (), {"payload": {"loan_file_id": loan.id},
                                                                 "created_at": NOW})())
    session.commit()
    sign_in(client, owner)
    page = client.get(f"/admin/leads/{lead.id}").text
    assert "<dd>Funded</dd>" in page and "No further stages from here." in page


# -- dashboard panel ---------------------------------------------------------------------
_n = itertools.count()


def add_lead(session, company, source, stage="new", outcome=None, created=T0):
    contact = Contact(company_id=company.id, email=f"c{next(_n)}@x.com", full_name="Someone")
    session.add(contact)
    session.flush()
    row = Lead(company_id=company.id, contact_id=contact.id, segment="investor", source=source, score=50,
               score_detail={}, route="pipeline", route_reason="r", stage=stage, outcome=outcome, created_at=created)
    session.add(row)
    session.flush()
    return row


def panel(html: str) -> str:
    return html.split("Pipeline outcomes")[1]


def test_outcomes_by_source_is_scoped_and_matches_optimize(session, registry, company, lead):
    crm = registry.get("crm")
    other = Company(slug="other", name="Other")
    session.add(other)
    session.flush()
    add_lead(session, company, "referral", "funded", "funded")
    add_lead(session, company, "referral", "lost", "denied")
    add_lead(session, other, "referral", "funded", "funded")
    add_lead(session, other, "ads", "funded", "funded")
    add_lead(session, company, "old", "funded", "funded", created=T0 - timedelta(days=120))
    session.commit()
    mine = {r["source"]: r for r in crm.outcomes_by_source(session, company.id, NOW)}
    assert set(mine) == {lead.source, "referral"}
    assert mine["referral"] == {"source": "referral", "leads": 2, "applications": 2, "funded": 1,
                                "ended_unfunded": 1, "funded_pct": 50.0}
    assert mine[lead.source]["applications"] == 1 and mine[lead.source]["funded"] == 0
    assert "old" not in mine
    assert "old" in {r["source"] for r in crm.outcomes_by_source(session, company.id, NOW, days=200)}
    everyone = {r["source"]: r for r in crm.outcomes_by_source(session, None, NOW)}
    assert everyone["referral"]["leads"] == 3 and "ads" in everyone
    report = next(f for f in crm.optimize(session, NOW) if f["kind"] == "outcome_by_source")
    assert {r["source"]: r for r in report["rows"]} == everyone


def test_the_dashboard_panel_counts_only_this_company(client, owner, session, company, lead):
    other = Company(slug="other", name="Other")
    session.add(other)
    session.flush()
    add_lead(session, company, "referral", "funded", "funded")
    add_lead(session, company, "referral", "lost", "denied")
    add_lead(session, company, "referral", "new")
    add_lead(session, other, "referral", "funded", "funded")
    add_lead(session, other, "ads", "funded", "funded")
    session.commit()
    sign_in(client, owner)
    html = panel(client.get("/admin").text)
    for header in ("Source", "Leads", "Applications", "Funded", "Ended without funding", "Funded %"):
        assert header in html
    row = html.split("<td>referral</td>")[1].split("</tr>")[0]
    cells = [c.split("</td>")[0] for c in row.split("<td>")[1:]]
    assert cells == ["3", "2", "1", "1", "33.3%"]
    assert "<td>ads</td>" not in html


def test_the_dashboard_panel_with_no_leads(client, owner):
    sign_in(client, owner)
    assert "Nothing to show." in panel(client.get("/admin").text)
