"""Rehearsal: whole loans through every pod, checking that each pod hears what it needs.

These tests are the closest thing to a real loan without a lender: if a pod stops listening to an
event, or a handler fails part-way, the chain breaks here even when each pod's own tests pass.
"""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from tmap.kernel import bus, crypto, sentinel
from tmap.kernel.models import Delivery, Event, Fault, Task
from tmap.pods.crm.pod import Lead
from tmap.pods.intake.pod import LoanFile

from .conftest import T0
from .test_closing import ctc_file
from .test_funding import sold_setup
from .test_intake import lead_to_application


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setenv("TMAP_STORAGE_DIR", str(tmp_path / "store"))


def settle(session, registry, at):
    session.commit()
    bus.run_cycle(session, registry, now=at)
    session.commit()


def no_failed_deliveries(session):
    bad = session.scalars(select(Delivery).where(Delivery.status.in_(("dead", "retry")))).all()
    assert bad == [], [(d.pod, d.status, (d.last_error or "")[:300]) for d in bad]


def open_tasks(session, loan_id, kind=None):
    q = select(Task).where(Task.entity == "loan_file", Task.entity_id == str(loan_id), Task.done_at.is_(None))
    if kind:
        q = q.where(Task.kind == kind)
    return session.scalars(q).all()


def test_an_investor_loan_runs_from_web_lead_to_sale_with_every_pod_in_step(session, registry, company):
    lead = lead_to_application(session, registry, company)  # a web form, worked to application in the CRM
    loan, fp, inv, wl = sold_setup(session, registry, company)
    assert loan.lead_id == lead.id
    settle(session, registry, datetime(2026, 12, 14, 18, tzinfo=timezone.utc))
    fp.record_purchase_advice(session, loan, upb="400000", price_pct="101.5", rate_pct="10.875", fees="1250",
                              interest="1450", proceeds="406200", received_on=date(2026, 12, 29), actor="owner")
    fp.settle_sale(session, loan, settled_on=date(2026, 12, 30), received_cents="406200", actor="owner")
    settle(session, registry, datetime(2026, 12, 30, 18, tzinfo=timezone.utc))
    no_failed_deliveries(session)

    # The pipeline knows the lead became a funded loan.
    lead = session.get(Lead, loan.lead_id)
    assert (lead.stage, lead.outcome) == ("funded", "funded")
    assert session.get(LoanFile, loan.id).status == "funded"
    # HMDA: funded in our own name, so ours to report, as originated on the closing date.
    rec = registry.get("reporting").get(session, loan.id)
    assert (rec.status, rec.action, rec.action_date) == ("reportable", 1, date(2026, 12, 12))
    # Compensation is the gain on sale, and it is settled by the sale itself.
    acct = registry.get("comp").get(session, loan.id)
    sold = session.scalars(select(Event).where(Event.type == "loan.sold")).one().payload
    assert acct.expected_cents == sold["gain_on_sale_cents"]
    # After closing: the loan is watched for its maturity.
    pc = registry.get("postclose")
    assert pc.get(session, loan.id) is not None
    assert {t.kind for t in pc.triggers(session, loan.id)} >= {"maturity"}
    # The pipeline report counts it.
    report = next(r for r in registry.get("crm").optimize(session, T0 + timedelta(days=30))
                  if r["kind"] == "outcome_by_source")
    row = next(r for r in report["rows"] if r["source"] == lead.source)
    assert row["funded"] == 1 and row["funded_pct"] == 100.0


def test_a_withdrawn_file_winds_down_in_every_pod(session, registry, company):
    lead_to_application(session, registry, company)
    loan = ctc_file(session, registry, company)  # submitted, approved, cleared to close
    intake = registry.get("intake")
    at = T0 + timedelta(days=3)
    with pytest.raises(ValueError, match="say why"):
        intake.end_file(session, loan, outcome="withdrawn", reason="no", actor="owner", now=at)
    intake.end_file(session, loan, outcome="withdrawn", reason="Borrower bought with cash instead",
                    actor="owner", now=at)
    settle(session, registry, at)
    no_failed_deliveries(session)

    assert [s.status for s in registry.get("submission").submissions(session, loan.id)] == ["withdrawn"]
    assert registry.get("closing").get(session, loan.id).status == "cancelled"
    lead = session.get(Lead, loan.lead_id)
    assert (lead.stage, lead.outcome, lead.outcome_reason) == ("lost", "withdrawn", "Borrower bought with cash instead")
    # Only the work the ending itself creates is left: tell the lender, and record HMDA (a lender saw this file,
    # so who reports it is a person's call).
    assert {t.kind for t in open_tasks(session, loan.id)} == {"tell_lender_withdrawn", "hmda_action"}
    assert registry.get("reporting").get(session, loan.id).action is None
    with pytest.raises(ValueError, match="already withdrawn"):
        intake.end_file(session, loan, outcome="denied", reason="second thoughts", actor="owner", now=at)


def test_a_file_withdrawn_before_any_lender_saw_it_is_recorded_for_hmda_by_rule(session, registry, company):
    lead = lead_to_application(session, registry, company)
    loan = session.scalars(select(LoanFile).where(LoanFile.lead_id == lead.id)).one()
    registry.get("intake").end_file(session, loan, outcome="withdrawn", reason="Changed plans", actor="owner",
                                    now=T0 + timedelta(days=1))
    settle(session, registry, T0 + timedelta(days=1))
    no_failed_deliveries(session)
    rec = registry.get("reporting").get(session, loan.id)
    assert (rec.action, rec.action_date) == (4, (T0 + timedelta(days=1)).date())
    assert open_tasks(session, loan.id) == []
    # The weekly self-check has nothing to chase.
    sentinel.run_checks(session, registry, now=T0 + timedelta(days=40))
    assert not session.scalars(select(Fault).where(Fault.check_name == "hmda_actions_recorded",
                                                   Fault.resolved_at.is_(None))).all()


def test_a_denial_starts_the_adverse_action_clock(session, registry, company):
    lead = lead_to_application(session, registry, company)
    loan = session.scalars(select(LoanFile).where(LoanFile.lead_id == lead.id)).one()
    at = T0 + timedelta(days=2)
    registry.get("intake").end_file(session, loan, outcome="denied", reason="Not enough reserves", actor="owner",
                                    now=at)
    settle(session, registry, at)
    no_failed_deliveries(session)
    notice = open_tasks(session, loan.id, "adverse_action_notice")
    assert len(notice) == 1 and notice[0].due_at == at + timedelta(days=30)
    assert len(open_tasks(session, loan.id, "hmda_action")) == 1
    assert registry.get("reporting").get(session, loan.id).action is None  # reasons come from a person


def test_a_loan_that_has_closed_cannot_be_ended(session, registry, company):
    loan, fp, inv, wl = sold_setup(session, registry, company)
    with pytest.raises(ValueError):
        registry.get("intake").end_file(session, loan, outcome="withdrawn", reason="Borrower changed mind",
                                        actor="owner")


def test_an_unknown_outcome_is_refused(session, registry, company):
    lead = lead_to_application(session, registry, company)
    loan = session.scalars(select(LoanFile).where(LoanFile.lead_id == lead.id)).one()
    with pytest.raises(ValueError, match="withdrawn, denied or incomplete"):
        registry.get("intake").end_file(session, loan, outcome="vanished", reason="Gone for good", actor="owner")
