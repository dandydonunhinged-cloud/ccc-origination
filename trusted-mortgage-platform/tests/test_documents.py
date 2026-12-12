import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import ai, bus, crypto, sentinel, storage
from tmap.kernel.models import Event, Task
from tmap.pods.documents.pod import Document, Fact, Requirement, _mask, parse_value
from tmap.pods.documents.rules import build_checklist

from .conftest import T0
from .test_pricing import RULES, SHEET, lender_program, reference_file


def make_pdf(lines: list[str]) -> bytes:
    """A small, valid one-page PDF with a real text layer."""
    body = "BT /F1 11 Tf 50 750 Td 14 TL " + " ".join(
        "(" + s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") '" for s in lines) + " ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> "
            "/Contents 5 0 R >>",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            f"<< /Length {len(body)} >>\nstream\n{body}\nendstream"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


STATEMENT = make_pdf(["First Example Bank", "Account holder: Pat Example", "Account ending 4321",
                      "Statement period 2026-10-01 to 2026-11-30", "Ending balance $95,000.00"])


class Reader:
    """Stands in for the AI layer: answers each extraction with the facts given for that document type."""
    def __init__(self, answers: dict):
        self.answers, self.calls = answers, 0

    def __call__(self, req: ai.AIRequest) -> str:
        self.calls += 1
        for code, facts in self.answers.items():
            if f'"{code}"' in req.prompt or code in (req.system or ""):
                return json.dumps(facts)
        return json.dumps(next(iter(self.answers.values())))


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setenv("TMAP_STORAGE_DIR", str(tmp_path / "store"))


def docs_pod(registry, answers=None, fail=False):
    pod = registry.get("documents")
    if fail:
        pod._router = ai.AIRouter([ai.ApexProvider(base_url="")])
    else:
        pod._router = ai.AIRouter([ai.SandboxProvider(Reader(answers or {}), enabled=True)])
    return pod


BANK = {"account_holder": {"value": "Pat Example", "quote": "Account holder: Pat Example"},
        "institution": {"value": "First Example Bank", "quote": "First Example Bank"},
        "account_last4": {"value": "4321", "quote": "Account ending 4321"},
        "statement_end_date": {"value": "2026-11-30", "quote": "2026-10-01 to 2026-11-30"},
        "ending_balance": {"value": "95000.00", "quote": "Ending balance $95,000.00"}}


def completed_file(session, registry, company):
    loan = reference_file(session, registry, company)
    registry.get("intake").complete(session, loan, actor="owner")
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=1))
    return loan


# -- storage ------------------------------------------------------------------------------------
def test_storage_encrypts_at_rest_and_checks_integrity(tmp_path):
    store = storage.LocalStore(tmp_path / "s")
    s = store.put(STATEMENT)
    raw = (tmp_path / "s").rglob("*")
    on_disk = b"".join(p.read_bytes() for p in raw if p.is_file())
    assert b"Pat Example" not in on_disk and b"%PDF" not in on_disk
    assert store.get(s.key, s.wrapped_key, s.sha256) == STATEMENT
    with pytest.raises(Exception):
        store.get(s.key, s.wrapped_key, "0" * 64)


@pytest.mark.parametrize("data,why", [
    (b"MZ\x90\x00 not a document", "type"),
    (b"%PDF-1.4\n1 0 obj << /OpenAction << /S /JavaScript /JS (app.alert(1)) >> >> endobj", "active"),
    (b"", "empty"),
])
def test_uploads_are_refused_by_content_not_name(data, why):
    with pytest.raises(storage.Rejected):
        storage.check_upload(data)


def test_signed_links_expire_and_cannot_be_forged():
    token = storage.sign_link(7, 3, now=T0)
    assert storage.open_link(token, now=T0 + timedelta(minutes=5)) == (7, 3)
    with pytest.raises(Exception):
        storage.open_link(token, now=T0 + timedelta(minutes=11))
    with pytest.raises(Exception):
        storage.open_link(token[:-2] + ("AA" if not token.endswith("AA") else "BB"), now=T0)
    for junk in ("", "abc", "é.é", token.split(".")[0] + ".ñ"):
        with pytest.raises(ValueError):
            storage.open_link(junk, now=T0)


