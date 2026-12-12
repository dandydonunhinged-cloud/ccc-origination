import re

import pytest
from sqlalchemy import select

from tmap.pods.partners.pod import Listing, Partner, Referral
from tmap.pods.partners.screens import COOKIE, EXPIRED, SENT
from tmap.pods.partners import tools

from .test_admin_screens import csrf as staff_csrf, login, new_client
from .test_partners import agent as make_agent

REFERRAL = dict(full_name="Bo Buyer", email="bo@example.com", phone="512-555-0100", state="TX",
                segment="investor", purpose="purchase", note="Wants a duplex", borrower_asked="on")
LISTING = dict(address="1 Main St", city="Austin", state="TX", zip="78701", property_type="2-4", units="2",
               price="350,000", rent="3,200")


@pytest.fixture
def pp(registry):
    return registry.get("partners")


@pytest.fixture
def partner(session, registry, company):
    p = make_agent(session, registry, company)
    session.commit()
    return p


@pytest.fixture
def other(session, registry, company):
    p = make_agent(session, registry, company, email="other@realty.example")
    session.commit()
    return p


def deliver(factory, pp):
    with factory() as s:
        pp.deliver(s)
        s.commit()


def link_in_mail(pp) -> str:
    return pp.mailer.sent[-1]["body"].split("/partners/link/")[1].split()[0]


def sign_in(factory, registry, partner, client=None):
    pp = registry.get("partners")
    client = client or new_client(factory, registry)
    assert client.post("/partners/sign-in", data={"email": partner.email}).status_code == 200
    deliver(factory, pp)
    r = client.post(f"/partners/link/{link_in_mail(pp)}")
    assert r.status_code == 303 and r.headers["location"] == "/partners"
    return client


@pytest.fixture
def pc(factory, registry, partner):
    """A client signed in as `partner`."""
    return sign_in(factory, registry, partner)


def token(client, path="/partners") -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text).group(1)


def post(client, path, **fields):
    return client.post(path, data={"csrf_token": token(client), **fields})


def spost(client, path, **fields):
    """A staff POST, with the staff CSRF token."""
    return client.post(path, data={"csrf_token": staff_csrf(client), **fields})


def referrals(session, partner):
    session.expire_all()
    return session.scalars(select(Referral).where(Referral.partner_id == partner.id)).all()


# -- sign-in -------------------------------------------------------------------------------------
def test_requesting_a_link_gives_the_same_page_for_known_and_unknown_addresses(factory, registry, partner, pp):
    c = new_client(factory, registry)
    known = c.post("/partners/sign-in", data={"email": partner.email})
    unknown = c.post("/partners/sign-in", data={"email": "nobody@example.com"})
    assert known.status_code == unknown.status_code == 200
    assert known.text == unknown.text and SENT in known.text
    deliver(factory, pp)
    assert len(pp.mailer.sent) == 1 and pp.mailer.sent[0]["to"] == partner.email


def test_the_link_page_only_shows_a_button_and_the_post_signs_in(factory, registry, partner, pp):
    c = new_client(factory, registry)
    c.post("/partners/sign-in", data={"email": partner.email})
    deliver(factory, pp)
    raw = link_in_mail(pp)
    r = c.get(f"/partners/link/{raw}")
    assert r.status_code == 200 and "<button>" in r.text and COOKIE not in r.headers.get("set-cookie", "")
    assert c.get("/partners/listings").status_code == 303          # opening the link signed nobody in
    r = c.post(f"/partners/link/{raw}")
    assert r.status_code == 303 and r.headers["location"] == "/partners"
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"{COOKIE}=") and "HttpOnly" in cookie and "Path=/partners" in cookie
    assert "Secure" in cookie and "samesite=lax" in cookie.lower() and COOKIE != "tmap_portal"
    assert c.get("/partners/listings").status_code == 200


def test_a_used_or_made_up_link_fails(factory, registry, partner, pp):
    c = new_client(factory, registry)
    c.post("/partners/sign-in", data={"email": partner.email})
    deliver(factory, pp)
    raw = link_in_mail(pp)
    assert c.post(f"/partners/link/{raw}").status_code == 303
    again = new_client(factory, registry)
    assert EXPIRED in again.get(f"/partners/link/{raw}").text
    r = again.post(f"/partners/link/{raw}")
    assert r.status_code == 200 and EXPIRED in r.text and "set-cookie" not in r.headers
    assert EXPIRED in again.post("/partners/link/not-a-real-link").text


