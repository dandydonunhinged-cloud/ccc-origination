from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from tmap.kernel import sentinel
from tmap.kernel.models import AuditLog, Event, Task
from tmap.pods.lenders import carryover
from tmap.pods.lenders.pod import (GuidelineRules, GuidelineTier, Lender, Program, RateSheet, is_usable)

from .conftest import T0

FIX = Path(__file__).parent / "fixtures"
WHOLESALE = FIX / "wholesale_lenders_master.json"
MATRIX = FIX / "LENDER_ROUTING_MATRIX.json"
REAL_WHOLESALE = Path("/home/user/dandydonunhinged-cloud/mortgage-deals/wholesale_lenders_master.json")
REAL_MATRIX = Path("/home/user/clickclickclose-api/LENDER_ROUTING_MATRIX.json")


@pytest.fixture
def pod(registry):
    return registry.get("lenders")


@pytest.fixture
def program(session, company, pod):
    lender = pod.add_lender(session, company.id, slug="acme", name="Acme", channels=["broker"], states=["tx"], actor="t")
    prog = pod.add_program(session, lender, key="dscr", name="DSCR", section="investor", product_type="dscr")
    session.commit()
    return prog


def tier(session, pod, program, source="carried over: x.json", **rules):
    t = pod.add_guideline(session, program, rules or {"max_ltv": 75}, source=source, actor="t")
    session.commit()
    return t


def verify(session, pod, kind, row, when=T0, by="Pat Loan Officer", source="https://lender.example/guidelines.pdf"):
    pod.verify(session, kind, row.id, verified_by=by, source=source, now=when)
    session.commit()


# -- GuidelineRules ----------------------------------------------------------------------
def test_rules_accept_sane_values_and_uppercase_states():
    r = GuidelineRules(min_fico=680, max_ltv="75.5", states=["tx", "ok", "TX"], loan_min=1, loan_max=2)
    assert r.states == ["OK", "TX"]


@pytest.mark.parametrize("bad", [
    {"min_fico": 200}, {"min_fico": 900}, {"max_ltv": 0}, {"max_ltv": 101}, {"min_dscr": -1}, {"min_dscr": 6},
    {"loan_min": 10, "loan_max": 5}, {"min_units": 5, "max_units": 2}, {"states": ["TEX"]}, {"states": ["T1"]},
    {"occupancy": ["vacation"]}, {"made_up_field": 1},
])
def test_rules_reject_bad_values(bad):
    with pytest.raises(ValidationError if "states" not in bad else (ValidationError, ValueError)):
        GuidelineRules(**bad)


# -- usability -------------------------------------------------------------------------
def test_unverified_is_not_usable(session, company, pod, program):
    t = tier(session, pod, program)
    assert not is_usable(t, T0)
    assert pod.usable_tiers(session, company.id, T0) == []
    assert pod.unusable_reasons(t, T0) == ["status is unverified"]


def test_verified_is_usable_until_day_90(session, company, pod, program):
    t = tier(session, pod, program)
    verify(session, pod, "guideline", t)
    assert [x[2].id for x in pod.usable_tiers(session, company.id, T0)] == [t.id]
    assert pod.unusable_reasons(t, T0) == []
    assert is_usable(t, T0 + timedelta(days=90))
    assert pod.usable_tiers(session, company.id, T0, section="consumer") == []


def test_row_verified_91_days_ago_is_not_usable(session, company, pod, program):
    t = tier(session, pod, program)
    verify(session, pod, "guideline", t, when=T0 - timedelta(days=91))
    assert not is_usable(t, T0)
    assert pod.usable_tiers(session, company.id, T0) == []
    assert "over 90 days ago" in pod.unusable_reasons(t, T0)[0]


def test_retired_row_is_not_usable(session, company, pod, program):
    t = tier(session, pod, program)
    verify(session, pod, "guideline", t)
    t.status = "retired"
    session.commit()
    assert not is_usable(t, T0) and pod.usable_tiers(session, company.id, T0) == []
    assert pod.unusable_reasons(t, T0) == ["status is retired"]


