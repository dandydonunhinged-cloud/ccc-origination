from datetime import date

import pytest
from sqlalchemy import select

from tmap.kernel.models import Company
from tmap.pods.disclosures.pod import ChangedCircumstance, Disclosure

from .test_disclosures import consumer_application
from .test_underwriting_screens import client, env, make_user, owner, post, signed_in, viewer  # noqa: F401


def page_url(loan):
    return f"/admin/loans/{loan.id}/disclosures"


@pytest.fixture
def loan(session, registry, company):
    return consumer_application(session, registry, company)


def le_form(**extra):
    data = {"kind": "le", "issued_by": "lender", "lender_name": "Home Lending", "method": "email",
            "sent_on": "2026-12-09", "apr": "6.812", "rate_pct": "6.5", "fee_name_0": "Origination",
            "fee_amount_0": "1000", "fee_bucket_0": "zero", "fee_name_1": "Title", "fee_amount_1": "1,200.00",
            "fee_bucket_1": "ten_percent"}
    data.update(extra)
    return data


def cd_form(**extra):
    data = {"kind": "cd", "issued_by": "lender", "lender_name": "Home Lending", "method": "email",
            "sent_on": "2026-12-14", "acknowledged_on": "2026-12-14", "receipt_evidence": "e-sign 12/14 10:02",
            "product": "30 Year Fixed", "fee_name_0": "Origination", "fee_amount_0": "1000", "fee_bucket_0": "zero",
            "fee_name_1": "Title", "fee_amount_1": "1350", "fee_bucket_1": "ten_percent"}
    data.update(extra)
    return data


def test_page_renders_with_blockers_and_forms(signed_in, loan):
    r = signed_in.get(page_url(loan))
    assert r.status_code == 200 and "When can it close?" in r.text
    assert "No closing date can be given yet" in r.text and "Nothing to show." in r.text
    assert f'action="{page_url(loan)}/record"' in r.text and f'action="{page_url(loan)}/circumstance"' in r.text
    assert "Texas home equity notice" not in r.text  # a purchase in Texas is not a home equity loan
    assert f"/admin/loans/{loan.id}/closing" in r.text
    assert "/admin/loans/%d/disclosures" % loan.id in signed_in.get(f"/admin/loans/{loan.id}").text


def test_record_estimate_and_closing_disclosure_then_check_dates(signed_in, session, loan):
    r = post(signed_in, page_url(loan) + "/record", **le_form())
    assert r.status_code == 303 and r.headers["location"].endswith("/disclosures?msg=disclosure")
    page = signed_in.get(page_url(loan) + "?msg=disclosure").text
    assert "Disclosure recorded." in page and "Loan Estimate" in page and "Home Lending" in page
    assert "2026-12-12" in page  # received: mailbox rule
    # Errors come back as page messages.
    r = post(signed_in, page_url(loan) + "/record", **le_form())
    assert r.status_code == 400 and "already recorded" in r.text
    r = post(signed_in, page_url(loan) + "/record", **cd_form(issued_by="company", template_key="closing_disclosure"))
    assert r.status_code == 400 and "no approved wording" in r.text
    r = post(signed_in, page_url(loan) + "/record", **cd_form(sent_on="2026-02-31"))
    assert r.status_code == 400 and "Sent on must be a real date." in r.text
    r = post(signed_in, page_url(loan) + "/record", **cd_form(fee_name_2="Orphan"))
    assert r.status_code == 400 and "needs both a name and an amount" in r.text
    r = post(signed_in, page_url(loan) + "/record", **cd_form(receipt_evidence=""))
    assert r.status_code == 400 and "needs its evidence" in r.text
    assert len(session.scalars(select(Disclosure)).all()) == 1

    assert post(signed_in, page_url(loan) + "/record", **cd_form()).status_code == 303
    page = signed_in.get(page_url(loan)).text
    assert "Earliest closing date: Thu Dec 17, 2026" in page and "Closing Disclosure" in page
    assert "refund of $30.00 is owed" in page and "Title: " not in page  # a ten-percent excess, not a line item
    assert "Ten-percent fees total $1,350.00" in page

    page = signed_in.get(page_url(loan) + "?check=2026-12-16").text
    assert "may not close on Wed Dec 16, 2026" in page and "The earliest closing date is Thu Dec 17, 2026" in page
    assert "May close on this date" not in page
    page = signed_in.get(page_url(loan) + "?check=2026-12-17").text
    assert "May close on this date" in page
    assert "not a real date" in signed_in.get(page_url(loan) + "?check=nonsense").text


