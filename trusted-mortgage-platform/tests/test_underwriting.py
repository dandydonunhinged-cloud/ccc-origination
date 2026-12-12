from datetime import timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import bus, crypto, sentinel
from tmap.kernel.models import Event
from tmap.pods.underwriting.playbooks import PLAYBOOKS
from tmap.pods.underwriting.playbook_text import TEXT

from .conftest import T0
from .test_pricing import lender_program, reference_file


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setenv("TMAP_STORAGE_DIR", str(tmp_path / "store"))


def completed(session, registry, company, with_lender=True, **kw):
    if with_lender:
        lender_program(session, registry, company)
    loan = reference_file(session, registry, company, **kw)
    registry.get("intake").complete(session, loan, actor="owner")
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=1))
    return loan


def events(session, type_):
    return session.scalars(select(Event).where(Event.type == type_)).all()


def test_every_playbook_has_wording_and_a_valid_stage():
    assert set(PLAYBOOKS) | {"other"} == set(TEXT)
    assert {p.stage for p in PLAYBOOKS.values()} <= {"submission", "closing"}


def test_priced_file_is_underwritten_with_sourced_findings(session, registry, company):
    loan = completed(session, registry, company)
    uw = registry.get("underwriting_investor")
    run = uw.current_run(session, loan.id)
    assert run is not None and run.reason == "loan.priced"
    by_key = {f.key: f for f in uw.findings(session, run.id)}
    ltv = by_key["rule:ltv"]
    assert ltv.severity == "info" and ltv.message.startswith("74.07%")
    assert "Acme / Blanket rehab, guideline v1 verified 2026-12-07 by Owner" in ltv.source
    # No one's rehab experience is recorded on a rehab loan: underwriting cannot finish.
    assert by_key["experience"].severity == "needs_info" and run.decision == "needs_info"


def test_conditions_are_predicted_from_the_file(session, registry, company):
    loan = completed(session, registry, company)
    conds = {c.code: c for c in registry.get("underwriting_investor").conditions(session, loan.id)}
    assert {"bank_statements", "purchase_contract", "rehab_scope"} <= set(conds)
    assert {"appraisal", "title_commitment", "flood_cert", "insurance", "arv_comps"} <= set(conds)
    assert "lease" not in conds and "entity_docs" not in conds and "construction_contract" not in conds
    assert conds["purchase_contract"].stage == "submission" and conds["appraisal"].stage == "closing"
    assert len(events(session, "underwriting.condition.opened")) == len(conds)


def test_file_moves_to_ready_and_the_package_is_announced_once(session, registry, company):
    loan = completed(session, registry, company)
    intake, uw = registry.get("intake"), registry.get("underwriting_investor")
    borrower = next(p for p in intake.parties(session, loan) if p.role == "borrower")
    borrower.experience = {"flips_36mo": 4}  # a correction made outside the normal flow sends no event
    session.commit()
    # The self-check notices the facts changed and re-runs.
    sentinel.run_checks(session, registry, now=T0 + timedelta(minutes=5))
    run = uw.current_run(session, loan.id)
    assert run.reason == "facts changed" and run.decision == "conditions"

    for r in registry.get("documents").requirements(session, loan.id):
        if r.code in ("bank_statement", "purchase_contract", "rehab_budget"):
            r.status = "accepted"
    uw.underwrite(session, loan, reason="test", now=T0 + timedelta(minutes=6))
    conds = {c.code: c for c in uw.conditions(session, loan.id)}
    assert conds["purchase_contract"].status == "satisfied" and conds["appraisal"].status == "open"
    run = uw.current_run(session, loan.id)
    assert run.decision == "ready"  # closing-stage conditions do not hold the package
    uw.underwrite(session, loan, reason="again", now=T0 + timedelta(minutes=7))
    assert uw.current_run(session, loan.id).id == run.id  # nothing changed: no new run
    assert len(events(session, "loan.package.ready")) == 1
    pkg = uw.package(session, loan.id)
    assert pkg["decision"] == "ready" and all(f["source"] for f in pkg["findings"])


def test_no_fitting_lender_is_a_blocker(session, registry, company):
    loan = completed(session, registry, company, with_lender=False)
    uw = registry.get("underwriting_investor")
    # No pricing results means no loan.priced with results; underwrite directly.
    run = uw.underwrite(session, loan, reason="test", now=T0)
    assert run.decision == "ineligible"
    assert any(f.key == "lender" and f.severity == "blocker" for f in uw.findings(session, run.id))


def test_funds_to_close_against_confirmed_balances(session, registry, company, monkeypatch):
    loan = completed(session, registry, company)
    uw, docs = registry.get("underwriting_investor"), registry.get("documents")
    loan.requested_amount_cents = 300_000_00  # uses are $320,000.50, so $20,000.50 is needed
    monkeypatch.setattr(docs, "verified_figures",
                        lambda s, i: {"properties": {}, "liquid_assets": 10_000_00, "accounts": 1})
    run = uw.underwrite(session, loan, reason="test", now=T0)
    f = next(f for f in uw.findings(session, run.id) if f.key == "funds_to_close")
    assert f.severity == "blocker" and "$20,000.50 is needed" in f.message and "$10,000.00" in f.message
    assert run.decision == "ineligible"


