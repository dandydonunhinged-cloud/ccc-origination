from datetime import timedelta

import pytest
from sqlalchemy import select

from tmap.kernel.models import Company

from .conftest import T0
from .test_admin_screens import login, new_client
from .test_closing import close_ready, consumer_closing, ctc_file
from .test_underwriting_screens import client, env, make_user, owner, post, signed_in, viewer  # noqa: F401

ROUTING, ACCOUNT = "111000025", "123456789"
HOW = "Called Ana at the title office on the number from the title company's website"


def page_url(loan):
    return f"/admin/loans/{loan.id}/closing"


@pytest.fixture
def loan(session, registry, company):
    return ctc_file(session, registry, company)


@pytest.fixture
def cl(registry):
    return registry.get("closing")


def item(session, cl, loan, code):
    session.expire_all()
    return next(i for i in cl.items(session, loan.id) if i.code == code)


def test_page_renders_status_checklist_and_wire_section(signed_in, loan):
    r = signed_in.get(page_url(loan))
    assert r.status_code == 200 and "Preparing" in r.text and "Checklist" in r.text
    assert "Title commitment with requirements cleared" in r.text and "No wire instructions are verified." in r.text
    assert "Right to cancel ends" in r.text and "Settlement agent" in r.text
    # Every open item but the wire one has a done button; the wire one points to the wire form.
    assert r.text.count('name="status" value="done"') == 5 and "Record the wire verification below." in r.text
    assert f'action="{page_url(loan)}/wire"' in r.text and f'action="{page_url(loan)}/update"' in r.text
    assert f'action="{page_url(loan)}/schedule"' in r.text and f'action="{page_url(loan)}/cancel"' in r.text
    assert f'action="{page_url(loan)}/close"' not in r.text and f'action="{page_url(loan)}/recording"' not in r.text
    for location in ("title_office", "attorney_office", "remote"):
        assert f'<option value="{location}"' in r.text
    for name in ("routing", "account"):
        assert f'type="password" name="{name}"' in r.text
    assert 'autocomplete="off"' in r.text
    assert page_url(loan) in signed_in.get(f"/admin/loans/{loan.id}").text


def test_loan_that_is_not_clear_to_close_has_no_closing(signed_in, session, registry, company):
    loan = registry.get("intake").start(session, company.id, section="investor", actor="owner",
                                        borrower={"full_name": "Ina Vestor", "email": "i@example.com",
                                                  "phone": "2145550101", "credit_score_estimate": 700})
    session.commit()
    r = signed_in.get(page_url(loan))
    assert r.status_code == 200 and "not clear to close yet" in r.text and "<form method=\"post\" action=\"/admin/loans" not in r.text
    assert post(signed_in, page_url(loan) + "/schedule", day="2026-12-18", location="title_office").status_code == 400


def test_checklist_done_and_waive(signed_in, session, cl, loan):
    title, insurance = item(session, cl, loan, "title_commitment_cleared"), item(session, cl, loan, "insurance_binder")
    r = post(signed_in, page_url(loan) + "/item", item_id=str(title.id), status="waived", note=" ")
    assert r.status_code == 400 and "say why the item is waived" in r.text
    assert item(session, cl, loan, "title_commitment_cleared").status == "open"
    r = post(signed_in, page_url(loan) + "/item", item_id=str(title.id), status="waived", note="Owner's policy <on file>")
    assert r.status_code == 303 and r.headers["location"].endswith("/closing?msg=waived")
    page = signed_in.get(page_url(loan) + "?msg=waived").text
    assert "Item waived." in page and "Waived" in page and "Owner&#x27;s policy &lt;on file&gt;" in page
    r = post(signed_in, page_url(loan) + "/item", item_id=str(insurance.id), status="done")
    assert r.status_code == 303 and r.headers["location"].endswith("msg=done")
    done = item(session, cl, loan, "insurance_binder")
    assert done.status == "done" and done.by == "owner@example.com"
    # The wire item cannot be marked by hand; bad ids and statuses are refused.
    wire = item(session, cl, loan, "wire_verified")
    r = post(signed_in, page_url(loan) + "/item", item_id=str(wire.id), status="done")
    assert r.status_code == 400 and "wire verification itself" in r.text
    assert post(signed_in, page_url(loan) + "/item", item_id="9999", status="done").status_code == 400
    assert post(signed_in, page_url(loan) + "/item", item_id=str(insurance.id), status="open").status_code == 400