def test_rate_sheet_outside_window_is_not_usable(session, pod, program):
    sheet = pod.add_rate_sheet(session, program, {"rows": []}, effective_from=T0 + timedelta(days=1),
                               effective_to=T0 + timedelta(days=10), source="x", actor="t")
    verify(session, pod, "rate_sheet", sheet)
    assert not is_usable(sheet, T0)  # not yet effective
    assert pod.unusable_reasons(sheet, T0) == ["outside its effective dates"]
    assert is_usable(sheet, T0 + timedelta(days=2))
    assert not is_usable(sheet, T0 + timedelta(days=10))  # end is exclusive


# -- verify() -----------------------------------------------------------------------------
@pytest.mark.parametrize("by,source", [("", "https://x.example"), ("  ", "https://x.example"),
                                        ("Pat", ""), ("Pat", "   "), (None, "https://x.example")])
def test_verify_needs_person_and_source(session, pod, program, by, source):
    t = tier(session, pod, program)
    with pytest.raises(ValueError):
        pod.verify(session, "guideline", t.id, verified_by=by, source=source, now=T0)
    assert t.status == "unverified"


@pytest.mark.parametrize("source", ["carried over: x.json", "  Carried Over from old system"])
def test_verify_refuses_carried_over_source(session, pod, program, source):
    t = tier(session, pod, program)
    with pytest.raises(ValueError, match="not a source"):
        pod.verify(session, "guideline", t.id, verified_by="Pat", source=source, now=T0)
    assert t.status == "unverified" and t.verified_by is None


def test_new_version_retires_older_and_emits_guideline_changed(session, company, registry, pod, program):
    v1 = tier(session, pod, program, max_ltv=75)
    verify(session, pod, "guideline", v1)
    v2 = tier(session, pod, program, max_ltv=70)
    assert v2.version == 2 and v1.status == "verified"  # adding retires nothing
    verify(session, pod, "guideline", v2, when=T0 + timedelta(days=1))
    session.refresh(v1)
    assert (v1.status, v2.status) == ("retired", "verified")
    events = session.scalars(select(Event).where(Event.type == "lenders.guideline.changed")).all()
    assert [e.payload["tier_id"] for e in events] == [v1.id, v2.id]
    assert [x[2].id for x in pod.usable_tiers(session, company.id, T0 + timedelta(days=1))] == [v2.id]
    with pytest.raises(ValueError):
        pod.verify(session, "guideline", v1.id, verified_by="Pat", source="https://x.example", now=T0)


def test_verifying_rate_sheet_emits_rates_published(session, pod, program):
    sheet = pod.add_rate_sheet(session, program, {"rows": []}, effective_from=T0, effective_to=T0 + timedelta(days=5),
                               source="x", actor="t")
    assert session.scalars(select(Event).where(Event.type == "rates.published")).all() == []
    verify(session, pod, "rate_sheet", sheet)
    (event,) = session.scalars(select(Event).where(Event.type == "rates.published")).all()
    assert event.payload["rate_sheet_id"] == sheet.id and event.payload["program_id"] == program.id


# -- self-checks --------------------------------------------------------------------------
def checks_by_name(pod):
    return {c.name: c for c in pod.checks()}


def test_overdue_row_marked_stale_with_exactly_one_task(session, company, pod, program):
    t = tier(session, pod, program)
    verify(session, pod, "guideline", t, when=T0 - timedelta(days=91))
    check = checks_by_name(pod)["guidelines_past_verification"]
    assert not check.fn(session, T0).ok
    check.remedy(session, T0)
    session.commit()
    assert t.status == "stale" and not is_usable(t, T0)
    tasks = session.scalars(select(Task).where(Task.kind == "reverify_lenders")).all()
    assert len(tasks) == 1 and tasks[0].company_id == company.id
    assert check.fn(session, T0).ok
    check.remedy(session, T0)  # a second run adds nothing
    session.commit()
    assert len(session.scalars(select(Task).where(Task.kind == "reverify_lenders")).all()) == 1


def test_the_reverify_task_closes_once_nothing_is_stale(session, pod, program):
    t = tier(session, pod, program)
    verify(session, pod, "guideline", t, when=T0 - timedelta(days=91))
    checks_by_name(pod)["guidelines_past_verification"].remedy(session, T0)
    session.commit()
    current = checks_by_name(pod)["reverify_task_current"]
    assert current.fn(session, T0).ok  # still stale: the task is rightly open
    verify(session, pod, "guideline", t, when=T0)
    session.commit()
    assert not current.fn(session, T0).ok
    current.remedy(session, T0)
    session.commit()
    task = session.scalars(select(Task).where(Task.kind == "reverify_lenders")).one()
    assert task.done_at is not None and current.fn(session, T0).ok


