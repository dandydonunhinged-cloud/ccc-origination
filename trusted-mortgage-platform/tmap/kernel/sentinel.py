"""Self-diagnosis, automatic correction and the weekly optimization review."""
from __future__ import annotations

from datetime import datetime, timedelta
from importlib import metadata
from typing import Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import utcnow
from .models import Delivery, Event, Fault, OptimizationRun, Task
from .pod import Check, CheckResult, Pod, Registry

OPTIMIZE_EVERY = timedelta(days=7)
STALL_AFTER = timedelta(hours=1)


def _open_fault(session: Session, pod: str, check: str) -> Fault | None:
    return session.scalars(
        select(Fault).where(Fault.pod == pod, Fault.check_name == check, Fault.resolved_at.is_(None))
    ).first()


def run_checks(session: Session, registry: Registry, now: datetime | None = None) -> dict:
    """Run every pod's self-checks. Try the pod's remedy; escalate what remains."""
    now = now or utcnow()
    out = {"passed": 0, "auto_corrected": 0, "escalated": 0, "open": 0}
    for pod in registry.pods():
        for check in pod.checks():
            result = _run(check, session, now)
            fault = _open_fault(session, pod.name, check.name)
            if result.ok:
                if fault:
                    fault.resolved_at, fault.resolution = now, "cleared"
                out["passed"] += 1
                continue
            if fault is None:
                fault = Fault(pod=pod.name, check_name=check.name, detail=result.detail,
                              detected_at=now, last_seen_at=now)
                session.add(fault)
            else:
                fault.occurrences += 1
                fault.last_seen_at, fault.detail = now, result.detail
            if check.remedy is not None:
                try:
                    with session.begin_nested():
                        check.remedy(session, now)
                except Exception as exc:  # noqa: BLE001
                    fault.detail = f"{result.detail} | remedy failed: {exc!r}"[:2000]
                if _run(check, session, now).ok:
                    fault.resolved_at, fault.resolution = now, "auto"
                    out["auto_corrected"] += 1
                    continue
            if not fault.escalated:
                fault.escalated = True
                session.add(Task(pod=pod.name, kind="fault", entity="fault",
                                 title=f"[{pod.name}] {check.name}: {fault.detail}"[:300],
                                 due_at=now))
                out["escalated"] += 1
            out["open"] += 1
    session.commit()
    return out


def _run(check: Check, session: Session, now: datetime) -> CheckResult:
    try:
        return check.fn(session, now)
    except Exception as exc:  # noqa: BLE001 - a crashing check is itself a fault
        return CheckResult(False, f"check raised {exc!r}")


def optimization_due(session: Session, pod: str, now: datetime) -> bool:
    last = session.scalar(select(func.max(OptimizationRun.ran_at)).where(OptimizationRun.pod == pod))
    return last is None or now - last >= OPTIMIZE_EVERY


def run_optimization(session: Session, registry: Registry, now: datetime | None = None,
                     latest_versions: Callable[[], dict[str, str]] | None = None,
                     force: bool = False) -> list[OptimizationRun]:
    """Weekly review per pod: last week's numbers, the pod's own findings, and
    out-of-date dependencies. Findings are proposals. Nothing is applied here."""
    now = now or utcnow()
    since = now - OPTIMIZE_EVERY
    runs = []
    for pod in registry.pods():
        if not force and not optimization_due(session, pod.name, now):
            continue
        findings = [_week_metrics(session, pod, since)]
        try:
            findings += pod.optimize(session, now)
        except Exception as exc:  # noqa: BLE001
            findings.append({"kind": "optimize_failed", "detail": repr(exc)})
        if pod.name == "kernel" and latest_versions is not None:
            findings += dependency_findings(latest_versions())
        run = OptimizationRun(pod=pod.name, ran_at=now, findings=findings)
        session.add(run)
        runs.append(run)
    session.commit()
    return runs


def _week_metrics(session: Session, pod: Pod, since: datetime) -> dict:
    rows = session.execute(
        select(Delivery.status, func.count(), func.avg(Delivery.duration_ms))
        .join(Event, Event.id == Delivery.event_id)
        .where(Delivery.pod == pod.name, Event.created_at >= since)
        .group_by(Delivery.status)
    ).all()
    faults = session.execute(
        select(Fault.resolution, func.count())
        .where(Fault.pod == pod.name, Fault.detected_at >= since)
        .group_by(Fault.resolution)
    ).all()
    return {
        "kind": "week_metrics",
        "deliveries": {s: {"count": c, "avg_ms": None if a is None else round(float(a), 1)}
                       for s, c, a in rows},
        "faults": {(r or "open"): c for r, c in faults},
    }


def dependency_findings(latest: dict[str, str]) -> list[dict]:
    out = []
    for name, newest in sorted(latest.items()):
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            continue
        if installed != newest:
            out.append({"kind": "dependency_behind", "package": name,
                        "installed": installed, "latest": newest})
    return out


class KernelPod(Pod):
    name = "kernel"
    emits = frozenset({"system.fault.escalated"})

    def checks(self) -> list[Check]:
        return [
            Check("stalled_deliveries", self._stalled, self._requeue,
                  "Pending deliveries whose retry time passed over an hour ago."),
            Check("dead_letters", self._dead, None,
                  "Deliveries that failed every retry and need a person."),
        ]

    @staticmethod
    def _stalled_q(now):
        return (Delivery.status == "pending") & (Delivery.next_attempt_at <= now - STALL_AFTER)

    def _stalled(self, session, now):
        n = session.scalar(select(func.count()).select_from(Delivery).where(self._stalled_q(now)))
        return CheckResult(n == 0, f"{n} deliveries stalled")

    def _requeue(self, session, now):
        from . import bus

        bus.dispatch(session, self.registry, now, commit=False)

    def _dead(self, session, now):
        n = session.scalar(select(func.count()).select_from(Delivery).where(Delivery.status == "dead"))
        return CheckResult(n == 0, f"{n} deliveries failed every retry")
