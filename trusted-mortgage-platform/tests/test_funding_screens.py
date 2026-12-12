from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select

from tmap.kernel.db import freeze_clock
from tmap.kernel.models import Company, Task
from tmap.pods.funding.pod import Advance, WarehouseLine
from tmap.pods.intake.pod import LoanFile

from .test_admin_screens import csrf, login, new_client
from .test_funding import ACCOUNT, ROUTING, closed_loan, investor, line, sold_setup
from .test_underwriting_screens import make_user

TODAY = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)   # the Monday after the Saturday closing
WRONG_ACCOUNT = "987654321"


def page_url(loan):
    return f"/admin/loans/{loan.id}/funding"


def post(client, path, **fields):
    return client.post(path, data={"csrf_token": csrf(client), **fields})


def sign_in(client, user, at=TODAY):
    freeze_clock(at)
    login(client, user)
    return client


@pytest.fixture
def loan(session, registry, company):
    return closed_loan(session, registry, company)


@pytest.fixture
def fp(registry):
    return registry.get("funding")


@pytest.fixture
def staff(client, owner, loan):
    """An owner signed in on the Monday after closing (the loan is built first, on its own dates)."""
    return sign_in(client, owner)


def funding(session, fp, loan):
    session.expire_all()
    return fp.get(session, loan.id)


def fund_fields(**extra):
    return {"funded_on": "2026-12-14", **extra}


def test_page_renders_for_a_closed_loan(staff, loan):
    r = staff.get(page_url(loan))
    assert r.status_code == 200
    for text in ("Awaiting funding", "Brokered", "$400,000.00", "10.875%", "Sat Dec 12, 2026",
                 "Funds may go out on or after", "Nothing stops this loan funding on Mon Dec 14, 2026"):
        assert text in r.text
    assert "Investor commitments" in r.text and "Nothing to show." in r.text
    for action in ("channel", "amount", "fund", "check"):
        assert f'action="{page_url(loan)}/{action}"' in r.text
    assert "/rescind" not in r.text and 'type="password"' not in r.text    # brokered: no wire, no right to cancel
    assert 'class="warn"' not in r.text
    assert page_url(loan) in staff.get(f"/admin/loans/{loan.id}").text


def test_a_loan_that_has_not_closed_has_no_funding(staff, session, registry, company):
    loan = registry.get("intake").start(session, company.id, section="investor", actor="owner",
                                        borrower={"full_name": "Ina Vestor", "email": "i@example.com",
                                                  "phone": "2145550101", "credit_score_estimate": 700})
    session.commit()
    r = staff.get(page_url(loan))
    assert r.status_code == 200 and "has not closed yet" in r.text
    assert post(staff, page_url(loan) + "/channel", channel="own_name").status_code == 400


def test_viewer_can_read_but_not_change(client, session, fp, viewer, loan):
    sign_in(client, viewer)
    r = client.get(page_url(loan))
    assert r.status_code == 200 and "Summary" in r.text
    assert 'method="post" action="/admin/loans' not in r.text and 'type="password"' not in r.text
    for path, data in (("channel", {"channel": "own_name"}), ("amount", {"amount": "1000"}),
                       ("commitment", {"number": "C"}), ("commitment/cancel", {"commitment_id": "1", "reason": "x"}),
                       ("fund", fund_fields(confirmation="F-1")), ("check", fund_fields()),
                       ("rescind", {"note": "x"}), ("advice", {"upb": "1"}),
                       ("advice/accept", {"advice_id": "1", "reason": "long enough reason"}),
                       ("settle", {"received": "1", "settled_on": "2026-12-30"})):
        assert post(client, f"{page_url(loan)}/{path}", **data).status_code == 403
    assert funding(session, fp, loan).status == "awaiting" and funding(session, fp, loan).channel == "brokered"
    assert client.get("/admin/warehouse").status_code == 200