def test_guarantor_share_is_a_condition_a_person_can_resolve(session, registry, company):
    loan = completed(session, registry, company)
    intake, uw = registry.get("intake"), registry.get("underwriting_investor")
    intake.reopen(session, loan, actor="owner")
    borrower = next(p for p in intake.parties(session, loan) if p.role == "borrower")
    intake.update_party(session, loan, borrower, actor="owner", experience={"flips_36mo": 2})
    llc = intake.add_party(session, loan, role="entity", full_name="Example Holdings LLC", actor="owner", tax_id="12-3456789",
                           entity_type="llc", entity_state="TX")
    intake.add_party(session, loan, role="guarantor", full_name="Pat Example", actor="owner",
                     ownership_pct=40, credit_score_estimate=720)
    intake.complete(session, loan, actor="owner")
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=10))
    for r in registry.get("documents").requirements(session, loan.id):
        r.status = "accepted"
    run = uw.underwrite(session, loan, reason="test", now=T0 + timedelta(minutes=11))
    g = next(f for f in uw.findings(session, run.id) if f.key == "guarantors")
    assert g.severity == "condition" and "40%" in g.message
    assert "entity_docs" in {c.code for c in uw.conditions(session, loan.id)}
    assert run.decision == "conditions"
    with pytest.raises(ValueError):
        uw.resolve(session, g, actor="owner", note=" ")
    uw.resolve(session, g, actor="owner", note="Lender confirmed 40% guarantor is acceptable for this file")
    assert run.decision == "ready"
    # A later run on unchanged facts keeps the person's resolution.
    run2 = uw.underwrite(session, loan, reason="test", now=T0 + timedelta(minutes=12), force=True)
    g2 = next(f for f in uw.findings(session, run2.id) if f.key == "guarantors")
    assert g2.resolved_by == "owner" and run2.decision == "ready"


def test_lender_conditions_count_hits_and_misses(session, registry, company):
    loan = completed(session, registry, company)
    uw = registry.get("underwriting_investor")
    hit = uw.record_lender_condition(session, loan, code="appraisal", text="Full appraisal on all three",
                                     actor="owner", now=T0)
    miss = uw.record_lender_condition(session, loan, code="survey", text="T-47 survey affidavit", actor="owner",
                                      now=T0)
    other = uw.record_lender_condition(session, loan, code="not-a-type", text="Something new", actor="owner",
                                       now=T0)
    assert hit.origin == "predicted" and hit.lender_asked and not hit.missed
    assert miss.origin == "lender" and miss.missed and other.code == "other"
    [report] = [r for r in uw.optimize(session, T0 + timedelta(days=1)) if r["kind"] == "condition_prediction"]
    assert report["predicted"] == 1 and report["missed"] == 2 and report["hit_rate_pct"] == 33
    assert report["missed_by_type"] == {"survey": 1, "other": 1}


def test_marking_conditions_needs_a_note_and_reruns(session, registry, company):
    loan = completed(session, registry, company)
    uw = registry.get("underwriting_investor")
    appraisal = next(c for c in uw.conditions(session, loan.id) if c.code == "appraisal")
    with pytest.raises(ValueError):
        uw.mark(session, appraisal, status="cleared", actor="owner", note="")
    uw.mark(session, appraisal, status="satisfied", actor="owner", note="Appraisal received at $600,000",
            now=T0 + timedelta(minutes=3))
    assert appraisal.status == "satisfied"
    assert uw.current_run(session, loan.id).reason == "condition changed"
    assert events(session, "underwriting.condition.cleared")[-1].payload["code"] == "appraisal"


def test_consumer_files_are_not_underwritten_here(session, registry, company):
    intake, uw = registry.get("intake"), registry.get("underwriting_investor")
    loan = intake.start(session, company.id, section="consumer", actor="owner",
                        borrower={"full_name": "Sam Home", "email": "sam@example.com"})
    assert uw._loan(session, loan.id) is None


def test_guards_on_direct_calls_and_condition_changes(session, registry, company):
    loan = completed(session, registry, company)
    uw, intake = registry.get("underwriting_investor"), registry.get("intake")
    consumer = intake.start(session, company.id, section="consumer", actor="owner",
                            borrower={"full_name": "Sam Home", "email": "sam@example.com"})
    with pytest.raises(ValueError):
        uw.underwrite(session, consumer, reason="test")
    appraisal = next(c for c in uw.conditions(session, loan.id) if c.code == "appraisal")
    uw.mark(session, appraisal, status="waived", actor="owner", note="lender waived the appraisal", now=T0)
    with pytest.raises(ValueError):
        uw.mark(session, appraisal, status="satisfied", actor="owner", note="again", now=T0)
    # The lender asks for it anyway: the closed prediction reopens, counts as a hit, and the file re-runs.
    c = uw.record_lender_condition(session, loan, code="appraisal", text="Appraisal required", actor="owner",
                                   now=T0 + timedelta(minutes=5))
    assert c.id == appraisal.id and c.status == "open" and c.lender_asked
    assert uw.current_run(session, loan.id).reason == "lender condition"
    pkg = uw.package(session, loan.id)
    row = next(x for x in pkg["conditions"] if x["title"] == appraisal.title)
    assert row["origin"] == "predicted" and row["lender_asked"] and row["note"] == "Appraisal required"


def test_findings_from_old_runs_cannot_be_resolved(session, registry, company):
    loan = completed(session, registry, company)
    uw = registry.get("underwriting_investor")
    from tmap.pods.underwriting.pod import Finding
    run = uw.underwrite(session, loan, reason="test", now=T0, force=True)
    old = Finding(run_id=run.id, loan_file_id=loan.id, key="x", severity="condition", message="m", source="s")
    session.add(old)
    session.flush()
    uw.underwrite(session, loan, reason="test", now=T0, force=True)
    with pytest.raises(ValueError):
        uw.resolve(session, old, actor="owner", note="done")