def test_wire_shows_last_four_only_and_never_echoes_the_numbers(signed_in, session, cl, loan):
    seen = []

    def send(path, **fields):
        r = post(signed_in, page_url(loan) + path, **fields)
        seen.append(r.text)
        if r.status_code == 303:
            seen.append(signed_in.get(r.headers["location"]).text)
        return r

    seen.append(signed_in.get(page_url(loan)).text)
    r = send("/wire", routing="12345", account=ACCOUNT, verified_by="owner", how=HOW)
    assert r.status_code == 400 and "routing number is 9 digits" in r.text
    r = send("/wire", routing=ROUTING, account="12", verified_by="owner", how=HOW)
    assert r.status_code == 400 and "account number is 4 to 17 digits" in r.text
    r = send("/wire", routing=ROUTING, account=ACCOUNT, verified_by="owner", how="email")
    assert r.status_code == 400 and "how it was verified" in r.text
    assert item(session, cl, loan, "wire_verified").status == "open"
    r = send("/wire", routing=ROUTING, account=ACCOUNT, verified_by="Pat <Processor>",
             how=HOW)
    assert r.status_code == 303 and r.headers["location"].endswith("msg=wire")
    page = signed_in.get(page_url(loan)).text
    seen.append(page)
    assert "Account ending" in page and "6789" in page and "Pat &lt;Processor&gt;" in page and HOW[:30] in page
    assert item(session, cl, loan, "wire_verified").status == "done"
    assert "Wire instructions recorded as verified." in signed_in.get(page_url(loan) + "?msg=wire").text

    r = send("/wire/check", routing=ROUTING, account=ACCOUNT)
    assert r.status_code == 200 and "MATCH" in r.text and "DO NOT SEND" not in r.text
    r = send("/wire/check", routing=ROUTING, account="987654321")  # the classic swap
    assert r.status_code == 200 and "DO NOT SEND — details differ from the verified instructions" in r.text
    assert "MATCH" not in r.text.replace("DO NOT SEND", "")
    assert send("/wire/check", routing=ROUTING, account="").status_code == 400
    # The numbers are never in any page we saw (the last four digits are allowed on their own).
    for body in seen:
        assert ACCOUNT not in body and "987654321" not in body and ROUTING not in body and "12345" not in body

    r = send("/wire/change", note="Email from the title company with new bank details")
    assert r.status_code == 303 and r.headers["location"].endswith("msg=wire_change")
    page = signed_in.get(page_url(loan)).text
    assert "No wire instructions are verified." in page and "Account ending" not in page
    assert item(session, cl, loan, "wire_verified").status == "open"
    assert "No wire instructions are verified yet" in send("/wire/check", routing=ROUTING, account=ACCOUNT).text
    assert send("/wire/change", note=" ").status_code == 400


def test_update_details(signed_in, session, cl, loan):
    r = post(signed_in, page_url(loan) + "/update", agent_company="Lone Star <Title>", agent_contact="Ana",
             agent_file_no="LST-77", flood_zone="1", cash_to_close="$25,000.50", note="Bring a cashier's check")
    assert r.status_code == 303 and r.headers["location"].endswith("msg=updated")
    page = signed_in.get(page_url(loan)).text
    assert "Lone Star &lt;Title&gt;, Ana, LST-77" in page and "$25,000.50" in page and "Yes" in page
    assert "Flood insurance policy" in page and "Bring a cashier&#x27;s check" in page
    assert 'value="25000.50"' in page and " checked" in page
    r = post(signed_in, page_url(loan) + "/update", cash_to_close="lots")
    assert r.status_code == 400 and "Cash to close is not a valid amount" in r.text
    r = post(signed_in, page_url(loan) + "/update", agent_company="x" * 201)
    assert r.status_code == 400 and "Company is too long" in r.text


def test_schedule_close_and_record_round_trip(signed_in, session, registry, cl, loan):
    r = post(signed_in, page_url(loan) + "/schedule", day="2026-12-18", location="parking_lot")
    assert r.status_code == 400 and "Location is not one of the choices" in r.text
    assert post(signed_in, page_url(loan) + "/schedule", day="soon", location="title_office").status_code == 400
    r = post(signed_in, page_url(loan) + "/schedule", day="2026-12-18", location="title_office")
    assert r.status_code == 303 and r.headers["location"].endswith("msg=scheduled")
    page = signed_in.get(page_url(loan)).text
    assert "Scheduled" in page and "Fri Dec 18, 2026" in page and "Title company office" in page
    assert f'action="{page_url(loan)}/close"' in page
    r = post(signed_in, page_url(loan) + "/close", closed_on="2026-12-18")
    assert r.status_code == 400 and "Open closing items:" in r.text and "Title commitment" in r.text
    close_ready(session, registry, loan, T0 + timedelta(days=4))
    session.commit()
    assert post(signed_in, page_url(loan) + "/close", closed_on="").status_code == 400
    r = post(signed_in, page_url(loan) + "/close", closed_on="2026-12-18")
    assert r.status_code == 303 and r.headers["location"].endswith("msg=closed")
    page = signed_in.get(page_url(loan)).text
    assert "Loan marked closed" not in page and "Closed" in page and "Fri Dec 18, 2026" in page
    assert f'action="{page_url(loan)}/recording"' in page and f'action="{page_url(loan)}/schedule"' not in page
    assert f'action="{page_url(loan)}/cancel"' not in page
    r = post(signed_in, page_url(loan) + "/recording", recorded_on="2026-12-30", instrument_number=" ")
    assert r.status_code == 400 and "Instrument number is required" in r.text
    r = post(signed_in, page_url(loan) + "/recording", recorded_on="2026-12-30", instrument_number="2026-<123>")
    assert r.status_code == 303 and r.headers["location"].endswith("msg=recorded")
    page = signed_in.get(page_url(loan)).text
    assert "2026-&lt;123&gt;" in page and "Wed Dec 30, 2026" in page
    # A closed loan takes no more changes.
    assert post(signed_in, page_url(loan) + "/schedule", day="2026-12-19", location="remote").status_code == 400