def test_csrf_is_required(staff, session, fp, loan):
    data = {"channel": "own_name", "amount": "5", "reason": "x", "note": "x", "funded_on": "2026-12-14",
            "confirmation": "F-1", "routing": ROUTING, "account": ACCOUNT}
    for path in ("channel", "amount", "commitment", "commitment/cancel", "fund", "check", "rescind", "advice",
                 "advice/accept", "settle"):
        assert staff.post(f"{page_url(loan)}/{path}", data=data).status_code == 403
        assert staff.post(f"{page_url(loan)}/{path}", data={"csrf_token": "wrong", **data}).status_code == 403
    assert staff.post("/admin/warehouse/line", data={"name": "X"}).status_code == 403
    f = funding(session, fp, loan)
    assert f.status == "awaiting" and f.channel == "brokered" and f.amount_cents == 400_000_00


def test_signed_out_and_other_company(factory, registry, staff, session, loan):
    anon = new_client(factory, registry)
    assert anon.get(page_url(loan)).headers["location"] == "/admin/sign-in"
    assert anon.get("/admin/warehouse").headers["location"] == "/admin/sign-in"
    assert anon.post(page_url(loan) + "/channel", data={}).headers["location"] == "/admin/sign-in"
    other = Company(slug="other", name="Other")
    session.add(other)
    session.commit()
    session.get(LoanFile, loan.id).company_id = other.id
    session.commit()
    assert staff.get(page_url(loan)).status_code == 404
    assert post(staff, page_url(loan) + "/channel", channel="own_name").status_code == 404


def test_channel_and_amount_can_be_changed_while_awaiting(staff, session, fp, loan):
    r = post(staff, page_url(loan) + "/channel", channel="own_name")
    assert r.status_code == 303 and r.headers["location"].endswith("/funding?msg=channel")
    page = staff.get(r.headers["location"]).text
    assert "Channel changed." in page and "Own name" in page and 'type="password" name="routing"' in page
    assert funding(session, fp, loan).channel == "own_name"
    assert post(staff, page_url(loan) + "/channel", channel="nonsense").status_code == 400
    r = post(staff, page_url(loan) + "/amount", amount="$395,000.50")
    assert r.status_code == 303 and funding(session, fp, loan).amount_cents == 395_000_50
    assert 'value="395000.50"' in staff.get(page_url(loan)).text
    for bad in ("lots", "0", ""):
        assert post(staff, page_url(loan) + "/amount", amount=bad).status_code == 400
    assert funding(session, fp, loan).amount_cents == 395_000_50


def test_a_commitment_is_added_and_cancelled(staff, session, registry, company, fp, loan):
    inv = investor(session, registry, company)
    registry.get("lenders").add_lender(session, company.id, slug="broker-only", name="Broker Only",
                                       channels=["broker"], states=["TX"], actor="owner")
    session.commit()
    page = staff.get(page_url(loan)).text
    assert "Buyer Bank" in page and "Broker Only" not in page          # only lenders with the correspondent channel
    fields = {"investor_id": str(inv.id), "number": "C-<1>", "kind": "mandatory", "amount": "400000",
              "rate_pct": "10.875", "price_pct": "101.5%", "expires_on": "2027-01-15"}
    for bad in ({"rate_pct": "abc"}, {"price_pct": "0"}, {"expires_on": "2026-12-01"}, {"investor_id": "x"},
                {"number": " "}):
        assert post(staff, page_url(loan) + "/commitment", **{**fields, **bad}).status_code == 400
    assert fp.commitments(session, loan.id) == []
    r = post(staff, page_url(loan) + "/commitment", **fields)
    assert r.status_code == 303 and r.headers["location"].endswith("msg=commitment")
    page = staff.get(page_url(loan)).text
    assert "C-&lt;1&gt;" in page and "Mandatory" in page and "101.5" in page and "Jan 15, 2027" in page
    r = post(staff, page_url(loan) + "/commitment", **{**fields, "number": "C-2"})
    assert r.status_code == 400 and "still open" in r.text
    cid = fp.commitments(session, loan.id)[0].id
    r = post(staff, page_url(loan) + "/commitment/cancel", commitment_id=str(cid), reason=" ")
    assert r.status_code == 400
    assert post(staff, page_url(loan) + "/commitment/cancel", commitment_id="9999", reason="x").status_code == 400
    r = post(staff, page_url(loan) + "/commitment/cancel", commitment_id=str(cid), reason="Borrower changed the rate")
    assert r.status_code == 303 and r.headers["location"].endswith("msg=commitment_cancelled")
    session.expire_all()
    assert fp.commitments(session, loan.id)[0].status == "cancelled"
    assert "cancelled" in staff.get(page_url(loan)).text


