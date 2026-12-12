from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select

from tmap.kernel.db import freeze_clock
from tmap.kernel.models import Company
from tmap.pods.intake.pod import LoanFile
from tmap.pods.postclose.pod import ClosedLoan, Trigger

from .test_admin_screens import csrf, login, new_client
from .test_comp import brokered
from .test_funding import closed_loan
from .test_underwriting_screens import make_user

TODAY = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
SEASONED = datetime(2027, 7, 1, 15, 0, tzinfo=timezone.utc)      # past the six months a loan needs for rate watch
NEAR_MATURITY = datetime(2027, 9, 20, 15, 0, tzinfo=timezone.utc)


def page_url(loan):
    return f"/admin/loans/{loan.id}/after-closing"


def post(client, path, **fields):
    return client.post(path, data={"csrf_token": csrf(client), **fields})


def sign_in(client, user, at=TODAY):
    freeze_clock(at)
    login(client, user)
    return client


@pytest.fixture
def loan(session, registry, company):
    return brokered(session, registry, company)


@pytest.fixture
def pc(registry):
    return registry.get("postclose")


@pytest.fixture
def staff(client, owner, loan):
    return sign_in(client, owner)


def terms_fields(**extra):
    return {"servicer": "Acme Servicing", "servicer_loan_number": "SV-1", "first_payment_on": "2027-02-01",
            "term_months": "12", "rate_pct": "10.875", "prepay_penalty_ends_on": "", "balloon_on": "", **extra}


def record(session, pc, loan):
    session.expire_all()
    return pc.get(session, loan.id)


def test_page_renders_terms_and_triggers(staff, loan):
    r = staff.get(page_url(loan))
    assert r.status_code == 200
    for text in ("Note terms", "10.875%", "12 months", "Mon Feb 01, 2027", "Sat Jan 01, 2028", "not recorded",
                 "Short-term loan matures", "One year since closing", "Pending", "Update the terms",
                 "Record a payoff", "$400,000.00"):
        assert text in r.text
    assert f'action="{page_url(loan)}/terms"' in r.text and f'action="{page_url(loan)}/payoff"' in r.text
    page = staff.get(f"/admin/loans/{loan.id}").text
    assert page_url(loan) in page and f"/admin/loans/{loan.id}/compensation" in page


def test_a_loan_that_has_not_funded_has_no_record(client, owner, session, registry, company):
    unfunded = closed_loan(session, registry, company)
    sign_in(client, owner)
    r = client.get(page_url(unfunded))
    assert r.status_code == 200 and "has not funded yet" in r.text
    assert post(client, page_url(unfunded) + "/payoff", paid_off_on="2026-12-21", reason="sold").status_code == 400
    assert post(client, page_url(unfunded) + "/terms", **terms_fields()).status_code == 400


def test_viewer_can_read_but_not_change(client, session, pc, viewer, loan):
    sign_in(client, viewer)
    r = client.get(page_url(loan))
    assert r.status_code == 200 and "Note terms" in r.text and "Update the terms" not in r.text
    assert "Record a payoff" not in r.text
    for path, data in (("terms", terms_fields()), ("payoff", {"paid_off_on": "2026-12-21", "reason": "sold"})):
        assert post(client, f"{page_url(loan)}/{path}", **data).status_code == 403
    assert post(client, "/admin/after-closing/rate-watch", section="investor", market_rate_pct="5").status_code == 403
    page = client.get("/admin/after-closing").text
    assert "Triggers in the next 90 days" in page and "Rate watch" not in page
    rec = record(session, pc, loan)
    assert rec.servicer is None and rec.status == "active"


