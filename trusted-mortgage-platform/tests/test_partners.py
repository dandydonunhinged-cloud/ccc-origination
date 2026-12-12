from datetime import timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import bus, sentinel
from tmap.kernel.models import Event
from tmap.pods.partners import tools

from .conftest import T0


def agent(session, registry, company, email="agent@realty.example"):
    return registry.get("partners").add_partner(session, company.id, kind="agent", full_name="Pat Agent",
                                                email=email, business="Realty Co", license_no="TX-123", state="TX",
                                                actor="owner")


def signed_in(session, registry, company, partner, now=T0):
    pp = registry.get("partners")
    pp.request_link(session, company.id, partner.email, ip="1.2.3.4", now=now)
    pp.deliver(session)
    raw = pp.mailer.sent[-1]["body"].split("/partners/link/")[1].split()[0]
    ps, token = pp.redeem(session, company.id, raw, now=now)
    return ps, token


def test_partner_accounts_have_unique_codes_and_emails(session, registry, company):
    p = agent(session, registry, company)
    assert len(p.code) == 8 and not set(p.code) & set("01OIL")
    with pytest.raises(ValueError, match="already exists"):
        agent(session, registry, company, email="AGENT@realty.example ")
    assert registry.get("partners").referral_link(session, p).endswith(f"/?ref={p.code}")


def test_sign_in_links_are_single_use_and_reveal_nothing(session, registry, company):
    pp = registry.get("partners")
    p = agent(session, registry, company)
    pp.request_link(session, company.id, "nobody@example.com", ip="1.2.3.4", now=T0)
    pp.deliver(session)
    assert pp.mailer.sent == []
    ps, token = signed_in(session, registry, company, p)
    raw = pp.mailer.sent[-1]["body"].split("/partners/link/")[1].split()[0]
    assert pp.redeem(session, company.id, raw, now=T0) is None             # used once
    assert pp.authenticate(session, company.id, token, now=T0 + timedelta(minutes=20)) is not None
    assert pp.authenticate(session, company.id, token, now=T0 + timedelta(minutes=51)) is None   # idle
    ps2, token2 = signed_in(session, registry, company, p)
    pp.set_active(session, p, active=False, actor="owner")
    assert pp.authenticate(session, company.id, token2, now=T0) is None   # suspended: signed out
    for _ in range(5):
        pp.request_link(session, company.id, p.email, ip="9.9.9.9", now=T0)
    pp.deliver(session)
    assert len(pp.mailer.sent) == 2      # suspended partners get no links


def test_a_referral_becomes_a_lead_without_the_automated_sequence(session, registry, company):
    from tmap.pods.crm.pod import Lead
    from tmap.pods.outreach.pod import Enrolment
    pp = registry.get("partners")
    p = agent(session, registry, company)
    ps, _ = signed_in(session, registry, company, p)
    with pytest.raises(ValueError, match="asked to hear from us"):
        pp.submit_referral(session, ps, full_name="Bo Buyer", email="bo@example.com", phone=None, state="TX",
                           segment="investor", borrower_asked=False)
    with pytest.raises(ValueError, match="phone number is not valid"):
        pp.submit_referral(session, ps, full_name="Bo Buyer", email="bo@example.com", phone="555", state="TX",
                           segment="investor", borrower_asked=True)
    with pytest.raises(ValueError, match="purpose must be"):
        pp.submit_referral(session, ps, full_name="Bo Buyer", email="bo@example.com", phone=None, state="TX",
                           segment="investor", purpose="a very long purpose", borrower_asked=True)
    r = pp.submit_referral(session, ps, full_name="Bo Buyer", email="bo@example.com", phone="512-555-0100",
                           state="TX", segment="investor", purpose="purchase", borrower_asked=True, now=T0)
    with pytest.raises(ValueError, match="last 30 days"):
        pp.submit_referral(session, ps, full_name="Bo Buyer", email="BO@example.com", phone=None, state="TX",
                           segment="investor", borrower_asked=True, now=T0 + timedelta(days=1))
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=1))
    lead = session.scalars(select(Lead).where(Lead.source == "partner")).one()
    assert lead.referral_code == p.code and r.lead_id == lead.id
    assert lead.score_detail.get("partner_referral") == 15
    assert not session.scalars(select(Enrolment).where(Enrolment.lead_id == lead.id)).all()
    contact = registry.get("crm").contact_card(session, lead.contact_id)
    assert not contact["consent_email"] and not contact["consent_sms"]


def test_a_web_lead_with_a_partners_code_is_credited_to_them(session, registry, company):
    pp = registry.get("partners")
    p = agent(session, registry, company)
    from tmap.pods.capture.pod import LeadIn
    registry.get("capture").submit(session, company.id, LeadIn(
        full_name="Web Person", email="web@example.com", segment="investor", state="TX", consent_email=True,
        referral_code=p.code.lower()), now=T0)
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=1))
    ps, _ = signed_in(session, registry, company, p)
    [row] = pp.my_referrals(session, ps)
    assert row["name"] == "Web Person" and row["status"] == "Received"