# -- parsing ------------------------------------------------------------------------------------
def test_values_are_parsed_exactly_and_long_numbers_masked():
    assert parse_value("money", "$1,234.565") == "123457"
    assert parse_value("money", -12.5) == "-1250"
    assert parse_value("money", "about ten") is None
    assert parse_value("date", "2026-11-30") == "2026-11-30" and parse_value("date", "11/30") is None
    assert _mask("acct 1234567890 ssn 123-45-6789 in 2026") == "acct •••7890 ssn •••6789 in 2026"


# -- checklist ----------------------------------------------------------------------------------
def test_completed_application_gets_its_checklist(session, registry, company):
    docs_pod(registry)
    loan = completed_file(session, registry, company)
    reqs = registry.get("documents").requirements(session, loan.id)
    codes = [r.code for r in reqs]
    assert "photo_id" in codes and "bank_statement" in codes and "purchase_contract" in codes
    assert codes.count("rehab_budget") == 3  # one per property
    assert [r.code for r in reqs].count("payoff_statement") == 1  # the owned property with a lien
    # Building again adds nothing.
    assert registry.get("documents").build(session, session.get(type(loan), loan.id)) == []


def test_consumer_checklist_asks_for_income_documents():
    class P:  # minimal stand-ins
        def __init__(self, **kw):
            self.__dict__.update({"role": "borrower", "employment": {}, "citizenship": "us_citizen",
                                  "owned": False, "units": 1, "rehab_budget_cents": None, "occupancy": "primary",
                                  "existing_liens_cents": None, "monthly_rent_cents": None, **kw})
    wage = build_checklist(section="consumer", loan_type="conventional", purpose="purchase",
                           parties=[P(employment={"type": "w2"})], properties=[P()])
    own = build_checklist(section="consumer", loan_type="conventional", purpose="purchase",
                          parties=[P(employment={"type": "self_employed"})], properties=[P()])
    assert {"pay_stub", "w2"} <= {i.code for i in wage}
    assert "tax_return" in {i.code for i in own} and "pay_stub" not in {i.code for i in own}


# -- upload, read, confirm, price ---------------------------------------------------------------
def upload_statement(session, registry, loan, data=STATEMENT, name="statement.pdf"):
    pod = registry.get("documents")
    req = next(r for r in pod.requirements(session, loan.id) if r.code == "bank_statement")
    doc = pod.upload(session, loan, data, filename=name, actor="owner", requirement=req, now=T0)
    session.commit()
    return pod, req, doc


def test_bank_statement_upload_yields_confirmed_facts_that_feed_pricing(session, registry, company):
    """The pod's done criterion, end to end."""
    reader = Reader({"bank_statement": BANK})
    docs_pod(registry, {"bank_statement": BANK})
    registry.get("documents")._router.providers["sandbox"].responder = reader
    lender_program(session, registry, company, rules={**RULES, "reserves_months": 6})
    loan = completed_file(session, registry, company)
    [before] = registry.get("pricing").current_results(session, loan.id)
    assert {r["rule"]: r["result"] for r in before.rules}["reserves"] == "unknown"

    pod, req, doc = upload_statement(session, registry, loan)
    assert req.status == "received"
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=2))  # the worker reads it
    session.refresh(doc)
    assert doc.status == "read" and doc.reader == "sandbox/sandbox" and reader.calls == 1
    assert doc.flags == []  # current, and the name matches the borrower
    facts = {f.name: f for f in pod.facts(session, doc.id)}
    assert facts["ending_balance"].proposed == "9500000" and facts["ending_balance"].status == "proposed"

    # Nothing counts until a person confirms; correcting one value is recorded as a correction.
    for name, f in facts.items():
        pod.confirm_fact(session, f, actor="owner", value="90000" if name == "ending_balance" else None,
                         now=T0 + timedelta(minutes=3))
    session.commit()
    assert facts["ending_balance"].status == "corrected" and facts["ending_balance"].value == "9000000"
    assert doc.status == "accepted"
    assert req.status == "received"  # two statements are required; one is accepted
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=4))

    [after] = registry.get("pricing").current_results(session, loan.id)
    reserves = {r["rule"]: r for r in after.rules}["reserves"]
    # Uses are $320,000.50 against a $400,000 loan, so nothing is needed to close:
    # $90,000 / $3,583.33 a month = 25.11 months against 6 required.
    assert reserves["result"] == "pass" and reserves["reason"].startswith("25.11 months"), reserves
    assert after.reason == "document facts confirmed"
    verified = pod.verified_figures(session, loan.id)
    assert verified["liquid_assets"] == 9_000_000 and verified["accounts"] == 1