def test_csrf_is_required(staff, session, pc, loan):
    for path, data in ((page_url(loan) + "/terms", terms_fields()),
                       (page_url(loan) + "/payoff", {"paid_off_on": "2026-12-21", "reason": "sold"}),
                       ("/admin/after-closing/rate-watch", {"section": "investor", "market_rate_pct": "5"})):
        assert staff.post(path, data=data).status_code == 403
        assert staff.post(path, data={"csrf_token": "wrong", **data}).status_code == 403
    rec = record(session, pc, loan)
    assert rec.servicer is None and rec.status == "active"


def test_signed_out_and_other_company(factory, registry, staff, session, loan):
    anon = new_client(factory, registry)
    assert anon.get(page_url(loan)).headers["location"] == "/admin/sign-in"
    assert anon.get("/admin/after-closing").headers["location"] == "/admin/sign-in"
    assert anon.post(page_url(loan) + "/terms", data={}).headers["location"] == "/admin/sign-in"
    other = Company(slug="other", name="Other")
    session.add(other)
    session.commit()
    session.get(LoanFile, loan.id).company_id = other.id
    for t in session.scalars(select(Trigger)):
        t.company_id = other.id
    session.get(ClosedLoan, loan.id).company_id = other.id
    session.commit()
    assert staff.get(page_url(loan)).status_code == 404
    assert post(staff, page_url(loan) + "/terms", **terms_fields()).status_code == 404
    assert post(staff, page_url(loan) + "/payoff", paid_off_on="2026-12-21", reason="sold").status_code == 404
    page = staff.get("/admin/after-closing").text
    assert f"Loan file {loan.id}" not in page


def test_terms_replan_the_triggers(staff, session, pc, loan):
    fields = terms_fields(servicer="Acme <Servicing>", balloon_on="2028-01-01", prepay_penalty_ends_on="2027-06-14")
    r = post(staff, page_url(loan) + "/terms", **fields)
    assert r.status_code == 303 and r.headers["location"] == page_url(loan) + "?msg=terms"
    page = staff.get(r.headers["location"]).text
    assert "Terms saved" in page and "Acme &lt;Servicing&gt;" in page and "SV-1" in page
    assert "Balloon due" in page and "Prepayment penalty ends" in page and "Cancelled" in page
    rec = record(session, pc, loan)
    assert rec.servicer == "Acme <Servicing>" and rec.balloon_on == date(2028, 1, 1)
    by = {t.kind: t for t in pc.triggers(session, loan.id)}
    assert by["maturity"].status == "cancelled" and by["balloon"].fire_on == date(2027, 7, 5)
    assert by["prepay_end"].fire_on == date(2027, 4, 15)


def test_bad_terms_are_refused_and_nothing_changes(staff, session, pc, loan):
    for bad in ({"balloon_on": "2026-01-01"}, {"term_months": "0"}, {"term_months": "481"}, {"term_months": "x"},
                {"rate_pct": "abc"}, {"rate_pct": "101"}, {"first_payment_on": "2027-13-01"},
                {"servicer": "x" * 121}, {"prepay_penalty_ends_on": "soon"}):
        r = post(staff, page_url(loan) + "/terms", **terms_fields(**bad))
        assert r.status_code == 400 and 'role="alert"' in r.text, bad
    rec = record(session, pc, loan)
    assert rec.servicer is None and rec.balloon_on is None and rec.term_months == 12 and rec.rate_pct == "10.875"


def test_a_payoff_cancels_the_triggers_and_closes_the_forms(staff, session, pc, loan):
    for bad in ({"reason": " "}, {"paid_off_on": ""}, {"paid_off_on": "yesterday"},
                {"paid_off_on": "2027-04-01"}, {"paid_off_on": "2026-11-01"}):
        assert post(staff, page_url(loan) + "/payoff", **{"paid_off_on": "2026-12-20", "reason": "Sold", **bad}
                    ).status_code == 400
    assert record(session, pc, loan).status == "active"
    r = post(staff, page_url(loan) + "/payoff", paid_off_on="2026-12-20", reason="Property <sold>")
    assert r.status_code == 303 and r.headers["location"].endswith("?msg=payoff")
    page = staff.get(r.headers["location"]).text
    assert "Payoff recorded" in page and "Paid off" in page and "Property &lt;sold&gt;" in page
    assert "Update the terms" not in page and "Record a payoff" not in page
    assert all(t.status == "cancelled" for t in pc.triggers(session, loan.id))
    again = post(staff, page_url(loan) + "/payoff", paid_off_on="2026-12-21", reason="again")
    assert again.status_code == 400 and "already paid off" in again.text
    assert post(staff, page_url(loan) + "/terms", **terms_fields()).status_code == 400


