from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from tmap.kernel import sentinel
from tmap.kernel.db import freeze_clock
from tmap.kernel.models import Company
from tmap.pods.comp.pod import CompAccount, CompEntry
from tmap.pods.intake.pod import LoanFile

from .test_admin_screens import csrf, login, new_client
from .test_comp import brokered
from .test_funding import closed_loan
from .test_underwriting_screens import make_user

TODAY = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)


def page_url(loan):
    return f"/admin/loans/{loan.id}/compensation"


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
def cp(registry):
    return registry.get("comp")


@pytest.fixture
def staff(client, owner, loan):
    return sign_in(client, owner)


def account(session, cp, loan):
    session.expire_all()
    return cp.get(session, loan.id)


def pay(client, loan, amount="3000", reference="WIRE 881", **extra):
    return post(client, page_url(loan) + "/payment", amount=amount, received_on="2026-12-20", reference=reference,
                **extra)


def test_page_renders_the_account_and_forms(staff, loan):
    r = staff.get(page_url(loan))
    assert r.status_code == 200
    for text in ("Open", "Brokered", "$400,000.00", "$3,000.00", "100 bps", "Still owed", "Ledger",
                 "Nothing to show."):
        assert text in r.text
    for action in ("payment", "expected"):
        assert f'action="{page_url(loan)}/{action}"' in r.text
    assert "/accept" not in r.text and "/reverse" not in r.text
    assert page_url(loan) in staff.get(f"/admin/loans/{loan.id}").text


def test_a_loan_that_has_not_funded_has_no_account(client, owner, session, registry, company):
    unfunded = closed_loan(session, registry, company)
    sign_in(client, owner)
    r = client.get(page_url(unfunded))
    assert r.status_code == 200 and "has not funded yet" in r.text
    assert pay(client, unfunded).status_code == 400


def test_viewer_can_read_but_not_change(client, session, cp, viewer, loan):
    sign_in(client, viewer)
    r = client.get(page_url(loan))
    assert r.status_code == 200 and "Ledger" in r.text and "<form" not in r.text.split("</nav>")[-1].replace(
        'action="/admin/sign-out"', "")
    for path, data in (("payment", {"amount": "3000", "received_on": "2026-12-20", "reference": "W"}),
                       ("expected", {"amount": "1", "basis": "long enough basis"}),
                       ("reverse", {"entry_id": "1", "reason": "long enough"}),
                       ("accept", {"reason": "long enough reason"})):
        assert post(client, f"{page_url(loan)}/{path}", **data).status_code == 403
    assert account(session, cp, loan).status == "open" and cp.entries(session, loan.id) == []
    assert client.get("/admin/compensation").status_code == 200


def test_csrf_is_required(staff, session, cp, loan):
    data = {"amount": "3000", "received_on": "2026-12-20", "reference": "W", "basis": "long enough basis",
            "entry_id": "1", "reason": "long enough reason"}
    for path in ("payment", "expected", "reverse", "accept"):
        assert staff.post(f"{page_url(loan)}/{path}", data=data).status_code == 403
        assert staff.post(f"{page_url(loan)}/{path}", data={"csrf_token": "wrong", **data}).status_code == 403
    assert account(session, cp, loan).status == "open" and cp.entries(session, loan.id) == []


def test_signed_out_and_other_company(factory, registry, staff, session, loan):
    anon = new_client(factory, registry)
    assert anon.get(page_url(loan)).headers["location"] == "/admin/sign-in"
    assert anon.get("/admin/compensation").headers["location"] == "/admin/sign-in"
    assert anon.post(page_url(loan) + "/payment", data={}).headers["location"] == "/admin/sign-in"
    other = Company(slug="other", name="Other")
    session.add(other)
    session.commit()
    session.get(LoanFile, loan.id).company_id = other.id
    session.get(CompAccount, loan.id).company_id = other.id
    session.commit()
    assert staff.get(page_url(loan)).status_code == 404
    assert pay(staff, loan).status_code == 404
    assert post(staff, page_url(loan) + "/accept", reason="long enough reason").status_code == 404
    assert "Loan file" not in staff.get("/admin/compensation").text.split("Accounts")[-1].split("Latest review")[0]


