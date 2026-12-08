from datetime import timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import bus, sentinel
from tmap.kernel.models import Event
from tmap.pods.capture.pod import LeadIn
from tmap.pods.prospecting import pod as prospecting_pod
from tmap.pods.prospecting.pod import Prospect, ProspectList, score

from .conftest import T0

LATER = T0 + timedelta(hours=1)

CSV = """Owner Name,Owner Email,Mobile,Mailing Address,Property Address,Property City,State,Est. Value,Equity,Years Owned,Units
Ann Absentee,ANN@Example.com,(214) 555-0101,PO Box 9,12 Oak Ln,Dallas,TX,"$400,000",55,9,4
Bob Local,,214.555.0102,5 Elm St,5 Elm St,Dallas,tx,"$300,000",25,2,1
Ann Again,ann@example.com,,PO Box 9,12 Oak Ln,Dallas,TX,"$400,000",55,9,4
Cy NoContact,,,,77 Pine St,Plano,TX,"$250,000",,,
,,,,,,,,,,
"""


@pytest.fixture
def pod(registry):
    return registry.get("prospecting")


def prospects(session, list_id=None):
    q = select(Prospect).order_by(Prospect.id)
    if list_id:
        q = q.where(Prospect.list_id == list_id)
    return session.scalars(q).all()


def identified(session):
    return session.scalars(select(Event).where(Event.type == "prospect.identified").order_by(Event.id)).all()


def make_contact(session, registry, company, email="pat@example.com", phone="214-555-0199"):
    registry.get("capture").submit(session, company.id, LeadIn(
        full_name="Pat Example", email=email, phone=phone, state="TX", segment="investor",
        consent_email=True, consent_sms=True), now=T0)
    session.commit()
    bus.run_cycle(session, registry, T0)


def test_csv_import_maps_aliases_and_normalises(session, company, pod):
    lst = pod.import_csv(session, company.id, "Dallas owners", "investor", CSV, None, T0)
    assert (lst.status, lst.rows_total, lst.rows_done) == ("ready", 5, 5)
    ann, bob, cy = prospects(session)
    assert ann.email == "ann@example.com" and ann.phone == "+12145550101"
    assert bob.email is None and bob.phone == "+12145550102" and bob.property_state == "TX"
    assert ann.facts["est_value"] == 400000 and ann.facts["equity_pct"] == 55 and ann.facts["units"] == 4
    assert ann.facts["absentee"] is True and bob.facts["absentee"] is False  # mailing vs property address
    assert cy.dedupe_key.startswith("n:cynocontact|")  # name + property address when nothing else
    assert (lst.rows_skipped, lst.rows_invalid) == (1, 1)  # repeat of Ann; blank row


def test_explicit_mapping_overrides_headers(session, company, pod):
    text = "Who,Mail\nZed Zee,zed@example.com\n"
    lst = pod.import_csv(session, company.id, "x", "consumer", text, {"Who": "full_name", "Mail": "email"}, T0)
    assert prospects(session, lst.id)[0].email == "zed@example.com"


def test_repeats_inside_one_file_are_skipped_not_stored(session, company, pod):
    lst = pod.import_csv(session, company.id, "d", "investor", CSV, None, T0)
    assert lst.rows_skipped == 1 and len(prospects(session)) == 3
    again = pod.import_csv(session, company.id, "d2", "investor", CSV, None, T0)  # another list: fine
    assert len(prospects(session, again.id)) == 3


def test_prospect_matching_a_crm_contact_is_a_duplicate(session, registry, company, pod):
    make_contact(session, registry, company)
    text = "Name,Email\nPat E,PAT@example.com\nNew Person,new@example.com\n"
    lst = pod.import_csv(session, company.id, "dup", "investor", text, None, T0)
    pat, new = prospects(session, lst.id)
    assert pat.status == "duplicate" and pat.duplicate_of_contact_id is not None
    assert new.status == "new" and new.duplicate_of_contact_id is None
    # the same person found by phone alone
    lst2 = pod.import_csv(session, company.id, "dup2", "investor", "Name,Phone\nP,214-555-0199\n", None, T0)
    assert prospects(session, lst2.id)[0].status == "duplicate"


def test_suppressed_address_at_import(session, registry, company, pod):
    registry.get("compliance").suppress(session, company.id, ["ann@example.com", "+12145550102"],
                                        reason="opt_out", source="test", now=T0)
    session.commit()
    pod.import_csv(session, company.id, "d", "investor", CSV, None, T0)
    ann, bob, cy = prospects(session)
    assert (ann.status, bob.status, cy.status) == ("suppressed", "suppressed", "new")
    assert [e.payload["prospect_id"] for e in identified(session)] == [cy.id]