def test_funding_problems_are_listed_and_can_be_checked_for_another_day(staff, session, fp, loan):
    post(staff, page_url(loan) + "/channel", channel="own_name")
    page = staff.get(page_url(loan)).text
    assert "Funding on Mon Dec 14, 2026 is stopped by" in page
    assert "An own-name loan needs an open investor commitment" in page and "Choose an active warehouse line" in page
    assert "Enter the wire details being sent to" in page
    r = post(staff, page_url(loan) + "/check", funded_on="2026-12-10")
    assert r.status_code == 200 and "A loan cannot fund before it closes" in r.text
    assert "Funding on Thu Dec 10, 2026 is stopped by" in r.text
    assert funding(session, fp, loan).status == "awaiting"
    assert post(staff, page_url(loan) + "/check", funded_on="soon").status_code == 400
    assert post(staff, page_url(loan) + "/check", funded_on="2026-12-14", line_id="9999").status_code == 400


def test_brokered_funding_by_form(staff, session, fp, loan):
    r = post(staff, page_url(loan) + "/fund", **fund_fields())
    assert r.status_code == 400 and "funding confirmation" in r.text
    r = post(staff, page_url(loan) + "/fund", funded_on="2026-12-11", confirmation="F-1")
    assert r.status_code == 400 and "before it closes" in r.text
    assert funding(session, fp, loan).status == "awaiting"
    r = post(staff, page_url(loan) + "/fund", **fund_fields(confirmation="LND-<4471>"))
    assert r.status_code == 303 and r.headers["location"].endswith("msg=funded")
    page = staff.get(r.headers["location"]).text
    assert "Funding recorded." in page and "Funded" in page and "LND-&lt;4471&gt;" in page and "owner@example.com" in page
    f = funding(session, fp, loan)
    assert f.status == "funded" and f.funded_on == date(2026, 12, 14)
    assert "Fund the loan" not in page and "/fund" not in page          # nothing more to do on a funded brokered loan
    assert post(staff, page_url(loan) + "/fund", **fund_fields(confirmation="again")).status_code == 400


def test_own_name_funding_with_the_verified_wire(staff, session, registry, company, fp, loan):
    post(staff, page_url(loan) + "/channel", channel="own_name")
    inv, wl = investor(session, registry, company), line(session, registry, company)
    session.commit()
    post(staff, page_url(loan) + "/commitment", investor_id=str(inv.id), number="C-7", kind="best_efforts",
         amount="400000", rate_pct="10.875", price_pct="101.5", expires_on="2027-01-15")
    page = staff.get(page_url(loan)).text
    assert "First Warehouse" in page and 'name="line_id"' in page and 'type="password" name="account"' in page
    bodies = [page]
    r = post(staff, page_url(loan) + "/check", **fund_fields(line_id=str(wl.id), routing=ROUTING, account=ACCOUNT))
    bodies.append(r.text)
    assert r.status_code == 200 and "Nothing stops this loan funding on Mon Dec 14, 2026" in r.text
    r = post(staff, page_url(loan) + "/fund", **fund_fields(line_id=str(wl.id), routing=ROUTING, account=ACCOUNT))
    assert r.status_code == 303
    page = staff.get(r.headers["location"]).text
    bodies.append(page)
    assert "Warehouse advance" in page and "$392,000.00" in page and "$8,000.00" in page and "First Warehouse" in page
    assert "Days on the line" in page and "Purchase advice" in page
    adv = session.scalars(select(Advance)).one()
    assert adv.amount_cents == 392_000_00 and adv.equity_cents == 8_000_00 and adv.advanced_on == date(2026, 12, 14)
    assert funding(session, fp, loan).status == "funded"
    for body in bodies:
        assert ACCOUNT not in body and ROUTING not in body


