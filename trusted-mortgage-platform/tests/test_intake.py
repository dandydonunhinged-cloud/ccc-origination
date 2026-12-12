from datetime import timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import bus, crypto, sentinel
from tmap.kernel.models import AuditLog, Event, Task
from tmap.pods.capture.pod import LeadIn
from tmap.pods.crm.pod import Lead
from tmap.pods.intake.pod import LoanFile, Party, cents, date_of_birth, deal_totals, tax_id

from .conftest import T0, certify

LEAD = dict(full_name="Pat Example", email="pat@example.com", phone="(214) 555-0100", state="TX",
            segment="investor", purpose="fix-flip", credit_range="700-739", consent_email=True)


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())


def lead_to_application(session, registry, company, **over):
    registry.get("capture").submit(session, company.id, LeadIn(**{**LEAD, **over}), now=T0)
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(seconds=1))
    lead, crm = session.scalars(select(Lead)).one(), registry.get("crm")
    for stage in ("contacted", "qualified", "application"):
        crm.set_stage(session, lead, stage, actor="owner", now=T0 + timedelta(minutes=5))
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=6))
    return lead


def test_reaching_application_stage_opens_one_loan_file(session, registry, company):
    lead = lead_to_application(session, registry, company)
    loan = session.scalars(select(LoanFile)).one()
    assert (loan.lead_id, loan.section, loan.status) == (lead.id, "investor", "started")
    borrower = session.scalars(select(Party)).one()
    assert (borrower.role, borrower.full_name, borrower.email) == ("borrower", "Pat Example", "pat@example.com")
    started = session.scalars(select(Event).where(Event.type == "loan.application.started")).one()
    assert started.payload == {"loan_file_id": loan.id, "lead_id": lead.id, "section": "investor"}
    # A redelivered stage event does not open a second file.
    registry.get("intake").on_stage_changed(session, session.scalars(
        select(Event).where(Event.type == "lead.stage.changed", Event.payload["to"].as_string() == "application")).one())
    assert len(session.scalars(select(LoanFile)).all()) == 1


def test_three_property_reference_deal_is_one_loan(session, registry, company):
    """Done criterion: one property to buy and two already owned, all needing rehab, as one loan."""
    lead_to_application(session, registry, company)
    intake = registry.get("intake")
    loan = session.scalars(select(LoanFile)).one()
    borrower = session.scalars(select(Party)).one()
    borrower.credit_score_estimate = 720
    intake.add_party(session, loan, role="entity", full_name="Example Holdings LLC", entity_type="llc",
                           entity_state="TX", tax_id="12-3456789", actor="owner")
    intake.add_party(session, loan, role="guarantor", full_name="Pat Example", ownership_pct=100,
                     tax_id="123-45-6789", date_of_birth="1980-04-02", actor="owner")
    common = dict(state="tx", property_type="sfr", occupancy="investment", actor="owner")
    intake.add_property(session, loan, address="1 Buy St", purchase_price="180,000", as_is_value=180_000,
                        rehab_budget=40_000, after_repair_value=275_000, **common)
    intake.add_property(session, loan, address="2 Own St", owned=True, as_is_value=210_000, existing_liens=60_000,
                        rehab_budget="25000.50", after_repair_value=260_000, **common)
    intake.add_property(session, loan, address="3 Own St", owned=True, as_is_value=150_000, existing_liens=0,
                        rehab_budget=15_000, after_repair_value=205_000, **common)
    intake.set_request(session, loan, purpose="purchase", loan_type="blanket", requested_amount=400_000,
                       term_months=12, actor="owner")
    assert intake.missing_facts(session, loan) == ["business-purpose certification: not signed"]
    with pytest.raises(ValueError, match="borrower or guarantor named"):
        intake.certify_business_purpose(session, loan, certified_by="Someone Else", method="e_sign",
                                        signed_on=T0.date(), actor="owner", now=T0)
    with pytest.raises(ValueError, match="future"):
        intake.certify_business_purpose(session, loan, certified_by="Pat Example", method="e_sign",
                                        signed_on=T0.date() + timedelta(days=2), actor="owner", now=T0)
    certify(session, registry, loan)
    assert intake.missing_facts(session, loan) == []
    intake.complete(session, loan, actor="owner")
    session.commit()

    props = intake.properties(session, loan)
    totals = deal_totals(props)
    assert totals["properties"] == 3
    assert totals["purchase_price"] == 180_000_00
    assert totals["rehab_budget"] == 80_000_50
    assert totals["after_repair_value"] == 740_000_00
    assert totals["owned_equity"] == (210_000 - 60_000 + 150_000) * 100
    done = session.scalars(select(Event).where(Event.type == "loan.application.completed")).one()
    assert done.payload["properties"] == 3 and done.payload["loan_type"] == "blanket"
    assert loan.status == "completed" and loan.follow_up_at is None
    with pytest.raises(ValueError):
        intake.add_property(session, loan, address="4 Late St", actor="owner")


def test_identifiers_are_encrypted_and_never_audited(session, registry, company):
    lead_to_application(session, registry, company)
    intake, loan = registry.get("intake"), session.scalars(select(LoanFile)).one()
    g = intake.add_party(session, loan, role="guarantor", full_name="Pat Example", tax_id="123-45-6789",
                         date_of_birth="1980-04-02", actor="owner")
    session.commit()
    assert "123456789" not in (g.tax_id_enc or "") and g.tax_id_last4 == "6789"
    assert tax_id(g) == "123456789" and date_of_birth(g).isoformat() == "1980-04-02"
    for log in session.scalars(select(AuditLog)):
        assert "123456789" not in str(log.after) and "1980-04-02" not in str(log.after)
    with pytest.raises(ValueError):
        intake.add_party(session, loan, role="guarantor", full_name="X", tax_id="123", actor="owner")
    with pytest.raises(ValueError):
        intake.add_party(session, loan, role="borrower", full_name="Kid", date_of_birth="2020-01-01", actor="owner")