def test_suppression_beats_duplicate_when_the_contact_opted_out(session, registry, company, pod):
    make_contact(session, registry, company)
    card = registry.get("crm").find_contact(session, company.id, "pat@example.com")
    registry.get("compliance").suppress(session, company.id, ["+12145550199"], reason="opt_out", source="t",
                                        contact_id=card["id"], now=T0)
    lst = pod.import_csv(session, company.id, "x", "investor", "Name,Email\nP,pat@example.com\n", None, T0)
    p = prospects(session, lst.id)[0]
    assert p.status == "suppressed" and p.duplicate_of_contact_id == card["id"]


def test_later_suppression_event_marks_matching_prospects(session, registry, company, pod):
    pod.import_csv(session, company.id, "d", "investor", CSV, None, T0)
    registry.get("compliance").suppress(session, company.id, ["ANN@example.com".lower(), "+12145550102"],
                                        reason="opt_out", source="test", now=LATER)
    session.commit()
    bus.run_cycle(session, registry, LATER)
    ann, bob, cy = prospects(session)
    assert (ann.status, bob.status, cy.status) == ("suppressed", "suppressed", "new")


def test_suppression_by_contact_id_reaches_a_duplicate_prospect(session, registry, company, pod):
    make_contact(session, registry, company)
    lst = pod.import_csv(session, company.id, "x", "investor", "Name,Email\nP,pat@example.com\n", None, T0)
    card = registry.get("crm").find_contact(session, company.id, "pat@example.com")
    registry.get("compliance").suppress(session, company.id, ["pat@example.com"], reason="opt_out",
                                        source="t", contact_id=card["id"], now=LATER)
    session.commit()
    bus.run_cycle(session, registry, LATER)
    assert prospects(session, lst.id)[0].status == "suppressed"


def test_event_only_for_new_prospects(session, registry, company, pod):
    make_contact(session, registry, company)
    registry.get("compliance").suppress(session, company.id, ["sup@example.com"], reason="opt_out",
                                        source="t", now=T0)
    text = "Name,Email,Units,Absentee\nPat,pat@example.com,1,y\nSup,sup@example.com,1,y\nOk,ok@example.com,3,y\n"
    lst = pod.import_csv(session, company.id, "e", "investor", text, None, T0)
    events = identified(session)
    assert len(events) == 1
    ok = prospects(session, lst.id)[2]
    assert events[0].payload == {"prospect_id": ok.id, "list_id": lst.id, "segment": "investor",
                                 "score": ok.score}
    assert ok.score == 50  # absentee 25 + multi-unit 25


@pytest.mark.parametrize("segment,facts,expected", [
    ("investor", {"absentee": True, "equity_pct": 40, "years_owned": 7, "units": 2}, 100),
    ("investor", {"absentee": True, "equity_pct": 39.9}, 25),
    ("investor", {"owner_occupied": True, "years_owned": 6}, 0),
    ("commercial", {"units": 5}, 50),
    ("commercial", {"property_type": "Retail strip", "units": 1}, 50),
    ("commercial", {"units": 8, "property_type": "office"}, 100),
    ("commercial", {"units": 4, "property_type": "single family"}, 0),
    ("consumer", {"owner_occupied": True, "equity_pct": 20}, 70),
    ("consumer", {"owner_occupied": True, "equity_pct": 19}, 0),
    ("consumer", {"owner_occupied": False, "equity_pct": 60}, 0),
])
def test_scoring_per_segment(segment, facts, expected):
    total, detail = score(segment, facts)
    assert total == expected == detail["total"] and sum(detail["matched"].values()) == expected


def test_interrupted_import_resumes_from_the_last_row(session, registry, company, pod, monkeypatch):
    monkeypatch.setattr(prospecting_pod, "BATCH_SIZE", 2)
    text = "Name,Email\n" + "".join(f"P{i},p{i}@example.com\n" for i in range(5))
    real = pod._add_row
    calls = []

    def flaky(session, lst, r, now):
        calls.append(r["email"])
        if r["email"] == "p3@example.com" and len(calls) < 99 and not getattr(flaky, "healed", False):
            raise RuntimeError("database went away")
        return real(session, lst, r, now)

    monkeypatch.setattr(pod, "_add_row", flaky)
    lst = pod.import_csv(session, company.id, "big", "investor", text, None, T0)
    assert (lst.status, lst.rows_done, lst.attempts) == ("importing", 2, 1)
    assert "database went away" in lst.last_error and len(prospects(session)) == 2

    flaky.healed = True
    assert sentinel.run_checks(session, registry, T0 + timedelta(minutes=5))  # not yet stalled: nothing runs
    assert session.get(ProspectList, lst.id).status == "importing"
    sentinel.run_checks(session, registry, T0 + timedelta(minutes=20))
    lst = session.get(ProspectList, lst.id)
    assert (lst.status, lst.rows_done) == ("ready", 5)
    assert [p.email for p in prospects(session)] == [f"p{i}@example.com" for i in range(5)]  # none repeated
    assert len(identified(session)) == 5