def test_cancel_needs_a_reason(signed_in, session, cl, loan):
    r = post(signed_in, page_url(loan) + "/cancel", reason=" ")
    assert r.status_code == 400 and "Reason is required." in r.text
    r = post(signed_in, page_url(loan) + "/cancel", reason="Borrower withdrew")
    assert r.status_code == 303 and r.headers["location"].endswith("msg=cancelled")
    page = signed_in.get(page_url(loan)).text
    assert "Cancelled" in page and "Borrower withdrew" in page and f'action="{page_url(loan)}/schedule"' not in page


def test_consumer_closing_shows_the_disclosure_problem(signed_in, session, registry, company, monkeypatch):
    loan, cl = consumer_closing(session, registry, company, monkeypatch, purpose="purchase")
    session.commit()
    page = signed_in.get(page_url(loan)).text
    assert "Closing Disclosure figures match the settlement statement" in page
    assert f"/admin/loans/{loan.id}/disclosures" in page
    r = post(signed_in, page_url(loan) + "/schedule", day="2026-12-18", location="title_office")
    assert r.status_code == 400 and "Cannot close that day" in r.text and "No Closing Disclosure has been received" in r.text
    assert cl.get(session, loan.id).status == "preparing"


def test_csrf_is_required(signed_in, session, cl, loan):
    data = {"item_id": "1", "status": "done", "routing": ROUTING, "account": ACCOUNT, "verified_by": "x", "how": HOW,
            "note": "x", "day": "2026-12-18", "location": "title_office", "closed_on": "2026-12-18",
            "reason": "x", "recorded_on": "2026-12-30", "instrument_number": "1"}
    for path in ("update", "schedule", "close", "cancel", "recording", "item", "wire", "wire/change", "wire/check"):
        assert signed_in.post(f"{page_url(loan)}/{path}", data=data).status_code == 403
        assert signed_in.post(f"{page_url(loan)}/{path}", data={"csrf_token": "wrong", **data}).status_code == 403
    assert cl.get(session, loan.id).status == "preparing" and cl.get(session, loan.id).wire_fingerprint is None


def test_viewer_can_read_but_not_change(client, session, viewer, cl, loan):
    login(client, viewer)
    r = client.get(page_url(loan))
    assert r.status_code == 200 and "Checklist" in r.text
    assert 'method="post" action="/admin/loans' not in r.text and 'type="password"' not in r.text
    for path, data in (("update", {}), ("schedule", {"day": "2026-12-18", "location": "title_office"}),
                       ("close", {"closed_on": "2026-12-18"}), ("cancel", {"reason": "x"}),
                       ("recording", {"recorded_on": "2026-12-30", "instrument_number": "1"}),
                       ("item", {"item_id": "1", "status": "done"}),
                       ("wire", {"routing": ROUTING, "account": ACCOUNT, "verified_by": "x", "how": HOW}),
                       ("wire/change", {"note": "x"}), ("wire/check", {"routing": ROUTING, "account": ACCOUNT})):
        assert post(client, f"{page_url(loan)}/{path}", **data).status_code == 403
    assert cl.get(session, loan.id).status == "preparing" and cl.get(session, loan.id).wire_fingerprint is None


def test_signed_out_user_is_redirected(factory, registry, loan):
    r = new_client(factory, registry).get(page_url(loan))
    assert r.status_code == 303 and r.headers["location"] == "/admin/sign-in"
    r = new_client(factory, registry).post(page_url(loan) + "/schedule", data={})
    assert r.status_code == 303 and r.headers["location"] == "/admin/sign-in"


def test_other_companys_file_is_not_found(signed_in, session, registry):
    other = Company(slug="other", name="Other")
    session.add(other)
    session.commit()
    foreign = registry.get("intake").start(session, other.id, section="investor", actor="t",
                                           borrower={"full_name": "Eve Other", "email": "eve@example.com",
                                                     "phone": "2145550101", "credit_score_estimate": 700})
    session.commit()
    assert signed_in.get(page_url(foreign)).status_code == 404
    assert post(signed_in, page_url(foreign) + "/cancel", reason="x").status_code == 404
    assert post(signed_in, page_url(foreign) + "/wire/check", routing=ROUTING, account=ACCOUNT).status_code == 404
    assert session.scalars(select(Company)).all()