def test_confirmed_rent_replaces_stated_rent_in_pricing(session, registry, company):
    docs_pod(registry, {"lease": {"monthly_rent": {"value": "2400", "quote": "Rent: $2,400 per month"},
                                  "lease_start": {"value": "2026-01-01"}, "lease_end": {"value": "2027-12-31"}}})
    lender_program(session, registry, company)
    loan = completed_file(session, registry, company)
    pod = registry.get("documents")
    from tmap.pods.intake.pod import Property
    prop = session.scalars(select(Property).where(Property.loan_file_id == loan.id, Property.owned.is_(True))).first()
    prop.monthly_rent_cents = 1_800_00
    req = pod.add_requirement(session, loan, code="lease", actor="owner", property_id=prop.id)
    doc = pod.upload(session, loan, make_pdf(["Residential lease", "Monthly rent $2,400", "Term 2026-2027 " * 3]),
                     filename="lease.pdf", actor="owner", requirement=req, now=T0)
    pod.read(session, doc, now=T0)
    assert any("differs from" in f for f in doc.flags)  # $2,400 vs $1,800 stated
    for f in pod.facts(session, doc.id):
        pod.confirm_fact(session, f, actor="owner", now=T0)
    session.commit()
    bus.run_cycle(session, registry, now=T0 + timedelta(minutes=5))
    assert pod.verified_figures(session, loan.id)["properties"][prop.id]["monthly_rent"] == 2_400_00
    [r] = registry.get("pricing").current_results(session, loan.id)
    assert any("monthly rent" in n for n in r.price_notes)


def test_flags_old_statement_and_unknown_name(session, registry, company):
    stale = {**BANK, "account_holder": {"value": "Someone Else"},
             "statement_end_date": {"value": "2026-08-31"}}
    pod = docs_pod(registry, {"bank_statement": stale})
    loan = completed_file(session, registry, company)
    _, _, doc = upload_statement(session, registry, loan)
    pod.read(session, doc, now=T0)
    assert any("does not match anyone" in f for f in doc.flags)
    assert any("more than 60 days old" in f for f in doc.flags)


def test_scan_without_text_goes_to_manual_entry(session, registry, company):
    pod = docs_pod(registry, {"bank_statement": BANK})
    loan = completed_file(session, registry, company)
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    _, _, doc = upload_statement(session, registry, loan, data=png, name="phone photo.png")
    assert doc.filename == "phone photo.png"
    pod.read(session, doc, now=T0)
    assert doc.status == "needs_review" and "by hand" in doc.review_note
    fact = pod.add_fact(session, doc, name="ending_balance", actor="owner", value="12,000.00", now=T0)
    assert fact.value == "1200000" and fact.status == "corrected"
    assert doc.status == "needs_review"  # the other four facts are still undecided
    for f in pod.facts(session, doc.id):
        if f.status == "proposed":
            with pytest.raises(ValueError):
                pod.confirm_fact(session, f, actor="owner")  # nothing was read: a value is required
            pod.reject_fact(session, f, actor="owner", now=T0)
    assert doc.status == "accepted"
    with pytest.raises(ValueError):
        pod.add_fact(session, doc, name="not_a_fact", actor="owner", value="1")


def test_ai_outage_falls_back_to_manual_entry(session, registry, company):
    pod = docs_pod(registry, fail=True)
    loan = completed_file(session, registry, company)
    _, _, doc = upload_statement(session, registry, loan)
    pod.read(session, doc, now=T0)
    assert doc.status == "needs_review" and "AIUnavailable" in doc.review_note


