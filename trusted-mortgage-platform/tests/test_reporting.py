from datetime import date, timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import bus, sentinel
from tmap.kernel.models import Task

from .conftest import T0
from .test_disclosures import consumer_application
from .test_funding import closed_loan


def test_a_brokered_loan_is_the_lenders_to_report(session, registry, company):
    loan = closed_loan(session, registry, company)
    fp = registry.get("funding")
    fp.set_channel(session, loan, channel="brokered", actor="owner")
    fp.fund(session, loan, funded_on=date(2026, 12, 14), actor="owner", confirmation="F-1")
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(days=7))
    rec = registry.get("reporting").get(session, loan.id)
    assert rec.status == "not_reportable" and "lender made the credit decision" in rec.reason


def test_an_own_name_loan_is_reported_as_originated_on_the_closing_date(session, registry, company):
    from .test_funding import sold_setup
    loan, fp, inv, wl = sold_setup(session, registry, company)
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(days=7))
    rp = registry.get("reporting")
    rec = rp.get(session, loan.id)
    assert rec.status == "reportable" and rec.action == 1 and rec.action_date == date(2026, 12, 12)
    with pytest.raises(ValueError, match="originated"):
        rp.record_action(session, loan, action=4, action_date=date(2026, 12, 20), actor="owner")
    assert any("Ethnicity, race and sex" in m for m in rp.missing(session, loan))


def test_demographics_are_validated_and_kept_out_of_the_log(session, registry, company):
    from tmap.kernel.models import AuditLog
    loan = consumer_application(session, registry, company)
    rp = registry.get("reporting")
    b = registry.get("intake").parties(session, loan)[0]
    with pytest.raises(ValueError, match="cannot be combined"):
        rp.record_demographics(session, loan, party_id=b.id, ethnicity=[3, 2], race=[5], sex=[1],
                               method_ethnicity=2, method_race=2, method_sex=2, actor="owner")
    with pytest.raises(ValueError, match="at most 5"):
        rp.record_demographics(session, loan, party_id=b.id, ethnicity=[2], race=[1, 2, 21, 22, 23, 3],
                               sex=[1], method_ethnicity=2, method_race=2, method_sex=2, actor="owner")
    with pytest.raises(ValueError, match="visual observation"):
        rp.record_demographics(session, loan, party_id=b.id, ethnicity=[3], race=[6], sex=[3],
                               method_ethnicity=1, method_race=1, method_sex=1, actor="owner")
    rp.record_demographics(session, loan, party_id=b.id, ethnicity=[1, 11], race=[5], sex=[2],
                           method_ethnicity=2, method_race=2, method_sex=2, actor="owner")
    logged = session.scalars(select(AuditLog).where(AuditLog.action == "hmda_demographics")).one()
    assert "race" not in str(logged.after) and "ethnicity" not in str(logged.after)


def test_a_denial_needs_reasons_and_the_export_codes_it(session, registry, company):
    loan = consumer_application(session, registry, company)
    rp = registry.get("reporting")
    b = registry.get("intake").parties(session, loan)[0]
    rp.record_demographics(session, loan, party_id=b.id, ethnicity=[2], race=[3], sex=[1],
                           method_ethnicity=2, method_race=2, method_sex=2, actor="owner")
    with pytest.raises(ValueError, match="one to four reasons"):
        rp.record_action(session, loan, action=3, action_date=date(2026, 12, 20), actor="owner")
    with pytest.raises(ValueError, match="only for a denial"):
        rp.record_action(session, loan, action=4, action_date=date(2026, 12, 20), actor="owner", denial_reasons=[1])
    with pytest.raises(ValueError, match="describe the 'other'"):
        rp.record_action(session, loan, action=3, action_date=date(2026, 12, 20), actor="owner",
                         denial_reasons=[1, 9])
    rec = rp.record_action(session, loan, action=3, action_date=date(2026, 12, 20), actor="owner",
                           denial_reasons=[1, 3, 9], note="Property is outside our lending area")
    assert rec.status == "reportable" and rec.denial_other == "Property is outside our lending area"
    out = rp.export(session, company.id, 2026).splitlines()
    assert len(out) == 2
    row = dict(zip(out[0].split(","), out[1].split(",")))
    assert row["action_taken"] == "3" and row["loan_purpose"] == "1" and row["occupancy"] == "1"
    assert row["applicant_race"] == "3" and row["co_applicant_ethnicity"] == "4" and row["denial_reasons"] == "1;3;9"
    assert row["denial_other"] == "Property is outside our lending area"
    assert rp.export(session, company.id, 2027).count("\n") == 1


def test_withdrawn_files_without_an_action_are_followed_up(session, registry, company):
    loan = consumer_application(session, registry, company)
    loan.status, loan.last_activity_at = "withdrawn", T0
    session.commit()
    later = T0 + timedelta(days=31)
    sentinel.run_checks(session, registry, now=later)
    sentinel.run_checks(session, registry, now=later)
    assert len(session.scalars(select(Task).where(Task.kind == "hmda_action")).all()) == 1
    registry.get("reporting").record_action(session, loan, action=4, action_date=date(2026, 12, 20), actor="owner",
                                            company_decided=False)
    assert registry.get("reporting").get(session, loan.id).status == "not_reportable"
    assert all(t.done_at for t in session.scalars(select(Task).where(Task.kind == "hmda_action")))
