"""The nervous system: durable events with per-subscriber retry."""
from __future__ import annotations

import time
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import utcnow
from .models import Delivery, Event
from .pod import ContractError, Pod, Registry

MAX_ATTEMPTS = 5
BACKOFF_SECONDS = (30, 120, 600, 3600)


def emit(session: Session, registry: Registry, pod: Pod, type: str, payload: dict,
         company_id: int | None) -> Event:
    if type not in pod.emits:
        raise ContractError(f"pod {pod.name} is not declared to emit {type}")
    event = Event(company_id=company_id, type=type, source_pod=pod.name, payload=payload)
    session.add(event)
    session.flush()
    for sub in registry.subscribers(type):
        session.add(Delivery(event_id=event.id, pod=sub.name))
    session.flush()
    return event


def dispatch(session: Session, registry: Registry, now: datetime | None = None,
             limit: int = 200, commit: bool = True) -> dict:
    """Deliver due events. A failing handler never blocks other deliveries."""
    now = now or utcnow()
    stats = {"done": 0, "retry": 0, "dead": 0}
    due = session.scalars(
        select(Delivery)
        .where(Delivery.status == "pending", Delivery.next_attempt_at <= now)
        .order_by(Delivery.id)
        .limit(limit)
    ).all()
    for d in due:
        event = session.get(Event, d.event_id)
        started = time.perf_counter()
        try:
            handler = registry.get(d.pod).consumes()[event.type]
            with session.begin_nested():
                handler(session, event)
            d.status, d.processed_at, d.last_error = "done", now, None
            stats["done"] += 1
        except Exception as exc:  # noqa: BLE001 - any handler failure is retried
            d.attempts += 1
            d.last_error = repr(exc)[:1000]
            if d.attempts >= MAX_ATTEMPTS:
                d.status = "dead"
                stats["dead"] += 1
            else:
                d.next_attempt_at = now + timedelta(seconds=BACKOFF_SECONDS[d.attempts - 1])
                stats["retry"] += 1
        d.duration_ms = int((time.perf_counter() - started) * 1000)
    if commit:
        session.commit()
    else:
        session.flush()
    return stats


def run_cycle(session: Session, registry: Registry, now: datetime | None = None, rounds: int = 10,
              in_request: bool = False) -> dict:
    """One full turn: deliver events until none are left, run each pod's scheduled
    work, then deliver what that produced. An event chain settles inside one cycle.

    `in_request=True` is for a web request settling what it just caused: pods marked
    `background_only` (slow external calls such as AI reading) are left to the worker."""
    # With no fixed time, read the clock afresh each round: an event made a moment
    # ago is stamped later than the time this cycle started.
    clock = (lambda: now) if now is not None else utcnow
    total = {"done": 0, "retry": 0, "dead": 0, "ticks": {}}

    def drain():
        for _ in range(rounds):
            stats = dispatch(session, registry, clock())
            for k in ("done", "retry", "dead"):
                total[k] += stats[k]
            if not stats["done"]:
                break

    drain()
    for pod in registry.pods():
        if in_request and pod.background_only:
            continue
        try:
            with session.begin_nested():
                out = pod.tick(session, clock())
        except Exception as exc:  # noqa: BLE001 - one pod's failure must not stop the others
            out = {"error": repr(exc)[:300]}
        if out and any(out.values()):
            total["ticks"][pod.name] = out
    session.commit()
    drain()
    return total