def test_duplicates_and_mismatched_items_are_refused(session, registry, company):
    docs_pod(registry)
    loan = completed_file(session, registry, company)
    pod, req, _ = upload_statement(session, registry, loan)
    with pytest.raises(storage.Rejected):
        pod.upload(session, loan, STATEMENT, filename="again.pdf", actor="owner", requirement=req)
    other = registry.get("intake").start(session, company.id, section="investor", actor="owner",
                                         borrower={"full_name": "Lee Other", "email": "lee@example.com"})
    with pytest.raises(ValueError):
        pod.upload(session, other, make_pdf(["x" * 60]), filename="x.pdf", actor="owner", requirement=req)


def test_rejecting_a_document_reopens_its_item(session, registry, company):
    docs_pod(registry)
    loan = completed_file(session, registry, company)
    pod, req, doc = upload_statement(session, registry, loan)
    with pytest.raises(ValueError):
        pod.reject_document(session, doc, actor="owner", reason=" ")
    pod.reject_document(session, doc, actor="owner", reason="Page 2 is missing")
    assert doc.status == "rejected" and req.status == "needed"


def test_checklist_completes_once_every_required_item_is_accepted_or_waived(session, registry, company):
    pod = docs_pod(registry, {"bank_statement": BANK})
    loan = completed_file(session, registry, company)
    for r in pod.requirements(session, loan.id):
        if r.code != "bank_statement":
            pod.waive(session, r, actor="owner", reason="test")
    req = next(r for r in pod.requirements(session, loan.id) if r.code == "bank_statement")
    for i, end in enumerate(("2026-10-31", "2026-11-30")):
        answer = {**BANK, "statement_end_date": {"value": end}}
        pod._router.providers["sandbox"].responder = Reader({"bank_statement": answer})
        doc = pod.upload(session, loan, make_pdf([f"Statement {i}", "Ending balance and more text here " * 2]),
                         filename=f"s{i}.pdf", actor="owner", requirement=req, now=T0)
        pod.read(session, doc, now=T0)
        for f in pod.facts(session, doc.id):
            pod.confirm_fact(session, f, actor="owner", now=T0)
    session.commit()
    assert req.status == "accepted"
    done = session.scalars(select(Event).where(Event.type == "document.checklist.complete")).all()
    assert len(done) == 1 and done[0].payload["loan_file_id"] == loan.id
    # Two statements of one account count once, at the latest balance.
    assert pod.verified_figures(session, loan.id)["accounts"] == 1


def test_self_checks_reread_stuck_uploads_and_task_waiting_facts(session, registry, company):
    pod = docs_pod(registry, {"bank_statement": BANK})
    loan = completed_file(session, registry, company)
    _, _, doc = upload_statement(session, registry, loan)
    later = T0 + timedelta(minutes=30)
    first = sentinel.run_checks(session, registry, now=later)
    session.refresh(doc)
    assert doc.status == "read" and first["auto_corrected"] >= 1
    sentinel.run_checks(session, registry, now=later + timedelta(days=2))
    tasks = session.scalars(select(Task).where(Task.kind == "confirm_document_facts")).all()
    assert len(tasks) == 1 and tasks[0].entity_id == str(doc.id)
    sentinel.run_checks(session, registry, now=later + timedelta(days=3))
    assert len(session.scalars(select(Task).where(Task.kind == "confirm_document_facts")).all()) == 1


def test_weekly_review_reports_accuracy_by_document_type(session, registry, company):
    pod = docs_pod(registry, {"bank_statement": BANK})
    loan = completed_file(session, registry, company)
    _, _, doc = upload_statement(session, registry, loan)
    pod.read(session, doc, now=T0)
    for f in pod.facts(session, doc.id):
        pod.confirm_fact(session, f, actor="owner", value="1" if f.name == "ending_balance" else None, now=T0)
    [report] = [r for r in pod.optimize(session, T0 + timedelta(days=1)) if r["kind"].startswith("extraction")]
    [row] = report["rows"]
    assert row["code"] == "bank_statement" and row["confirmed"] == 4 and row["corrected"] == 1
    assert row["accuracy_pct"] == 80


