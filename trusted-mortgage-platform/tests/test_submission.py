from datetime import timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import bus, crypto, sentinel
from tmap.kernel.models import Event, Task

from .conftest import T0
from .test_underwriting import completed


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setenv("TMAP_STORAGE_DIR", str(tmp_path / "store"))


def ready_file(session, registry, company):
    loan = completed(session, registry, company)
    intake, uw = registry.get("intake"), registry.get("underwriting_investor")
    borrower = next(p for p in intake.parties(session, loan) if p.role == "borrower")
    borrower.experience = {"flips_36mo": 4}
    for r in registry.get("documents").requirements(session, loan.id):
        if r.code in ("bank_statement", "purchase_contract", "rehab_budget"):
            r.status = "accepted"
    session.commit()
    run = uw.underwrite(session, loan, reason="test", now=T0 + timedelta(minutes=5))
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=5))
    assert run.decision == "ready"
    return loan


def test_package_ready_opens_a_submit_task(session, registry, company):
    loan = ready_file(session, registry, company)
    task = session.scalars(select(Task).where(Task.kind == "submit_package")).one()
    assert task.entity_id == str(loan.id) and task.done_at is None


def test_a_package_cannot_be_submitted_with_an_open_internal_condition(session, registry, company):
    """The pod's done criterion."""
    loan = completed(session, registry, company)  # experience unknown, documents outstanding
    sub = registry.get("submission")
    problems = sub.blockers(session, loan)
    assert any("not ready" in p for p in problems)
    assert any(p.startswith("Open condition: Purchase contract") for p in problems)
    with pytest.raises(ValueError, match="Cannot submit"):
        sub.submit(session, loan, actor="owner", channel="email")


def test_submission_rechecks_underwriting_at_the_moment_of_sending(session, registry, company):
    loan = ready_file(session, registry, company)
    # A document is rejected after the package was ready: the condition reopens and submission is refused.
    for r in registry.get("documents").requirements(session, loan.id):
        if r.code == "purchase_contract":
            r.status = "needed"
    with pytest.raises(ValueError, match="Purchase contract"):
        registry.get("submission").submit(session, loan, actor="owner", channel="email")


def test_full_path_to_clear_to_close(session, registry, company):
    loan = ready_file(session, registry, company)
    subp, uw = registry.get("submission"), registry.get("underwriting_investor")
    s = subp.submit(session, loan, actor="owner", channel="lender_portal", lender_loan_number="AC-1001",
                    now=T0 + timedelta(hours=1))
    assert s.package["decision"] == "ready" and s.estimate["rate_pct"] == "10.75"
    assert session.scalars(select(Task).where(Task.kind == "submit_package")).one().done_at is not None
    with pytest.raises(ValueError, match="active submission"):
        subp.blockers(session, loan) and subp.submit(session, loan, actor="owner", channel="email")
    subp.respond(session, s, kind="in_review", actor="owner", now=T0 + timedelta(hours=5))
    # A lender condition reaches underwriting through the bus and is scored against the prediction.
    subp.lender_condition(session, s, code="appraisal", text="Appraisal on all three", actor="owner",
                          now=T0 + timedelta(hours=6))
    subp.lender_condition(session, s, code="survey", text="T-47 affidavit", actor="owner",
                          now=T0 + timedelta(hours=6))
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(hours=6))
    conds = {c.code: c for c in uw.conditions(session, loan.id)}
    assert conds["appraisal"].lender_asked and conds["survey"].missed
    with pytest.raises(ValueError):
        subp.respond(session, s, kind="approved", actor="owner", terms={"rate_pct": "10.875"})  # no amount
    subp.respond(session, s, kind="approved", actor="owner", now=T0 + timedelta(days=2),
                 terms={"rate_pct": "10.875", "amount_cents": 400_000_00, "term_months": 12,
                        "expires": "2027-01-31"})
    with pytest.raises(ValueError, match="Conditions still open"):
        subp.clear_to_close(session, s, actor="owner", now=T0 + timedelta(days=3))
    for c in uw.conditions(session, loan.id):
        if c.status in ("open", "satisfied"):
            uw.mark(session, c, status="cleared", actor="owner", note="cleared by lender",
                    now=T0 + timedelta(days=3))
    subp.clear_to_close(session, s, actor="owner", now=T0 + timedelta(days=3))
    assert s.status == "clear_to_close"
    ev = session.scalars(select(Event).where(Event.type == "loan.cleared_to_close")).one()
    assert ev.payload["terms"]["rate_pct"] == "10.875"
    [report] = [r for r in subp.optimize(session, T0 + timedelta(days=4)) if r["kind"] == "lender_performance"]
    row = report["rows"][0]
    assert row["median_hours_to_first_response"] == 4.0 and row["conditions_per_file"] == 2.0
    assert row["avg_rate_gap_pct"] == 0.125


def test_expired_approval_cannot_clear_to_close(session, registry, company):
    loan = ready_file(session, registry, company)
    subp, uw = registry.get("submission"), registry.get("underwriting_investor")
    s = subp.submit(session, loan, actor="owner", channel="email", now=T0)
    subp.respond(session, s, kind="approved", actor="owner", now=T0,
                 terms={"rate_pct": "11", "amount_cents": 400_000_00, "expires": "2026-12-10"})
    for c in uw.conditions(session, loan.id):
        if c.status == "open":
            uw.mark(session, c, status="satisfied", actor="owner", note="in hand", now=T0)
    with pytest.raises(ValueError, match="expired"):
        subp.clear_to_close(session, s, actor="owner", now=T0 + timedelta(days=5))


def test_decline_and_suspense_need_reasons(session, registry, company):
    loan = ready_file(session, registry, company)
    subp = registry.get("submission")
    s = subp.submit(session, loan, actor="owner", channel="email", now=T0)
    with pytest.raises(ValueError):
        subp.respond(session, s, kind="declined", actor="owner")
    subp.respond(session, s, kind="declined", actor="owner", note="Outside appetite for blanket loans")
    assert s.status == "declined" and subp.active(session, loan.id) is None
    with pytest.raises(ValueError):
        subp.respond(session, s, kind="in_review", actor="owner")


def test_silent_lender_gets_one_follow_up_task(session, registry, company):
    loan = ready_file(session, registry, company)
    subp = registry.get("submission")
    s = subp.submit(session, loan, actor="owner", channel="email", now=T0)
    session.commit()
    sentinel.run_checks(session, registry, now=T0 + timedelta(hours=47))
    assert not session.scalars(select(Task).where(Task.kind == "lender_follow_up")).all()
    sentinel.run_checks(session, registry, now=T0 + timedelta(hours=49))
    sentinel.run_checks(session, registry, now=T0 + timedelta(hours=60))
    [task] = session.scalars(select(Task).where(Task.kind == "lender_follow_up")).all()
    assert task.entity_id == str(s.id)


def test_consumer_files_are_checked_by_consumer_underwriting(session, registry, company, monkeypatch):
    from .test_underwriting_consumer import consumer_file, prepare
    intake = registry.get("intake")
    started = intake.start(session, company.id, section="consumer", actor="owner",
                           borrower={"full_name": "Sam Home", "email": "sam@example.com"})
    assert registry.get("submission").blockers(session, started) == ["The application is not completed"]
    loan = consumer_file(session, registry, company)
    prepare(session, registry, company, loan, monkeypatch)
    problems = registry.get("submission").blockers(session, loan)
    assert problems[0] == "Underwriting decision is conditions, not ready"
    assert any("Pay stubs and W-2s" in p for p in problems)