# -- sessions and cookies ----------------------------------------------------------------------------
def test_partner_pages_need_the_partner_cookie_and_the_staff_cookie_does_not_open_them(
        factory, registry, partner, owner, pc):
    anon = new_client(factory, registry)
    for path in ("/partners/listings", "/partners/tools"):
        r = anon.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/partners"
    home = anon.get("/partners")
    assert home.status_code == 200 and "Email me a sign-in link" in home.text
    staff = new_client(factory, registry)
    login(staff, owner)
    assert staff.get("/admin/partners").status_code == 200
    assert staff.get("/partners/listings").status_code == 303
    assert "Email me a sign-in link" in staff.get("/partners").text
    # a staff cookie value presented as the partner cookie is no better
    staff_value = next(v for k, v in staff.cookies.items() if k != COOKIE)
    forged = new_client(factory, registry)
    forged.cookies.set(COOKIE, staff_value, path="/partners")
    assert forged.get("/partners/listings").status_code == 303
    # and the partner session does not open staff pages
    for path in ("/admin/partners", f"/admin/partners/{partner.id}", "/admin"):
        r = pc.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/admin/sign-in"


def test_pages_are_not_cached_and_carry_the_security_headers(pc):
    for path in ("/partners", "/partners/listings", "/partners/tools"):
        r = pc.get(path)
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["x-frame-options"] == "DENY" and "default-src 'none'" in r.headers["content-security-policy"]
        assert "<script" not in r.text


def test_every_partner_post_needs_the_csrf_token(pc, session, partner):
    lst = None
    assert pc.post("/partners/referrals", data=REFERRAL).status_code == 403
    assert pc.post("/partners/referrals", data={**REFERRAL, "csrf_token": "wrong"}).status_code == 403
    assert referrals(session, partner) == []
    assert pc.post("/partners/listings", data=LISTING).status_code == 403
    post(pc, "/partners/listings", **LISTING)
    session.expire_all()
    lst = session.scalars(select(Listing)).one()
    assert pc.post(f"/partners/listings/{lst.id}/status", data={"status": "sold"}).status_code == 403
    assert pc.post("/partners/tools/payment", data={"amount": "1", "rate_pct": "1", "term_months": "12"}
                   ).status_code == 403
    assert pc.post("/partners/sign-out", data={}).status_code == 403
    session.expire_all()
    assert session.get(Listing, lst.id).status == "active"
    assert pc.get("/partners").status_code == 200      # still signed in after every refusal


def test_sign_out_ends_the_session(pc):
    r = post(pc, "/partners/sign-out")
    assert r.status_code == 303 and r.headers["location"] == "/partners"
    assert pc.get("/partners/listings").status_code == 303


# -- dashboard and referrals -----------------------------------------------------------------------
def test_dashboard_shows_the_link_and_code(pc, partner):
    page = pc.get("/partners").text
    assert partner.code in page and f"/?ref={partner.code}" in page and "No referrals yet" in page


def test_the_referral_form_requires_the_checkbox(pc, session, partner):
    assert 'name="borrower_asked" value="on" required' in pc.get("/partners").text
    bad = {k: v for k, v in REFERRAL.items() if k != "borrower_asked"}
    r = post(pc, "/partners/referrals", **bad)
    assert r.status_code == 400 and "Only refer someone who has asked to hear from us" in r.text
    assert "Bo Buyer" in r.text.split("Refer someone")[1]        # the typed values come back for another try
    assert referrals(session, partner) == []
    r = post(pc, "/partners/referrals", **REFERRAL)
    assert r.status_code == 303 and r.headers["location"] == "/partners?msg=referred"
    [row] = referrals(session, partner)
    assert row.full_name == "Bo Buyer" and row.segment == "investor"
    page = pc.get("/partners").text
    assert "Bo Buyer" in page and "Received" in page
    again = post(pc, "/partners/referrals", **REFERRAL)
    assert again.status_code == 400 and "last 30 days" in again.text
    assert post(pc, "/partners/referrals", **{**REFERRAL, "email": "x@example.com", "segment": "weird"}
                ).status_code == 400


def test_a_partner_never_sees_anothers_referrals_or_listings(factory, registry, session, pc, partner, other):
    post(pc, "/partners/referrals", **REFERRAL)
    post(pc, "/partners/listings", **LISTING)
    oc = sign_in(factory, registry, other)
    for path in ("/partners", "/partners/listings"):
        page = oc.get(path).text
        assert "Bo Buyer" not in page and "1 Main St" not in page and partner.code not in page
    [lst] = session.scalars(select(Listing)).all()
    r = post(oc, f"/partners/listings/{lst.id}/status", status="withdrawn")
    assert r.status_code == 404 and "1 Main St" not in r.text
    assert post(oc, "/partners/listings/9999/status", status="withdrawn").text.split("<h1>")[1] == \
        r.text.split("<h1>")[1]                                   # same answer as one that does not exist
    session.expire_all()
    assert session.get(Listing, lst.id).status == "active"


