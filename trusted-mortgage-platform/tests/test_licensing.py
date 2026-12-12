"""Business-purpose loans may be made now; consumer loans only once both licences are on file."""
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import crypto
from tmap.kernel.models import Task, get_setting, set_setting

from .conftest import T0, certify, license_consumer
from .test_disclosures import consumer_application
from .test_pricing import reference_file


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setenv("TMAP_STORAGE_DIR", str(tmp_path / "store"))


def record(cp, session, company, **over):
    args = dict(state="TX", kind="company", holder="Trusted Mortgage Advisors of Texas", number="12345",
                effective_on=date(2026, 1, 1), expires_on=date(2027, 12, 31),
                source="NMLS Consumer Access, checked 2026-12-07", actor="owner", now=T0)
    return cp.record_licence(session, company.id, **{**args, **over})


def test_a_licence_record_needs_its_facts(session, registry, company):
    cp = registry.get("compliance")
    for bad in ({"state": "Texas"}, {"kind": "broker"}, {"number": " "}, {"source": "trust me"},
                {"expires_on": date(2025, 12, 31)}):
        with pytest.raises(ValueError):
            record(cp, session, company, **bad)


def test_consumer_lending_needs_both_licences_active(session, registry, company):
    cp = registry.get("compliance")
    on = T0.date()
    assert "company licence or loan originator licence" in cp.consumer_licence_gap(session, company.id, "TX", on)
    record(cp, session, company)
    assert cp.consumer_licence_gap(session, company.id, "TX", on) == "no active loan originator licence on file for TX"
    record(cp, session, company, kind="originator", holder="Test Originator", effective_on=date(2027, 6, 1))
    assert cp.consumer_licence_gap(session, company.id, "TX", on)            # not in effect yet
    assert cp.consumer_licence_gap(session, company.id, "TX", date(2027, 6, 1)) == ""
    assert cp.consumer_licence_gap(session, company.id, "TX", date(2028, 1, 1))  # company licence expired
    assert cp.consumer_licence_gap(session, company.id, "OK", date(2027, 6, 1))  # another state


def test_without_a_licence_a_consumer_file_cannot_move_forward(session, registry, company):
    license_consumer(session, registry, company)
    loan = consumer_application(session, registry, company)
    cp = registry.get("compliance")
    for lic in cp.licences(session, company.id):
        cp.revoke_licence(session, lic, reason="Lapsed in the test", actor="owner", now=T0)
    with pytest.raises(ValueError, match="consumer loans need a licence"):
        cp.require_consumer_licence(session, loan, T0.date())
    with pytest.raises(ValueError, match="consumer loans need a licence"):
        registry.get("disclosures").record(session, loan, kind="le", issued_by="lender", lender_name="Home Lending",
                                           method="email", sent_on=date(2026, 12, 9), actor="owner", now=T0,
                                           figures={"apr": "7", "rate_pct": "6.9"})


def test_a_consumer_market_without_a_licence_is_switched_off(session, registry, company):
    set_setting(session, company.id, "enabled_markets",
                [{"state": "TX", "segment": "investor"}, {"state": "TX", "segment": "consumer"}], actor="someone")
    session.commit()
    cp = registry.get("compliance")
    assert cp.open_markets(session, company.id) == [{"state": "TX", "segment": "investor"}]
    check = {c.name: c for c in cp.checks()}["consumer_market_unlicensed"]
    assert not check.fn(session, T0).ok
    check.remedy(session, T0)
    session.commit()
    assert get_setting(session, company.id, "enabled_markets") == [{"state": "TX", "segment": "investor"}]
    assert session.scalars(select(Task).where(Task.kind == "consumer_market_closed")).one()
    assert check.fn(session, T0).ok


def test_licences_close_to_expiry_get_one_renewal_task(session, registry, company):
    cp = registry.get("compliance")
    record(cp, session, company, expires_on=T0.date() + timedelta(days=45))
    check = {c.name: c for c in cp.checks()}["licence_expiring"]
    assert not check.fn(session, T0).ok
    check.remedy(session, T0)
    check.remedy(session, T0)
    session.commit()
    task = session.scalars(select(Task).where(Task.kind == "licence_renewal")).one()
    assert task.due_at.date() == T0.date() + timedelta(days=15)
    assert check.fn(session, T0).ok


def test_business_purpose_loans_go_ahead_with_no_licence(session, registry, company):
    loan = reference_file(session, registry, company)  # certified by the borrower
    assert registry.get("compliance").licences(session, company.id) == []
    registry.get("intake").complete(session, loan, actor="owner")
    assert loan.status == "completed"


def test_a_second_home_or_the_borrowers_own_home_is_not_business_purpose(session, registry, company):
    intake = registry.get("intake")
    loan = reference_file(session, registry, company)
    props = intake.properties(session, loan)
    props[0].occupancy = "second_home"
    borrower = next(p for p in intake.parties(session, loan) if p.role == "borrower")
    borrower.address = {"line1": "2 own st.", "city": "Dallas"}
    missing = intake.missing_facts(session, loan)
    assert any("second home is personal use" in m for m in missing)
    assert any(m.startswith("2 Own St: a borrower or guarantor gives this as their home") for m in missing)
    with pytest.raises(ValueError):
        intake.complete(session, loan, actor="owner")


def test_a_consumer_file_is_never_certified_as_business_purpose(session, registry, company):
    loan = consumer_application(session, registry, company)
    with pytest.raises(ValueError, match="not a business-purpose loan"):
        certify(session, registry, loan)