def test_the_weekly_count_is_rows_coming_due_not_rows_already_overdue(session, pod, program):
    soon = pod.add_guideline(session, program, {"max_ltv": 70}, source="x", actor="t", name="Tier A")
    late = pod.add_guideline(session, program, {"max_ltv": 65}, source="x", actor="t", name="Tier B")
    session.commit()
    verify(session, pod, "guideline", soon, when=T0 - timedelta(days=80))
    verify(session, pod, "guideline", late, when=T0 - timedelta(days=95))
    session.commit()
    found = {f["kind"]: f for f in pod.optimize(session, T0)}
    assert found["due_for_reverification_in_14_days"]["count"] == 1


def test_two_overdue_rows_still_one_task(session, pod, program):
    a, b = tier(session, pod, program, max_ltv=70), tier(session, pod, program, max_ltv=65)
    for row in (a, b):
        verify(session, pod, "guideline", row, when=T0 - timedelta(days=100))
    checks_by_name(pod)["guidelines_past_verification"].remedy(session, T0)
    session.commit()
    assert len(session.scalars(select(Task).where(Task.kind == "reverify_lenders")).all()) == 1


def test_expired_rate_sheet_is_retired(session, pod, program):
    sheet = pod.add_rate_sheet(session, program, {}, effective_from=T0 - timedelta(days=10),
                               effective_to=T0 - timedelta(days=1), source="x", actor="t")
    verify(session, pod, "rate_sheet", sheet, when=T0 - timedelta(days=10))
    check = checks_by_name(pod)["rate_sheets_expired"]
    assert not check.fn(session, T0).ok
    check.remedy(session, T0)
    session.commit()
    assert sheet.status == "retired" and check.fn(session, T0).ok


def test_checks_run_through_the_sentinel(session, company, registry, pod, program):
    verify(session, pod, "guideline", tier(session, pod, program), when=T0 - timedelta(days=95))
    sentinel.run_checks(session, registry, T0)
    session.commit()
    assert session.scalars(select(Task).where(Task.kind == "reverify_lenders")).one()


# -- carry-over importer (small fixtures) ------------------------------------------------------
@pytest.fixture
def imported(session, company, registry):
    counts = carryover.import_carryover(session, registry, company.id, WHOLESALE, MATRIX, "tester")
    session.commit()
    return counts


def lender_named(session, slug):
    return session.scalars(select(Lender).where(Lender.slug == slug)).one()


def program_of(session, lender, key):
    return session.scalars(select(Program).where(Program.lender_id == lender.id, Program.key == key)).one()


def tiers_of(session, program):
    return session.scalars(select(GuidelineTier).where(GuidelineTier.program_id == program.id)).all()


def test_merges_by_normalised_name_and_keeps_display_name(session, imported):
    alpha = lender_named(session, "alpha-capital-llc")
    assert alpha.name == "Alpha Capital LLC" and alpha.channels == ["broker"]
    assert alpha.website == "https://alpha.example.com"
    assert imported["lenders_in_both_files"] == 1
    assert imported["lenders_created"] == 5  # alpha, beta, gamma, delta, epsilon
    assert session.scalars(select(Lender).where(Lender.name.like("Alpha%"))).all() == [alpha]


def test_conservative_value_rule_and_note(session, imported):
    alpha = lender_named(session, "alpha-capital-llc")
    (t,) = tiers_of(session, program_of(session, alpha, "dscr"))
    r = t.rules
    assert (r["min_fico"], r["loan_min"], r["loan_max"]) == (680, 100000, 2500000)
    assert float(r["max_ltv"]) == 75 and float(r["min_dscr"]) == 1.0
    assert r["property_types"] == ["2-4_unit", "sfr"]
    for field in ("min_fico", "max_ltv", "loan_min", "loan_max"):
        assert field in r["notes"]
    assert "wholesale_lenders_master.json=80" in r["notes"] and "wholesale_lenders_master.json" in r["notes"]
    assert "LENDER_ROUTING_MATRIX.json=75" in r["notes"]
    assert t.source == "carried over: wholesale_lenders_master.json, LENDER_ROUTING_MATRIX.json"