def test_partners_see_only_their_own_and_only_the_stage_once_shared(session, registry, company):
    from tmap.pods.partners.pod import Referral
    pp = registry.get("partners")
    a, b = agent(session, registry, company), agent(session, registry, company, email="other@realty.example")
    psa, _ = signed_in(session, registry, company, a)
    psb, _ = signed_in(session, registry, company, b)
    r = pp.submit_referral(session, psa, full_name="Cy Client", email="cy@example.com", phone=None, state="TX",
                           segment="investor", borrower_asked=True, now=T0)
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=1))
    assert pp.my_referrals(session, psb) == []
    r.loan_file_id = 999
    for i, ev in enumerate(("loan.submitted", "loan.funded", "loan.closed")):
        pp.on_loan_event(session, type("E", (), {"type": ev, "payload": {"loan_file_id": 999},
                                                 "created_at": T0 + timedelta(days=i + 1)})())
    assert r.milestone == "loan.funded"         # never moves backwards
    [row] = pp.my_referrals(session, psa)
    assert row["status"] == "Received" and not row["shared"]
    with pytest.raises(ValueError, match="how the borrower agreed"):
        pp.record_sharing(session, r, allowed=True, actor="owner", note="ok")
    pp.record_sharing(session, r, allowed=True, actor="owner", note="Signed authorization in documents, 2027-01-04")
    [row] = pp.my_referrals(session, psa)
    assert row["status"] == "Funded" and set(row) == {"id", "name", "referred_on", "status", "updated_on", "shared"}
    assert session.get(Referral, r.id).partner_id == a.id


def test_unlinked_referrals_are_sent_again_three_times_at_most(session, registry, company):
    pp = registry.get("partners")
    p = agent(session, registry, company)
    ps, _ = signed_in(session, registry, company, p)
    r = pp.submit_referral(session, ps, full_name="Di", email="di@example.com", phone=None, state="TX",
                           segment="investor", borrower_asked=True, now=T0)
    session.commit()   # the bus never runs: the CRM never sees it
    for i in range(1, 5):
        sentinel.run_checks(session, registry, now=T0 + timedelta(minutes=11 * i))
    assert r.send_count == 3
    assert len(session.scalars(select(Event).where(Event.type == "partner.referral.submitted")).all()) == 3
    assert pp.optimize(session, T0 + timedelta(hours=1))[0]["never_reached_crm"] == [r.id]


def test_listings_belong_to_their_partner(session, registry, company):
    pp = registry.get("partners")
    a, b = agent(session, registry, company), agent(session, registry, company, email="b@realty.example")
    psa, _ = signed_in(session, registry, company, a)
    psb, _ = signed_in(session, registry, company, b)
    with pytest.raises(ValueError, match="full address"):
        pp.add_listing(session, psa, address="1 Main", city="Austin", state="Texas", zip="78701",
                       property_type="sfr", price="350000")
    lst = pp.add_listing(session, psa, address="1 Main", city="Austin", state="tx", zip="78701",
                         property_type="2-4", units=2, price="350,000", rent="3,200")
    assert lst.state == "TX" and lst.price_cents == 350_000_00 and lst.rent_cents == 3_200_00
    with pytest.raises(ValueError, match="no such listing"):
        pp.set_listing_status(session, psb, lst.id, "withdrawn")
    pp.set_listing_status(session, psa, lst.id, "pending")
    assert [x.id for x in pp.my_listings(session, psa)] == [lst.id] and pp.my_listings(session, psb) == []
    assert pp.mls_enabled(session, company.id) is False


def test_analysis_tools_match_worked_figures():
    assert str(tools.payment(300000, "6.5", 360)) == "1896.20"
    assert str(tools.payment(400000, "10.875", 12, interest_only=True)) == "3625.00"
    d = tools.dscr(rent=2400, taxes_yearly=4800, insurance_yearly=1800, amount=250000, rate_pct="7.5")
    assert d["principal_and_interest"] == "1748.04" and d["monthly_housing_cost"] == "2298.04"
    assert d["dscr"] == "1.04" and "not a loan offer" in d["notice"]
    m = tools.max_purchase(monthly_income=10000, monthly_debts=500, rate_pct="6.5", down_payment_pct="10")
    assert m["max_payment"] == "3800.00" and 480000 < float(m["max_price"]) < 500000
    f = tools.flip(purchase=200000, rehab=50000, after_repair_value=350000, months=6, rate_pct="11")
    assert f["loan_amount"] == "225000.00" and f["interest_carry"] == "12375.00"
    with pytest.raises(ValueError, match="not a number"):
        tools.payment("lots", 6, 360)
    with pytest.raises(ValueError, match="out of range"):
        tools.payment(100000, 45, 360)