def test_the_dashboard_shows_only_what_my_referrals_returns_and_no_loan_numbers(
        session, registry, pc, partner, pp, company):
    post(pc, "/partners/listings", **LISTING)                       # a $350,000 listing of the same partner
    post(pc, "/partners/referrals", **REFERRAL)
    [r] = referrals(session, partner)
    r.loan_file_id, r.milestone = 4321, "loan.funded"
    session.commit()
    page = pc.get("/partners").text
    assert "Received" in page and "Funded" not in page             # not shared yet: still just "Received"
    pp.record_sharing(session, r, allowed=True, actor="owner", note="Signed authorization on file")
    session.commit()
    page = pc.get("/partners").text
    assert "Funded" in page
    rows = re.findall(r"<tr><td>.*?</tr>", page)
    assert len(rows) == 1
    cells = re.findall(r"<td>(.*?)</td>", rows[0])
    assert cells[0] == "Bo Buyer" and len(cells) == 5 and cells[2] == "Funded"
    for forbidden in ("$", "350,000", "4321", "rate", "Rate", "amount", "bo@example.com", "512"):
        assert forbidden not in page.split("<h2>Refer someone</h2>")[0].split("</header>")[1]


# -- listings ---------------------------------------------------------------------------------------
def test_listings_can_be_added_and_changed(pc, session, partner):
    assert "no listings yet" in pc.get("/partners/listings").text
    r = post(pc, "/partners/listings", **LISTING)
    assert r.status_code == 303 and r.headers["location"] == "/partners/listings?msg=listing"
    page = pc.get("/partners/listings").text
    assert "1 Main St, Austin, TX 78701" in page and "$350,000.00" in page and "$3,200.00" in page
    bad = post(pc, "/partners/listings", **{**LISTING, "state": "Texas"})
    assert bad.status_code == 400 and "state" in bad.text.lower()
    assert post(pc, "/partners/listings", **{**LISTING, "price": "lots"}).status_code == 400
    assert post(pc, "/partners/listings", **{**LISTING, "property_type": "castle"}).status_code == 400
    session.expire_all()
    lst = session.scalars(select(Listing)).one()
    r = post(pc, f"/partners/listings/{lst.id}/status", status="pending")
    assert r.status_code == 303
    session.expire_all()
    assert session.get(Listing, lst.id).status == "pending"
    assert post(pc, f"/partners/listings/{lst.id}/status", status="bogus").status_code == 400
    assert post(pc, "/partners/listings/abc/status", status="sold").status_code == 404


# -- tools ----------------------------------------------------------------------------------------------
def test_the_tools_page_is_public_and_computes_the_worked_payment(factory, registry):
    anon = new_client(factory, registry)
    assert anon.get("/tools").status_code == 200
    r = anon.post("/tools/payment", data={"amount": "300000", "rate_pct": "6.5", "term_months": "360"})
    assert r.status_code == 200 and "1,896.20" in r.text and tools.NOTICE in r.text
    bad = anon.post("/tools/payment", data={"amount": "lots", "rate_pct": "6.5", "term_months": "360"})
    assert bad.status_code == 422 and "not a number" in bad.text
    assert anon.post("/tools/nothing", data={}).status_code == 404


def test_the_partner_tools_compute_all_four_results(pc):
    r = post(pc, "/partners/tools/payment", amount="300000", rate_pct="6.5", term_months="360")
    assert r.status_code == 200 and "$1,896.20" in r.text and tools.NOTICE in r.text
    r = post(pc, "/partners/tools/dscr", rent="2400", taxes_yearly="4800", insurance_yearly="1800", hoa_monthly="0",
             amount="250000", rate_pct="7.5", term_months="360")
    assert "$2,298.04" in r.text and "1.04" in r.text and "covers the payment" in r.text
    r = post(pc, "/partners/tools/max-price", monthly_income="10000", monthly_debts="500", rate_pct="6.5",
             down_payment_pct="10", taxes_insurance_pct_yearly="2.5", dti_pct="43", term_months="360")
    assert "$3,800.00" in r.text
    r = post(pc, "/partners/tools/flip", purchase="200000", rehab="50000", after_repair_value="350000", months="6",
             rate_pct="11", points_pct="2", closing_costs_pct="3", selling_costs_pct="8", ltc_pct="90")
    assert "$225,000.00" in r.text and "$12,375.00" in r.text
    r = post(pc, "/partners/tools/payment", amount="1", rate_pct="45", term_months="360")
    assert r.status_code == 400 and "out of range" in r.text