def test_source_names_only_files_that_carried_the_program(session, imported):
    alpha = lender_named(session, "alpha-capital-llc")
    (bridge,) = tiers_of(session, program_of(session, alpha, "bridge"))
    assert bridge.source == "carried over: LENDER_ROUTING_MATRIX.json"
    assert "min_dscr" not in bridge.rules  # only dscr programs get a ratio
    (beta,) = tiers_of(session, program_of(session, lender_named(session, "beta-lending"), "bank-statement"))
    assert beta.source == "carried over: wholesale_lenders_master.json"


def test_nationwide_expands_and_unknown_states_are_flagged(session, imported):
    assert len(lender_named(session, "alpha-capital-llc").states) == 51
    assert "DC" in lender_named(session, "alpha-capital-llc").states
    assert lender_named(session, "delta-commercial").states == ["OK", "TX"]
    for slug in ("beta-lending", "gamma-funding", "epsilon"):  # not in the matrix, or an unrecognised value
        lender = lender_named(session, slug)
        assert lender.states == [] and lender.notes == "states unknown; verify"
    assert imported["lenders_states_unknown"] == 3


def test_unmapped_products_are_reported_not_invented(session, imported):
    assert imported["unmapped_products"] == {"Weird Product": 2, "car_wash_loan": 1}
    assert imported["unmapped_product_count"] == 3
    keys = {p.key for p in session.scalars(select(Program))}
    assert not any("weird" in k or "car" in k for k in keys)


def test_zero_credit_and_invalid_ltv_are_skipped_and_counted(session, imported):
    (beta,) = tiers_of(session, program_of(session, lender_named(session, "beta-lending"), "non-qm"))
    assert "min_fico" not in beta.rules and float(beta.rules["max_ltv"]) == 85
    assert imported["invalid_values"] == 1  # Gamma's max_ltv of 150; the 0 credit score is "unknown", not invalid
    (gamma,) = tiers_of(session, program_of(session, lender_named(session, "gamma-funding"), "no-ratio-dscr"))
    assert gamma.rules == {"min_fico": 620}  # no ratio on a no-ratio program, bad LTV dropped


def test_program_mapping_and_sections(session, imported):
    delta = lender_named(session, "delta-commercial")
    cmbs = program_of(session, delta, "cmbs")
    assert (cmbs.section, cmbs.product_type) == ("commercial", "cmbs")
    assert tiers_of(session, program_of(session, delta, "dscr"))[0].rules["max_ltv"] == "70"
    ff = program_of(session, lender_named(session, "alpha-capital-llc"), "fix-and-flip")
    assert (ff.section, ff.product_type) == ("investor", "fix_flip")
    # a program with no numbers in the source still exists but gets no tier
    assert tiers_of(session, program_of(session, lender_named(session, "epsilon"), "mezzanine")) == []


def test_no_rates_or_compensation_imported(session, imported):
    from tmap.pods.lenders.pod import Compensation
    assert session.scalars(select(RateSheet)).all() == [] and session.scalars(select(Compensation)).all() == []
    assert not any("7.25" in str(t.rules) for t in session.scalars(select(GuidelineTier)))


def test_everything_unverified_and_nothing_usable(session, company, pod, imported):
    rows = session.scalars(select(GuidelineTier)).all()
    assert rows and all(t.status == "unverified" and t.verified_by is None and t.verified_at is None for t in rows)
    assert all(t.source.startswith("carried over: ") for t in rows)
    assert pod.usable_tiers(session, company.id, T0) == []
    assert session.scalars(select(Event).where(Event.type == "lenders.guideline.changed")).all() == []
    assert all(not is_usable(t, T0) for t in rows)


def test_second_run_creates_nothing(session, company, registry, imported):
    def snapshot():
        return [session.query(m).count() for m in (Lender, Program, GuidelineTier)]

    before = snapshot()
    again = carryover.import_carryover(session, registry, company.id, WHOLESALE, MATRIX, "tester")
    session.commit()
    assert snapshot() == before
    assert (again["lenders_created"], again["programs_created"], again["tiers_created"]) == (0, 0, 0)
    assert again["lenders_existing"] == 5 and again["tiers_existing_identical"] == imported["tiers_created"]