def test_a_processor_can_update_terms_and_run_the_rate_watch(client, session, pc, company, registry, loan):
    proc = make_user(session, company, registry, "proc@example.com", "processor")
    sign_in(client, proc)
    assert "Update the terms" in client.get(page_url(loan)).text
    assert post(client, page_url(loan) + "/terms", **terms_fields()).status_code == 303
    assert record(session, pc, loan).servicer == "Acme Servicing"
    assert post(client, "/admin/after-closing/rate-watch", section="investor", market_rate_pct="5").status_code == 303


def test_the_overview_with_nothing_due_lists_loans_without_a_servicer(client, owner, loan):
    sign_in(client, owner, at=TODAY)
    page = client.get("/admin/after-closing").text
    assert "Nothing to show." in page.split("Loans with no servicer")[0]       # nothing due within 90 days of today
    assert f"/admin/loans/{loan.id}/after-closing" in page.split("Loans with no servicer")[1]
    assert "Rate watch" in page and 'name="market_rate_pct"' in page


def test_the_overview_lists_triggers_due_in_the_next_90_days(client, owner, loan):
    sign_in(client, owner, at=NEAR_MATURITY)
    upcoming = client.get("/admin/after-closing").text.split("Loans with no servicer")[0]
    assert "Short-term loan matures" in upcoming and "One year since closing" in upcoming
    assert f"Loan file {loan.id}" in upcoming and "Sun Oct 03, 2027" in upcoming
    post(client, page_url(loan) + "/terms", **terms_fields())
    assert f"Loan file {loan.id}" not in client.get("/admin/after-closing").text.split("Loans with no servicer")[1]


def test_rate_watch_creates_triggers_once_and_reports_how_many(client, owner, session, pc, loan):
    sign_in(client, owner, at=SEASONED)
    r = post(client, "/admin/after-closing/rate-watch", section="investor", market_rate_pct="9.875%")
    assert r.status_code == 303 and r.headers["location"] == "/admin/after-closing?msg=rate_watch&created=1"
    assert "Rate watch created 1 trigger(s)" in client.get(r.headers["location"]).text
    t = session.scalars(select(Trigger).where(Trigger.kind == "rate_drop")).one()
    assert "gap 1.000" in t.note
    assert "Market rate drop" in client.get(page_url(loan)).text
    again = post(client, "/admin/after-closing/rate-watch", section="investor", market_rate_pct="9.0")
    assert again.headers["location"].endswith("created=0")
    assert "created 0 trigger(s)" in client.get(again.headers["location"]).text
    elsewhere = post(client, "/admin/after-closing/rate-watch", section="consumer", market_rate_pct="5")
    assert elsewhere.headers["location"].endswith("created=0")


def test_rate_watch_refuses_bad_input(client, owner, session, pc, loan):
    sign_in(client, owner, at=SEASONED)
    for bad in ({"section": "nonsense"}, {"section": ""}, {"market_rate_pct": ""}, {"market_rate_pct": "abc"},
                {"market_rate_pct": "101"}, {"market_rate_pct": "-1"}):
        r = post(client, "/admin/after-closing/rate-watch", **{"section": "investor", "market_rate_pct": "5", **bad})
        assert r.status_code == 400 and 'role="alert"' in r.text, bad
    assert session.scalars(select(Trigger).where(Trigger.kind == "rate_drop")).all() == []