def test_reserves_count_only_what_is_left_after_closing():
    from tmap.pods.pricing import calc
    from tmap.pods.pricing.pod import evaluate_tier
    m = calc.DealMetrics(loan=100_000_00, value=None, cost=None, arv=None, ltv=None, ltc=None, arv_ltv=None,
                         monthly_pitia=2_000_00)

    def reserves(liquid, cash):
        rules = evaluate_tier({"reserves_months": 6}, ["TX"], section="investor", loan_type=None, fico=None,
                              props=[], m=m, multi_ok_needed=False, liquid_assets=liquid, cash_to_close=cash)
        return next(r for r in rules if r["rule"] == "reserves")

    assert reserves(None, 0)["result"] == "unknown"
    assert reserves(50_000_00, 30_000_00)["reason"].startswith("10.00 months")       # $20,000 left: pass
    assert reserves(50_000_00, 30_000_00)["result"] == "pass"
    assert reserves(30_000_00, 25_000_00)["result"] == "fail"                         # 2.5 months
    assert reserves(10_000_00, 25_000_00)["reason"].startswith("0.00 months")         # short to close


def test_rejecting_every_fact_does_not_accept_the_document(session, registry, company):
    pod = docs_pod(registry, {"bank_statement": BANK})
    loan = completed_file(session, registry, company)
    _, req, doc = upload_statement(session, registry, loan)
    pod.read(session, doc, now=T0)
    for f in pod.facts(session, doc.id):
        pod.reject_fact(session, f, actor="owner", now=T0)
    assert doc.status == "needs_review" and "No fact" in doc.review_note
    assert req.status == "received"


def test_decided_documents_are_closed_to_changes(session, registry, company):
    pod = docs_pod(registry, {"bank_statement": BANK})
    loan = completed_file(session, registry, company)
    _, req, doc = upload_statement(session, registry, loan)
    pod.read(session, doc, now=T0)
    fact = pod.facts(session, doc.id)[0]
    pod.reject_document(session, doc, actor="owner", reason="Wrong account")
    with pytest.raises(ValueError):
        pod.confirm_fact(session, fact, actor="owner")
    with pytest.raises(ValueError):
        pod.reject_document(session, doc, actor="owner", reason="again")
    other = next(r for r in pod.requirements(session, loan.id) if r.code == "photo_id")
    pod.waive(session, other, actor="owner", reason="on file from a prior loan")
    with pytest.raises(ValueError):
        pod.waive(session, other, actor="owner", reason="twice")
    pod.upload(session, loan, make_pdf(["Driver licence", "Pat Example " * 5]), filename="id.pdf", actor="owner",
               requirement=other, now=T0)
    assert other.status == "received"


def test_orphaned_encrypted_files_are_removed_after_a_day(session, registry, company):
    import os
    pod = docs_pod(registry)
    loan = completed_file(session, registry, company)
    _, _, doc = upload_statement(session, registry, loan)
    orphan = pod.store.put(b"%PDF-1.4 left behind by a failed commit")
    old = (T0 - timedelta(days=2)).timestamp()
    for key in (orphan.key, doc.blob_key):
        os.utime(pod.store._path(key), (old, old))
    result = sentinel.run_checks(session, registry, now=T0)
    assert not pod.store.exists(orphan.key) and pod.store.exists(doc.blob_key)
    assert result["auto_corrected"] >= 1


def test_web_requests_leave_ai_reading_to_the_worker(session, registry, company):
    reader = Reader({"bank_statement": BANK})
    pod = docs_pod(registry)
    pod._router.providers["sandbox"].responder = reader
    loan = completed_file(session, registry, company)
    _, _, doc = upload_statement(session, registry, loan)
    bus.run_cycle(session, registry, now=T0, in_request=True)
    assert doc.status == "received" and reader.calls == 0
    bus.run_cycle(session, registry, now=T0)
    assert doc.status == "read" and reader.calls == 1
