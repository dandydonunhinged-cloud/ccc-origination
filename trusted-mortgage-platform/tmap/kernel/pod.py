"""The contract every pod implements, and the registry that wires pods together."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from sqlalchemy.orm import Session


class ContractError(Exception):
    """A pod did something its declared contract does not allow."""


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    detail: str = ""


@dataclass(frozen=True)
class Check:
    """A self-check. `remedy`, when given, is the pod's automatic correction."""

    name: str
    fn: Callable[[Session, datetime], CheckResult]
    remedy: Callable[[Session, datetime], None] | None = None
    description: str = ""


class Pod:
    name: str = ""
    version: str = "0.1.0"
    emits: frozenset[str] = frozenset()
    # True when tick() makes slow external calls (AI, vendors): web requests leave it to the worker.
    background_only: bool = False

    def __init__(self) -> None:
        self.registry: Registry | None = None

    def consumes(self) -> dict[str, Callable]:
        """Event type -> handler(session, event)."""
        return {}

    def checks(self) -> list[Check]:
        return []

    def tick(self, session: Session, now: datetime) -> dict:
        """Scheduled work, called by the worker every few seconds. Returns counts."""
        return {}

    def optimize(self, session: Session, now: datetime) -> list[dict]:
        """Weekly review. Returns findings; never changes behaviour by itself."""
        return []

    def emit(self, session: Session, type: str, payload: dict, company_id: int | None):
        from . import bus

        if self.registry is None:
            raise ContractError(f"pod {self.name} is not registered")
        return bus.emit(session, self.registry, self, type, payload, company_id)


class Registry:
    def __init__(self) -> None:
        self._pods: dict[str, Pod] = {}

    def register(self, pod: Pod) -> Pod:
        if not pod.name:
            raise ContractError("pod has no name")
        if pod.name in self._pods:
            raise ContractError(f"pod {pod.name} registered twice")
        pod.registry = self
        self._pods[pod.name] = pod
        return pod

    def get(self, name: str) -> Pod:
        return self._pods[name]

    def pods(self) -> list[Pod]:
        return list(self._pods.values())

    def subscribers(self, type: str) -> list[Pod]:
        return [p for p in self._pods.values() if type in p.consumes()]

    def validate(self) -> list[str]:
        """Every event a pod consumes must be emitted by some registered pod."""
        emitted = {t for p in self._pods.values() for t in p.emits}
        return [
            f"{p.name} consumes {t}, which no registered pod emits"
            for p in self._pods.values()
            for t in p.consumes()
            if t not in emitted
        ]