def test_stalled_import_found_by_the_check_resumes_with_stored_csv(session, registry, company, pod):
    text = "Name,Email\n" + "".join(f"P{i},p{i}@example.com\n" for i in range(4))
    lst = pod.import_csv(session, company.id, "half", "investor", text, None, T0)
    # simulate a crash after two rows: rewind the progress and the data it produced
    for p in prospects(session)[2:]:
        session.delete(p)
    for e in identified(session)[2:]:
        session.delete(e)
    lst.status, lst.rows_done = "importing", 2
    session.commit()
    check = {c.name: c for c in pod.checks()}["imports_stopped"]
    assert check.fn(session, T0 + timedelta(minutes=5)).ok
    assert not check.fn(session, T0 + timedelta(minutes=16)).ok
    sentinel.run_checks(session, registry, T0 + timedelta(minutes=16))
    lst = session.get(ProspectList, lst.id)
    assert (lst.status, lst.rows_done, len(prospects(session))) == ("ready", 4, 4)


def test_new_prospect_that_becomes_a_contact_is_merged_by_the_check(session, registry, company, pod):
    lst = pod.import_csv(session, company.id, "x", "investor", "Name,Email\nPat,pat@example.com\n", None, T0)
    assert prospects(session)[0].status == "new"
    check = {c.name: c for c in pod.checks()}["prospects_duplicating_contacts"]
    assert check.fn(session, T0).ok
    make_contact(session, registry, company)  # the person later submits a lead form
    assert not check.fn(session, LATER).ok
    sentinel.run_checks(session, registry, LATER)
    p = prospects(session, lst.id)[0]
    assert p.status == "duplicate" and p.duplicate_of_contact_id is not None
    assert check.fn(session, LATER).ok


def test_saved_search_through_the_sandbox_connector(session, company, pod):
    lst = pod.run_saved_search(session, company.id, "TX investors", "investor",
                               {"state": "TX", "limit": 12}, T0)
    assert lst.source == "connector:sandbox" and lst.filters == {"state": "TX", "limit": 12}
    assert (lst.status, lst.rows_total) == ("ready", 12)
    rows = prospects(session, lst.id)
    assert len(rows) == 12 and all(p.phone.startswith("+1214") for p in rows)
    again = pod.connector.search({"state": "TX", "limit": 12})
    assert again == pod.connector.search({"state": "TX", "limit": 12})  # deterministic
    assert any(p.score > 0 for p in rows)


def test_weekly_findings_by_list_and_freshness(session, registry, company, pod):
    make_contact(session, registry, company)
    registry.get("compliance").suppress(session, company.id, ["sup@example.com"], reason="opt_out",
                                        source="t", now=T0)
    old = pod.import_csv(session, company.id, "old", "investor",
                         "Name,Email\nPat,pat@example.com\nSup,sup@example.com\nNew,n@example.com\n", None,
                         T0 - timedelta(days=100))
    pod.import_csv(session, company.id, "fresh", "consumer", "Name,Email\nA,a@example.com\n", None, T0)
    findings = pod.optimize(session, T0)
    by_list = next(f for f in findings if f["kind"] == "prospects_by_list")["rows"]
    assert by_list[0] == {"list_id": old.id, "list": "old", "total": 3, "new": 1, "duplicate": 1, "suppressed": 1}
    assert by_list[1]["new"] == 1
    fresh = next(f for f in findings if f["kind"] == "data_source_freshness")["rows"]
    assert [r["age_days"] for r in fresh] == [100, 0]
    proposals = [f for f in findings if f["kind"] == "proposal"]
    assert len(proposals) == 1 and "old" in proposals[0]["detail"]


def test_a_prospect_is_never_messaged_on_its_own(session, registry, company):
    """Property lists carry no consent. Identifying someone must not start any outreach."""
    from tmap.pods.outreach.pod import Enrolment, Message

    pod = registry.get("prospecting")
    pod.run_saved_search(session, company.id, "Dallas absentee", "investor", {"limit": 5}, now=T0)
    bus.run_cycle(session, registry, T0 + timedelta(days=5))
    assert session.scalars(select(Message)).all() == []
    assert session.scalars(select(Enrolment)).all() == []