def test_a_payment_in_full_reconciles(staff, session, cp, loan):
    r = pay(staff, loan, amount="$3,000.00", reference="WIRE <881>")
    assert r.status_code == 303 and r.headers["location"] == page_url(loan) + "?msg=payment"
    page = staff.get(r.headers["location"]).text
    assert "Payment recorded." in page and "Reconciled" in page and "WIRE &lt;881&gt;" in page
    assert "Set the expected amount" not in page and "Record a payment" in page
    acct = account(session, cp, loan)
    assert acct.status == "reconciled" and cp.received(session, loan.id) == 3_000_00
    assert [x.by for x in cp.entries(session, loan.id)] == ["owner@example.com"]


def test_a_bad_payment_is_refused_and_nothing_is_written(staff, session, cp, loan):
    for bad in ({"amount": ""}, {"amount": "0"}, {"amount": "abc"}, {"amount": "-5"}, {"reference": " "},
                {"received_on": ""}, {"received_on": "2026-13-45"}):
        fields = {"amount": "3000", "received_on": "2026-12-20", "reference": "W1", **bad}
        r = post(staff, page_url(loan) + "/payment", **fields)
        assert r.status_code == 400 and 'role="alert"' in r.text, bad
    assert cp.entries(session, loan.id) == [] and account(session, cp, loan).status == "open"
    assert "reversal" in pay(staff, loan, amount="0").text


def test_a_short_payment_is_accepted_by_the_owner_with_a_reason(staff, session, cp, loan):
    pay(staff, loan, amount="2500", reference="CHK 1001")
    page = staff.get(page_url(loan)).text
    assert "Difference" in page and "Accept the difference" in page and "$500.00 short of" in page
    assert post(staff, page_url(loan) + "/accept", reason="fine").status_code == 400
    assert account(session, cp, loan).status == "difference"
    r = post(staff, page_url(loan) + "/accept", reason="Lender deducted a $500 re-inspection fee")
    assert r.status_code == 303 and r.headers["location"].endswith("?msg=accepted")
    page = staff.get(r.headers["location"]).text
    assert "Difference accepted" in page and "Accepted difference" in page and "re-inspection fee" in page
    assert "Accept the difference" not in page
    assert account(session, cp, loan).status == "reconciled"
    assert post(staff, page_url(loan) + "/accept", reason="a second time please").status_code == 400


def test_a_processor_records_payments_but_cannot_reverse_or_accept(client, session, cp, company, registry, loan):
    proc = make_user(session, company, registry, "proc@example.com", "processor")
    sign_in(client, proc)
    pay(client, loan, amount="2500", reference="CHK 1")
    page = client.get(page_url(loan)).text
    assert "Difference" in page and "Record a payment" in page
    assert "Accept the difference" not in page and "/reverse" not in page
    entry = cp.entries(session, loan.id)[0]
    assert post(client, page_url(loan) + "/accept", reason="long enough reason").status_code == 403
    assert post(client, page_url(loan) + "/reverse", entry_id=str(entry.id), reason="bank returned it").status_code == 403
    session.expire_all()
    assert account(session, cp, loan).status == "difference" and len(cp.entries(session, loan.id)) == 1


def test_the_owner_reverses_a_payment_once(staff, session, cp, loan):
    pay(staff, loan)
    entry = cp.entries(session, loan.id)[0]
    assert account(session, cp, loan).status == "reconciled"
    page = staff.get(page_url(loan)).text
    assert f'name="entry_id" value="{entry.id}"' in page
    assert post(staff, page_url(loan) + "/reverse", entry_id=str(entry.id), reason="x").status_code == 400
    assert post(staff, page_url(loan) + "/reverse", entry_id="99999", reason="bank returned it").status_code == 400
    assert post(staff, page_url(loan) + "/reverse", entry_id="abc", reason="bank returned it").status_code == 400
    r = post(staff, page_url(loan) + "/reverse", entry_id=str(entry.id), reason="ACH returned by the bank")
    assert r.status_code == 303 and r.headers["location"].endswith("?msg=reversed")
    page = staff.get(r.headers["location"]).text
    assert "Payment reversed." in page and "Reversal" in page and "ACH returned by the bank" in page
    assert account(session, cp, loan).status == "difference" and cp.received(session, loan.id) == 0
    again = post(staff, page_url(loan) + "/reverse", entry_id=str(entry.id), reason="once more please")
    assert again.status_code == 400 and "already reversed" in again.text
    assert len(cp.entries(session, loan.id)) == 2