def test_a_wrong_wire_says_do_not_send_and_digits_never_appear(staff, session, registry, company, fp, loan):
    post(staff, page_url(loan) + "/channel", channel="own_name")
    inv, wl = investor(session, registry, company), line(session, registry, company)
    session.commit()
    post(staff, page_url(loan) + "/commitment", investor_id=str(inv.id), number="C-7", kind="best_efforts",
         amount="400000", rate_pct="10.875", price_pct="101.5", expires_on="2027-01-15")
    seen = []
    for path in ("fund", "check"):
        r = post(staff, page_url(loan) + "/" + path,
                 **fund_fields(line_id=str(wl.id), routing=ROUTING, account=WRONG_ACCOUNT))
        seen.append(r.text)
        assert "DO NOT SEND" in r.text
        assert r.status_code == (400 if path == "fund" else 200)
    r = post(staff, page_url(loan) + "/fund", **fund_fields(line_id=str(wl.id), routing=ROUTING, account=""))
    seen.append(r.text)
    assert r.status_code == 400 and "Enter the wire details" in r.text
    seen.append(staff.get(page_url(loan)).text)
    for body in seen:
        for digits in (ROUTING, ACCOUNT, WRONG_ACCOUNT):
            assert digits not in body
    assert funding(session, fp, loan).status == "awaiting"
    assert session.scalars(select(Advance)).all() == []


def test_rescission_within_the_right_to_cancel(staff, session, fp, loan):
    f = fp.get(session, loan.id)
    f.closed_on, f.disburse_on_or_after = date(2026, 12, 11), date(2026, 12, 16)   # a refinance closed Friday
    session.commit()
    page = staff.get(page_url(loan)).text
    assert 'class="warn">Wed Dec 16, 2026' in page and "right to cancel until then" in page
    assert "The right to cancel has not ended: funds may go out on or after 2026-12-16" in page
    assert f'action="{page_url(loan)}/rescind"' in page
    r = post(staff, page_url(loan) + "/fund", **fund_fields(confirmation="F-1"))
    assert r.status_code == 400 and "right to cancel has not ended" in r.text
    assert post(staff, page_url(loan) + "/rescind", note=" ").status_code == 400
    r = post(staff, page_url(loan) + "/rescind", note="Signed notice delivered to title on Dec 15")
    assert r.status_code == 303 and r.headers["location"].endswith("msg=rescinded")
    page = staff.get(page_url(loan)).text
    assert "Rescinded" in page and "Signed notice delivered to title on Dec 15" in page
    assert "/rescind" not in page and "/fund" not in page
    assert funding(session, fp, loan).status == "rescinded"
    assert session.scalars(select(Task).where(Task.kind == "rescission")).one()


def test_rescission_is_refused_when_there_is_no_right_to_cancel(staff, session, fp, loan):
    r = post(staff, page_url(loan) + "/rescind", note="Borrower called")
    assert r.status_code == 400 and "no right to cancel" in r.text
    assert funding(session, fp, loan).status == "awaiting"


