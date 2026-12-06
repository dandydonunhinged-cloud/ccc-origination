from datetime import timedelta

import pytest
from sqlalchemy import select

from tmap.kernel import bus, sentinel
from tmap.kernel.db import Base
from tmap.kernel.models import Delivery, Fault, OptimizationRun, Task
from tmap.kernel.pod import Check, CheckResult, ContractError, Pod, Registry
from tmap.kernel.sentinel import KernelPod

from .conftest import T0


class Source(Pod):
    name = "source"
    emits = frozenset({"thing.happened"})


class Sink(Pod):
    name = "sink"

    def __init__(self, fail_times=0):
        super().__init__()
        self.fail_times, self.seen = fail_times, []

    def consumes(self):
        return {"thing.happened": self.handle}

    def handle(self, session, event):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("boom")
        self.seen.append(event.payload["n"])


def make(*pods):
    reg = Registry()
    for p in pods:
        reg.register(p)
    return reg


def test_pod_cannot_emit_undeclared_event(session):
    src = Source()
    make(src)
    with pytest.raises(ContractError):
        src.emit(session, "other.thing", {}, None)


def test_registry_reports_unwired_consumer():
    assert make(Sink()).validate() == ["sink consumes thing.happened, which no registered pod emits"]
    assert make(Source(), Sink()).validate() == []


def test_event_is_delivered_once(session):
    src, sink = Source(), Sink()
    reg = make(src, sink)
    src.emit(session, "thing.happened", {"n": 1}, None)
    session.commit()
    assert bus.dispatch(session, reg, T0 + timedelta(seconds=1))["done"] == 1
    assert bus.dispatch(session, reg, T0 + timedelta(seconds=2)) == {"done": 0, "retry": 0, "dead": 0}
    assert sink.seen == [1]


def test_failing_handler_retries_with_backoff_then_succeeds(session):
    src, sink = Source(), Sink(fail_times=2)
    reg = make(src, sink)
    src.emit(session, "thing.happened", {"n": 7}, None)
    session.commit()
    now = T0 + timedelta(days=1)
    assert bus.dispatch(session, reg, now)["retry"] == 1
    assert bus.dispatch(session, reg, now)["retry"] == 0, "not due again until the backoff passes"
    assert bus.dispatch(session, reg, now + timedelta(seconds=31))["retry"] == 1
    assert bus.dispatch(session, reg, now + timedelta(hours=1))["done"] == 1
    assert sink.seen == [7]


def test_one_failing_subscriber_does_not_block_another(session):
    src, bad = Source(), Sink(fail_times=99)
    good = Sink()
    good.name = "sink2"
    reg = make(src, bad, good)
    src.emit(session, "thing.happened", {"n": 3}, None)
    session.commit()
    stats = bus.dispatch(session, reg, T0 + timedelta(days=1))
    assert stats["done"] == 1 and stats["retry"] == 1
    assert good.seen == [3]


def test_handler_gives_up_after_max_attempts_and_fault_is_escalated_once(session):
    src, sink, kernel = Source(), Sink(fail_times=99), KernelPod()
    reg = make(kernel, src, sink)
    src.emit(session, "thing.happened", {"n": 1}, None)
    session.commit()
    now = T0 + timedelta(days=1)
    for i in range(bus.MAX_ATTEMPTS):
        bus.dispatch(session, reg, now + timedelta(hours=2 * i))
    assert session.scalars(select(Delivery)).one().status == "dead"
    later = now + timedelta(days=1)
    assert sentinel.run_checks(session, reg, later)["escalated"] == 1
    assert sentinel.run_checks(session, reg, later)["escalated"] == 0, "escalate once, not every run"
    assert len(session.scalars(select(Task).where(Task.kind == "fault")).all()) == 1


def test_stalled_delivery_is_corrected_automatically(session):
    src, sink, kernel = Source(), Sink(), KernelPod()
    reg = make(kernel, src, sink)
    src.emit(session, "thing.happened", {"n": 5}, None)
    session.commit()
    much_later = T0 + timedelta(days=2)  # nothing dispatched it: the worker was down
    out = sentinel.run_checks(session, reg, much_later)
    assert out["auto_corrected"] == 1 and out["escalated"] == 0
    assert sink.seen == [5]
    fault = session.scalars(select(Fault)).one()
    assert fault.resolution == "auto" and fault.resolved_at is not None


def test_fault_clears_when_check_passes_again(session):
    state = {"ok": False}

    class Flaky(Pod):
        name = "flaky"

        def checks(self):
            return [Check("thing", lambda s, now: CheckResult(state["ok"], "broken"))]

    reg = make(Flaky())
    assert sentinel.run_checks(session, reg, T0)["escalated"] == 1
    state["ok"] = True
    sentinel.run_checks(session, reg, T0 + timedelta(minutes=5))
    assert session.scalars(select(Fault)).one().resolution == "cleared"


def test_check_that_raises_is_reported_as_a_fault(session):
    class Broken(Pod):
        name = "broken"

        def checks(self):
            return [Check("explodes", lambda s, now: 1 / 0)]

    assert sentinel.run_checks(session, make(Broken()), T0)["escalated"] == 1
    assert "ZeroDivisionError" in session.scalars(select(Fault)).one().detail


def test_weekly_review_runs_once_per_week_and_reports_dependencies(session):
    reg = make(KernelPod(), Source())
    latest = lambda: {"sqlalchemy": "999.0", "not-installed-pkg": "1.0"}  # noqa: E731
    assert len(sentinel.run_optimization(session, reg, T0, latest)) == 2
    assert sentinel.run_optimization(session, reg, T0 + timedelta(days=6), latest) == []
    assert len(sentinel.run_optimization(session, reg, T0 + timedelta(days=7), latest)) == 2
    first = session.scalars(select(OptimizationRun).where(OptimizationRun.pod == "kernel")).first()
    behind = [f for f in first.findings if f["kind"] == "dependency_behind"]
    assert [f["package"] for f in behind] == ["sqlalchemy"]


def test_naive_datetime_is_refused(session):
    from datetime import datetime

    session.add(Task(pod="x", kind="k", title="t", due_at=datetime(2026, 1, 1)))
    with pytest.raises(Exception, match="naive"):
        session.flush()


def test_all_tables_are_created(factory):
    assert {"events", "deliveries", "faults", "audit_log", "crm_leads", "capture_submissions"} <= set(
        Base.metadata.tables)