def test_changed_circumstance_form(signed_in, session, loan):
    post(signed_in, page_url(loan) + "/record", **le_form())
    r = post(signed_in, page_url(loan) + "/circumstance", reason="made_up", detail="x", learned_on="2026-12-10")
    assert r.status_code == 400 and "Reason is not one of the choices" in r.text
    r = post(signed_in, page_url(loan) + "/circumstance", reason="new_information", detail=" ", learned_on="2026-12-10")
    assert r.status_code == 400 and "What changed is required." in r.text
    r = post(signed_in, page_url(loan) + "/circumstance", reason="new_information", detail="Second <appraisal> needed",
             learned_on="2026-12-10")
    assert r.status_code == 303 and r.headers["location"].endswith("msg=circumstance")
    cc = session.scalars(select(ChangedCircumstance)).one()
    page = signed_in.get(page_url(loan)).text
    assert "Second &lt;appraisal&gt; needed" in page and "Second <appraisal>" not in page
    assert "2026-12-15" in page and "Not yet" in page and f'<option value="{cc.id}">' in page
    assert "No Closing Disclosure has been received" in signed_in.get(page_url(loan) + "?check=2027-02-01").text
    # Answer it with a revised estimate through the form.
    r = post(signed_in, page_url(loan) + "/record", **le_form(kind="revised_le", sent_on="2026-12-14",
                                                              changed_circumstance_id=str(cc.id)))
    assert r.status_code == 303
    session.expire_all()
    assert session.get(ChangedCircumstance, cc.id).disclosure_id is not None
    assert "Revised Loan Estimate" in signed_in.get(page_url(loan)).text
    post(signed_in, page_url(loan) + "/record", **cd_form(sent_on="2026-12-21", acknowledged_on="", receipt_evidence=""))
    r = post(signed_in, page_url(loan) + "/circumstance", reason="rate_lock", detail="locked", learned_on="2026-12-22")
    assert r.status_code == 400 and "revised Closing Disclosure" in r.text


def test_texas_home_equity_notice_and_findings(signed_in, session, registry, company):
    loan = consumer_application(session, registry, company, purpose="cash_out", cash_out=50_000)
    page = signed_in.get(page_url(loan)).text
    assert "Texas home equity notice" in page and f'action="{page_url(loan)}/texas"' in page
    post(signed_in, page_url(loan) + "/record", kind="le", issued_by="lender", lender_name="X", method="in_person",
         sent_on="2026-12-08")
    post(signed_in, page_url(loan) + "/record", kind="cd", issued_by="lender", lender_name="X", method="in_person",
         sent_on="2026-12-14", loan_amount="300000", fee_name_0="Origination", fee_amount_0="6,100",
         fee_bucket_0="zero")
    page = signed_in.get(page_url(loan)).text
    assert "Texas 2% limit" in page and "Texas home equity notice" in page
    assert "Texas home equity 12-day notice" in signed_in.get(page_url(loan) + "?check=2027-01-05").text
    r = post(signed_in, page_url(loan) + "/texas", given_on="2026-12-10", method="carrier pigeon")
    assert r.status_code == 400 and "How is not one of the choices" in r.text
    r = post(signed_in, page_url(loan) + "/texas", given_on="2026-12-10", method="in_person")
    assert r.status_code == 303 and r.headers["location"].endswith("msg=texas")
    page = signed_in.get(page_url(loan)).text
    assert "Given on Thu Dec 10, 2026" in page and "Earliest closing date: Tue Dec 22, 2026" in page


def test_texas_notice_refused_when_it_does_not_apply(signed_in, loan):
    r = post(signed_in, page_url(loan) + "/texas", given_on="2026-12-10", method="in_person")
    assert r.status_code == 400 and "does not apply" in r.text


def test_other_sections_are_told_disclosures_are_for_consumer_loans(signed_in, session, registry, company):
    inv = registry.get("intake").start(session, company.id, section="investor", actor="owner",
                                       borrower={"full_name": "Ina Vestor", "email": "i@example.com",
                                                 "phone": "2145550101", "credit_score_estimate": 700})
    session.commit()
    r = signed_in.get(page_url(inv))
    assert r.status_code == 200 and "Disclosures apply to consumer loans" in r.text and "<form method=\"post\" action=\"/admin/loans" not in r.text
    assert post(signed_in, page_url(inv) + "/record", **le_form()).status_code == 400
    assert "/disclosures" not in signed_in.get(f"/admin/loans/{inv.id}").text


def test_csrf_is_required(signed_in, session, loan):
    for path in ("record", "circumstance", "texas"):
        assert signed_in.post(f"{page_url(loan)}/{path}", data=le_form()).status_code == 403
        assert signed_in.post(f"{page_url(loan)}/{path}", data={"csrf_token": "wrong", **le_form()}).status_code == 403
    assert session.scalars(select(Disclosure)).all() == []


def test_viewer_can_read_but_not_change(client, session, viewer, loan, registry):
    from .test_admin_screens import login
    registry.get("disclosures").record(session, loan, kind="le", issued_by="lender", lender_name="X", method="in_person",
                                       sent_on=date(2026, 12, 8), actor="owner")
    session.commit()
    login(client, viewer)
    r = client.get(page_url(loan))
    assert r.status_code == 200 and "Disclosures given" in r.text
    assert 'method="post" action="/admin/loans' not in r.text and "Record a disclosure" not in r.text
    assert post(client, page_url(loan) + "/record", **le_form(kind="revised_le")).status_code == 403
    assert post(client, page_url(loan) + "/circumstance", reason="rate_lock", detail="x",
                learned_on="2026-12-10").status_code == 403


def test_other_company_is_not_found(signed_in, session, registry, loan):
    other = Company(slug="other", name="Other")
    session.add(other)
    session.commit()
    foreign = registry.get("intake").start(session, other.id, section="consumer", actor="t",
                                           borrower={"full_name": "Eve Other", "email": "eve@example.com"})
    session.commit()
    assert signed_in.get(page_url(foreign)).status_code == 404
    assert post(signed_in, page_url(foreign) + "/record", **le_form()).status_code == 404


def test_signed_out(factory, registry, loan):
    from .test_admin_screens import new_client
    c = new_client(factory, registry)
    r = c.get(page_url(loan))
    assert r.status_code == 303 and r.headers["location"] == "/admin/sign-in"