# -- staff ------------------------------------------------------------------------------------------------
def test_adding_and_suspending_a_partner_is_for_the_owner_only(factory, registry, session, owner, viewer, signed_in):
    form = dict(kind="agent", full_name="New Agent", email="new@realty.example", business="New Realty",
                state="tx", phone="", license_no="")
    page = signed_in.get("/admin/partners")
    assert "Add a partner" in page.text
    r = spost(signed_in, "/admin/partners", **form)
    assert r.status_code == 303 and r.headers["location"] == "/admin/partners?msg=added"
    session.expire_all()
    new = session.scalars(select(Partner).where(Partner.email == "new@realty.example")).one()
    assert new.state == "TX" and new.created_by == owner.email
    page = signed_in.get("/admin/partners").text
    assert "New Agent" in page and new.code in page and "Partner added." not in page
    dup = spost(signed_in, "/admin/partners", **form)
    assert dup.status_code == 400 and "already exists" in dup.text
    vc = new_client(factory, registry)
    login(vc, viewer)
    page = vc.get("/admin/partners")
    assert page.status_code == 200 and "New Agent" in page.text and "Add a partner" not in page.text
    assert spost(vc, "/admin/partners", **{**form, "email": "x@realty.example"}).status_code == 403
    assert spost(vc, f"/admin/partners/{new.id}/active", active="0").status_code == 403
    assert vc.post("/admin/partners", data=form).status_code == 403          # and no token at all
    session.expire_all()
    assert new.active and session.scalars(select(Partner).where(Partner.email == "x@realty.example")).first() is None


def test_the_list_counts_referrals_and_funded_loans(session, signed_in, partner, other, pc):
    post(pc, "/partners/referrals", **REFERRAL)
    post(pc, "/partners/referrals", **{**REFERRAL, "email": "two@example.com", "full_name": "Two"})
    session.expire_all()
    first = referrals(session, partner)[0]
    first.milestone = "loan.funded"
    session.commit()
    page = signed_in.get("/admin/partners").text
    row = next(r for r in re.findall(r"<tr>.*?</tr>", page) if partner.code in r)
    cells = re.findall(r"<td>(.*?)</td>", row)
    assert cells[4] == "Active" and cells[5:7] == ["2", "1"]
    other_row = next(r for r in re.findall(r"<tr>.*?</tr>", page) if other.code in r)
    assert re.findall(r"<td>(.*?)</td>", other_row)[5:7] == ["0", "0"]


def test_staff_recording_sharing_changes_what_the_partner_sees(session, signed_in, partner, other, pc):
    post(pc, "/partners/referrals", **REFERRAL)
    [r] = referrals(session, partner)
    r.milestone, r.loan_file_id = "loan.cleared_to_close", 77
    session.commit()
    detail = signed_in.get(f"/admin/partners/{partner.id}")
    assert detail.status_code == 200 and "Bo Buyer" in detail.text and "Clear to close" in detail.text
    assert "Clear to close" not in pc.get("/partners").text
    short = spost(signed_in, f"/admin/partners/{partner.id}/referrals/{r.id}/sharing", allowed="1", note="ok")
    assert short.status_code == 400 and "how the borrower agreed" in short.text
    ok = spost(signed_in, f"/admin/partners/{partner.id}/referrals/{r.id}/sharing", allowed="1",
              note="Signed authorization in documents")
    assert ok.status_code == 303
    assert "Clear to close" in pc.get("/partners").text
    spost(signed_in, f"/admin/partners/{partner.id}/referrals/{r.id}/sharing", note="Borrower withdrew consent")
    page = pc.get("/partners").text
    assert "Clear to close" not in page and "Received" in page
    # the referral belongs to a different partner, or to nobody
    assert spost(signed_in, f"/admin/partners/{other.id}/referrals/{r.id}/sharing", allowed="1",
                note="Signed authorization in documents").status_code == 404
    assert spost(signed_in, f"/admin/partners/{partner.id}/referrals/9999/sharing", allowed="1",
                note="Signed authorization in documents").status_code == 404
    assert signed_in.get("/admin/partners/9999").status_code == 404
    assert signed_in.get("/admin/partners/abc").status_code == 404


def test_a_suspended_partner_is_signed_out_and_gets_no_new_link(factory, registry, session, pp, signed_in, partner, pc):
    assert pc.get("/partners/listings").status_code == 200
    r = spost(signed_in, f"/admin/partners/{partner.id}/active", active="0")
    assert r.status_code == 303 and r.headers["location"] == "/admin/partners?msg=suspended"
    assert pc.get("/partners/listings").status_code == 303
    assert pc.post("/partners/listings", data=LISTING).status_code == 303
    sent = len(pp.mailer.sent)
    new_client(factory, registry).post("/partners/sign-in", data={"email": partner.email})
    deliver(factory, pp)
    assert len(pp.mailer.sent) == sent
    assert "Suspended" in signed_in.get("/admin/partners").text
    spost(signed_in, f"/admin/partners/{partner.id}/active", active="1")
    sign_in(factory, registry, partner)
    assert len(pp.mailer.sent) == sent + 1