def test_import_writes_one_audit_row_per_run(session, imported):
    rows = session.scalars(select(AuditLog).where(AuditLog.entity == "lender_import")).all()
    assert len(rows) == 1 and rows[0].actor == "tester"
    assert rows[0].after["lenders_created"] == 5 and rows[0].after["unmapped_products"]["Weird Product"] == 2


# -- the real files, when present ----------------------------------------------------------------
def test_real_files_import_nothing_usable(session, company, registry, pod):
    if not (REAL_WHOLESALE.exists() and REAL_MATRIX.exists()):
        pytest.skip("old data files are not on this machine")
    counts = carryover.import_carryover(session, registry, company.id, REAL_WHOLESALE, REAL_MATRIX, "tester")
    session.commit()
    assert session.query(Lender).count() > 100 and counts["lenders_created"] > 100
    assert pod.usable_tiers(session, company.id, T0) == []
    assert all(t.status == "unverified" for t in session.scalars(select(GuidelineTier)))


# -- verify_guideline: verification with figures corrected on the spot -----------------------------
def test_verify_guideline_without_changes_is_a_plain_verification(session, company, pod, program):
    t = tier(session, pod, program, min_fico=680)
    done = pod.verify_guideline(session, t.id, verified_by="Pat", source="Rate sheet 2026-12-01 p3",
                                rules={"min_fico": 680}, now=T0)
    assert done.id == t.id and done.status == "verified" and is_usable(done, T0)
    assert session.scalars(select(AuditLog).where(AuditLog.action == "correct_on_verify")).all() == []


def test_verify_guideline_with_changes_versions_and_audits(session, company, pod, program):
    t = tier(session, pod, program, min_fico=680, max_ltv=75, notes="from the old files")
    done = pod.verify_guideline(session, t.id, verified_by="Pat", source="Rate sheet 2026-12-01 p3",
                                rules={"min_fico": 700, "max_ltv": 75, "notes": "from the old files"}, now=T0)
    session.commit()
    assert done.id != t.id and done.version == 2 and done.rules["min_fico"] == 700
    assert done.rules["notes"].startswith("from the old files | Corrected when verified by Pat on 2026-12-07")
    assert t.status == "retired" and is_usable(done, T0)
    log = session.scalars(select(AuditLog).where(AuditLog.action == "correct_on_verify")).one()
    assert log.actor == "Pat" and log.before == {"replaces": t.id, "rules": {"min_fico": 680, "max_ltv": "75",
                                                                              "notes": "from the old files"}}
    assert log.after["changed"] == ["min_fico"]


@pytest.mark.parametrize("kwargs", [
    {"source": "short"}, {"source": "  "}, {"verified_by": " "}, {"source": "carried over: old.json file"},
    {"rules": {"min_fico": 100}}, {"rules": {"made_up": 1}}, {"rules": {"loan_min": 9, "loan_max": 1}},
])
def test_verify_guideline_rejects_bad_input_and_changes_nothing(session, company, pod, program, kwargs):
    t = tier(session, pod, program, min_fico=680)
    args = {"verified_by": "Pat", "source": "Rate sheet 2026-12-01 p3", "rules": {"min_fico": 690}, **kwargs}
    with pytest.raises(ValueError):
        pod.verify_guideline(session, t.id, now=T0, **args)
        session.flush()
    session.rollback()
    assert session.scalars(select(GuidelineTier)).all() == [t] and t.status == "unverified" and t.rules == {"min_fico": 680}


def test_verify_guideline_refuses_a_retired_or_missing_row(session, company, pod, program):
    t = tier(session, pod, program)
    verify(session, pod, "guideline", t)
    newer = tier(session, pod, program, max_ltv=70)
    verify(session, pod, "guideline", newer)
    for row_id in (t.id, 9999):
        with pytest.raises(ValueError, match="retired"):
            pod.verify_guideline(session, row_id, verified_by="Pat", source="Rate sheet 2026-12-01 p3", now=T0)