def test_an_entry_of_another_loan_cannot_be_reversed_here(staff, session, registry, company, cp, loan):
    from datetime import date
    from tmap.kernel.db import utcnow
    pay(staff, loan)
    other = registry.get("intake").start(session, company.id, section="investor", actor="owner",
                                         borrower={"full_name": "Ina Vestor", "email": "i@example.com",
                                                   "phone": "2145550101", "credit_score_estimate": 700})
    session.add(CompAccount(loan_file_id=other.id, company_id=company.id, channel="brokered", amount_cents=1,
                            funded_on=date(2026, 12, 14), expected_cents=1_00, status="open"))
    foreign = CompEntry(loan_file_id=other.id, kind="payment", amount_cents=1_00, on=date(2026, 12, 20), by="x",
                        created_at=utcnow())
    session.add(foreign)
    session.commit()
    r = post(staff, page_url(loan) + "/reverse", entry_id=str(foreign.id), reason="ACH returned by the bank")
    assert r.status_code == 400 and "no such ledger entry" in r.text
    session.expire_all()
    assert cp.received(session, other.id) == 1_00 and cp.received(session, loan.id) == 3_000_00


def test_the_expected_amount_is_set_when_no_schedule_is_verified(client, owner, session, registry, company, cp):
    from datetime import date, timedelta
    from tmap.kernel import bus
    from tmap.pods.lenders.pod import Compensation
    from .conftest import T0
    loan = closed_loan(session, registry, company)
    for c in session.scalars(select(Compensation)):
        c.status = "unverified"
    fp = registry.get("funding")
    fp.set_channel(session, loan, channel="table_funded", actor="owner")
    fp.fund(session, loan, funded_on=date(2026, 12, 14), actor="owner", routing="111000025", account="123456789")
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(days=7))
    sign_in(client, owner)
    page = client.get(page_url(loan)).text
    assert "Needs an expected amount" in page and "not set" in page
    bad = post(client, page_url(loan) + "/expected", amount="4000", basis="trust me")
    assert bad.status_code == 400 and "where the figure comes from" in bad.text
    assert post(client, page_url(loan) + "/expected", amount="", basis="Table-funding agreement 2026-11-01").status_code == 400
    r = post(client, page_url(loan) + "/expected", amount="4000", basis="Table-funding agreement dated 2026-11-01")
    assert r.status_code == 303 and r.headers["location"].endswith("?msg=expected")
    page = client.get(r.headers["location"]).text
    assert "Expected amount saved." in page and "$4,000.00" in page and "Table-funding agreement dated" in page
    acct = account(session, cp, loan)
    assert acct.status == "open" and acct.expected_cents == 4_000_00


def test_the_overview_filters_totals_and_shows_the_review(client, owner, session, registry, cp, loan):
    sign_in(client, owner)
    page = client.get("/admin/compensation").text
    assert "1 account(s). Expected $3,000.00, received $0.00." in page and f"Loan file {loan.id}" in page
    assert "No weekly review has run yet." in page
    pay(client, loan, amount="2500", reference="CHK 1")
    sentinel.run_optimization(session, registry, now=TODAY, force=True)
    page = client.get("/admin/compensation").text
    assert "received $2,500.00" in page and "Buyer" not in page
    assert "Latest review by lender and channel" in page and "Unpaid over 30 days: 0" in page
    assert "Open differences: 1" in page and "$3,000.00" in page
    only = client.get("/admin/compensation?status=reconciled").text
    assert "0 account(s)" in only and f"Loan file {loan.id}" not in only.split("Latest review")[0].split("Accounts")[-1]
    diff = client.get("/admin/compensation?status=difference").text
    assert "1 account(s)" in diff and f"/admin/loans/{loan.id}/compensation" in diff
    assert "1 account(s)" in client.get("/admin/compensation?status=bogus").text