def test_purchase_advice_mismatch_then_accept_then_settle(client, owner, session, registry, company):
    loan, fp, inv, wl = sold_setup(session, registry, company)
    session.commit()
    staff = sign_in(client, owner)
    page = staff.get(page_url(loan)).text
    assert "Record the investor's purchase advice" in page and "Warehouse advance" in page
    advice = {"upb": "400000", "price_pct": "101.25", "rate_pct": "10.875", "fees": "1250", "interest": "1450",
              "proceeds": "405200", "received_on": "2026-12-29"}
    assert post(staff, page_url(loan) + "/advice", **{**advice, "price_pct": "cheap"}).status_code == 400
    assert post(staff, page_url(loan) + "/advice", **{**advice, "received_on": ""}).status_code == 400
    r = post(staff, page_url(loan) + "/advice", **advice)
    assert r.status_code == 303 and r.headers["location"].endswith("msg=advice")
    page = staff.get(page_url(loan)).text
    assert "Does not match" in page and "Price 101.25 differs from the committed 101.5" in page
    assert "$405,200.00" in page and "$406,200.00" in page                    # proceeds and the expected figure
    assert session.scalars(select(Task).where(Task.kind == "purchase_advice_mismatch")).one()
    r = post(staff, page_url(loan) + "/settle", received="405200", settled_on="2026-12-30")
    assert r.status_code == 400 and "matching or accepted" in r.text
    pa_id = staff.get(page_url(loan)).text.split('name="advice_id" value="')[1].split('"')[0]
    assert post(staff, page_url(loan) + "/advice/accept", advice_id=pa_id, reason="ok").status_code == 400
    assert post(staff, page_url(loan) + "/advice/accept", advice_id="9999", reason="long enough reason").status_code == 400
    r = post(staff, page_url(loan) + "/advice/accept", advice_id=pa_id,
             reason="Investor applied a documented 0.25 late-delivery adjustment")
    assert r.status_code == 303 and r.headers["location"].endswith("msg=accepted")
    page = staff.get(page_url(loan)).text
    assert "Accepted" in page and "documented 0.25 late-delivery adjustment" in page
    r = post(staff, page_url(loan) + "/settle", received="406000", settled_on="2026-12-30")
    assert r.status_code == 400 and "is not the" in r.text
    r = post(staff, page_url(loan) + "/settle", received="405200", settled_on="2026-12-30")
    assert r.status_code == 303 and r.headers["location"].endswith("msg=sold")
    page = staff.get(r.headers["location"]).text
    assert "Sale settled" in page and "Sold" in page and "Settled" in page
    assert "$393,254.40" in page and "$1,254.40" in page and "Paid off on" in page   # payoff and line interest
    assert "Record the investor" not in page
    session.expire_all()
    assert fp.get(session, loan.id).status == "sold"


@pytest.mark.parametrize("at, days, flagged", [(datetime(2027, 1, 20, 15, 0, tzinfo=timezone.utc), "37 days", True),
                                                (datetime(2027, 1, 5, 15, 0, tzinfo=timezone.utc), "22 days", False)])
def test_warehouse_page_lists_lines_and_flags_an_over_dwell_advance(client, session, registry, company, owner,
                                                                    at, days, flagged):
    loan, fp, inv, wl = sold_setup(session, registry, company)      # advanced 2026-12-14 on a 30-day line
    session.commit()
    sign_in(client, owner, at=at)
    page = client.get("/admin/warehouse").text
    assert "First Warehouse" in page and "$5,000,000.00" in page and "$392,000.00" in page
    assert "$4,608,000.00" in page and "7.8%" in page and "30 days" in page
    assert days in page and f"/admin/loans/{loan.id}/funding" in page
    assert ("PAST DWELL LIMIT" in page) is flagged and ("Within limit" in page) is not flagged


def test_adding_a_warehouse_line_needs_the_owner(factory, registry, client, session, company, owner):
    processor = make_user(session, company, registry, "proc@example.com", "processor")
    sign_in(client, processor)
    page = client.get("/admin/warehouse")
    assert page.status_code == 200 and "Add a warehouse line" not in page.text
    fields = {"name": "Second <Bank>", "limit": "2500000", "advance_rate_pct": "97", "rate_pct": "7.5",
              "dwell_limit_days": "45"}
    assert post(client, "/admin/warehouse/line", **fields).status_code == 403
    assert session.scalars(select(WarehouseLine)).all() == []
    boss = sign_in(new_client(factory, registry), owner)
    assert "Add a warehouse line" in boss.get("/admin/warehouse").text
    for bad in ({"limit": "0"}, {"advance_rate_pct": "101"}, {"rate_pct": "x"}, {"dwell_limit_days": "0"},
                {"dwell_limit_days": "soon"}, {"name": " "}):
        assert post(boss, "/admin/warehouse/line", **{**fields, **bad}).status_code == 400
    assert session.scalars(select(WarehouseLine)).all() == []
    r = post(boss, "/admin/warehouse/line", **fields)
    assert r.status_code == 303 and r.headers["location"] == "/admin/warehouse?msg=line"
    page = boss.get(r.headers["location"]).text
    assert "Warehouse line added." in page and "Second &lt;Bank&gt;" in page and "$2,500,000.00" in page
    assert "45 days" in page and "97" in page and "0.0%" in page