def test_missing_facts_explain_what_each_loan_type_needs(session, registry, company):
    lead_to_application(session, registry, company)
    intake, loan = registry.get("intake"), session.scalars(select(LoanFile)).one()
    missing = intake.missing_facts(session, loan)
    assert "loan: loan type" in missing and "properties: none" in missing
    assert "Pat Example: credit score estimate" in missing
    intake.add_party(session, loan, role="entity", full_name="Shell LLC", actor="owner")
    intake.add_property(session, loan, address="9 Home Rd", state="TX", property_type="sfr", occupancy="primary",
                        as_is_value=300_000, owned=True, actor="owner")
    intake.set_request(session, loan, purpose="refinance", loan_type="dscr", requested_amount=200_000, actor="owner")
    missing = intake.missing_facts(session, loan)
    assert "Shell LLC: EIN" in missing and "Shell LLC: no guarantor named" in missing
    assert "9 Home Rd: monthly rent" in missing
    assert "9 Home Rd: investor and commercial loans cannot be on a home the borrower lives in " \
           "(a second home is personal use)" in missing
    assert "business-purpose certification: not signed" in missing
    with pytest.raises(ValueError, match="missing"):
        intake.complete(session, loan, actor="owner")
    with pytest.raises(ValueError):  # a consumer loan type on an investor file
        intake.set_request(session, loan, purpose="purchase", loan_type="fha", requested_amount=1, actor="owner")


def test_consumer_file_needs_personal_facts(session, registry, company):
    intake = registry.get("intake")
    loan = intake.start(session, company.id, section="consumer", actor="owner",
                        borrower={"full_name": "Sam Buyer", "email": "sam@example.com", "phone": "2145550101",
                                  "credit_score_estimate": 690})
    missing = intake.missing_facts(session, loan)
    for fact in ("date of birth", "ssn", "monthly income", "employment"):
        assert f"Sam Buyer: {fact}" in missing


def test_idle_application_gets_one_follow_up_task(session, registry, company):
    lead_to_application(session, registry, company)
    later = T0 + timedelta(days=3)
    first = sentinel.run_checks(session, registry, now=later)
    session.commit()
    sentinel.run_checks(session, registry, now=later + timedelta(hours=1))
    session.commit()
    tasks = session.scalars(select(Task).where(Task.kind == "application_follow_up")).all()
    assert len(tasks) == 1 and first["auto_corrected"] == 1


def test_weekly_review_counts_by_step(session, registry, company):
    lead_to_application(session, registry, company)
    out = registry.get("intake").optimize(session, T0 + timedelta(days=1))
    assert out[0]["rows"] == [["started", "parties", 1]]


def test_cents():
    assert cents("$1,250.5") == 125050 and cents(10) == 1000 and cents(None) is None
    for bad in ("-5", "abc", "1.234", True):
        with pytest.raises(ValueError):
            cents(bad)


def test_review_fixes_validate_before_changing_anything(session, registry, company):
    lead_to_application(session, registry, company)
    intake, loan = registry.get("intake"), session.scalars(select(LoanFile)).one()
    before = loan.follow_up_at
    for bad in (dict(tax_id_enc="x"), dict(loan_file_id=999), dict(ownership_pct=150)):
        with pytest.raises(ValueError):
            intake.add_party(session, loan, role="guarantor", full_name="X", actor="owner",
                             now=T0 + timedelta(days=1), **bad)
    with pytest.raises(ValueError):
        intake.add_property(session, loan, address="1 A St", state="Texas", actor="owner", now=T0 + timedelta(days=1))
    with pytest.raises(ValueError):
        intake.set_request(session, loan, purpose="purchase", loan_type="dscr", requested_amount="9" * 20,
                           actor="owner", now=T0 + timedelta(days=1))
    assert loan.follow_up_at == before and loan.loan_type is None
    with pytest.raises(ValueError) as e:
        intake.add_party(session, loan, role="guarantor", full_name="X", date_of_birth="1980-13-45", actor="owner")
    assert "1980-13-45" not in str(e.value)
    with pytest.raises(ValueError) as e:
        cents("123-45-6789")
    assert "6789" not in str(e.value)
    with pytest.raises(ValueError):
        intake.reopen(session, loan, actor="owner")


def test_borrower_from_crm_can_be_completed_and_parties_removed(session, registry, company):
    lead_to_application(session, registry, company)
    intake, loan = registry.get("intake"), session.scalars(select(LoanFile)).one()
    borrower = session.scalars(select(Party)).one()
    intake.update_party(session, loan, borrower, credit_score_estimate=705, tax_id="123456789", actor="owner")
    assert borrower.credit_score_estimate == 705 and borrower.tax_id_last4 == "6789"
    assert "Pat Example: credit score estimate" not in intake.missing_facts(session, loan)
    extra = intake.add_party(session, loan, role="co_borrower", full_name="Typo Name", actor="owner")
    prop = intake.add_property(session, loan, address="5 Wrong St", actor="owner")
    intake.remove_party(session, loan, extra, actor="owner")
    intake.remove_property(session, loan, prop, actor="owner")
    session.commit()
    assert [p.full_name for p in intake.parties(session, loan)] == ["Pat Example"]
    assert intake.properties(session, loan) == []
