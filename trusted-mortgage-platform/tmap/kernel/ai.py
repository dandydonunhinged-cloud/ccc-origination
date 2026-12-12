"""The AI layer: one way for any pod to ask a model for help, routed by task.

Rules decide; AI assists. Nothing a model returns is written to a decision field (eligibility,
price, consent, compliance wording) by this layer: callers get suggestions back and a person or a
rule accepts them.

Routing. Each task kind has an ordered list of (provider, model, effort). The first provider that is
configured and answers wins; a failure falls through to the next. Defaults put APEX first: it is the
company's own router to local and Ollama Cloud models, so routine work costs nothing per call.
Claude is the fallback, and the first choice only where judgment matters most. A company can
override any route with the `ai_routes` setting.

Providers
- apex:    the APEX router's Ollama-compatible API at APEX_URL (e.g. http://apex-host:11434),
           optional APEX_API_KEY sent as a bearer token.
- claude:  the Anthropic API through the official SDK; credentials from the environment.
- sandbox: deterministic answers for tests and offline runs (TMAP_AI_SANDBOX=1).

Every call is logged with task, provider, model, outcome, timing and sizes, never the text itself:
prompts can hold borrower data.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from sqlalchemy import Boolean, ForeignKey, Integer, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import get_setting

DEFAULT_ROUTES: dict[str, list[dict]] = {
    # Pull named facts out of a document's text: high volume, checked by rules afterwards.
    "extract": [{"provider": "apex", "model": "minimax-m3"},
                {"provider": "claude", "model": "claude-haiku-5-5", "effort": "low"}],
    # Sort something into one of a fixed set of labels.
    "classify": [{"provider": "apex", "model": "gpt-oss:20b"},
                 {"provider": "claude", "model": "claude-haiku-5-5", "effort": "low"}],
    # Draft wording a person will edit and approve (emails, conditions, notes).
    "draft": [{"provider": "apex", "model": "minimax-m3"},
              {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "medium"}],
    # A second read of a file before it goes to a lender: judgment matters most here.
    "review": [{"provider": "claude", "model": "claude-opus-5-5", "effort": "high"},
               {"provider": "apex", "model": "kimi-k2.6"}],
    # The weekly self-optimization write-up.
    "optimize": [{"provider": "apex", "model": "kimi-k2.6"},
                 {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "medium"}],
}
TASKS = tuple(DEFAULT_ROUTES)


class AIUnavailable(RuntimeError):
    """No configured provider could answer."""


@dataclass
class AIRequest:
    task: str
    prompt: str
    system: str | None = None
    want_json: bool = False
    max_tokens: int = 4000


@dataclass
class AIResult:
    text: str
    provider: str
    model: str
    attempts: list[dict] = field(default_factory=list)

    def json(self) -> Any:
        """The answer parsed as JSON; a ValueError if the model did not return JSON."""
        text = self.text.strip()
        if text.startswith("```"):
            text = text.strip("`").split("\n", 1)[-1]
        return json.loads(text)


class AICall(Base):
    __tablename__ = "ai_calls"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"), index=True)
    pod: Mapped[str] = mapped_column(String(60))
    task: Mapped[str] = mapped_column(String(20), index=True)
    provider: Mapped[str] = mapped_column(String(20))
    model: Mapped[str] = mapped_column(String(80))
    ok: Mapped[bool] = mapped_column(Boolean)
    error: Mapped[str | None] = mapped_column(String(300))
    ms: Mapped[int] = mapped_column(Integer)
    chars_in: Mapped[int] = mapped_column(Integer)
    chars_out: Mapped[int] = mapped_column(Integer, default=0)
    at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)


# -- providers -------------------------------------------------------------------------------
class Provider:
    name = "base"

    def available(self) -> bool:
        raise NotImplementedError

    def complete(self, req: AIRequest, model: str, effort: str | None) -> str:
        raise NotImplementedError


class ApexProvider(Provider):
    """APEX speaks the Ollama chat API: POST {APEX_URL}/api/chat."""
    name = "apex"

    def __init__(self, base_url: str | None = None, api_key: str | None = None, timeout: float = 120,
                 transport=None):
        self.base_url = (base_url if base_url is not None else os.environ.get("APEX_URL", "")).rstrip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("APEX_API_KEY")
        self.timeout, self.transport = timeout, transport

    def available(self) -> bool:
        return bool(self.base_url)

    def complete(self, req: AIRequest, model: str, effort: str | None) -> str:
        import httpx

        messages = ([{"role": "system", "content": req.system}] if req.system else []) + \
                   [{"role": "user", "content": req.prompt}]
        body: dict[str, Any] = {"model": model, "messages": messages, "stream": False,
                                "options": {"num_predict": req.max_tokens}}
        if req.want_json:
            body["format"] = "json"
        if effort and model.startswith(("gpt-oss", "qwen3", "deepseek", "kimi")):
            body["think"] = effort if model.startswith("gpt-oss") else True
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
            r = client.post(f"{self.base_url}/api/chat", json=body, headers=headers)
            r.raise_for_status()
            text = (r.json().get("message") or {}).get("content", "")
        if not text.strip():
            raise RuntimeError("empty answer")
        return text


class ClaudeProvider(Provider):
    name = "claude"
    FALLBACK_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5")  # these get server-side refusal fallbacks

    def __init__(self, client=None):
        self._client = client

    def available(self) -> bool:
        return self._client is not None or bool(os.environ.get("ANTHROPIC_API_KEY")
                                                or os.environ.get("ANTHROPIC_AUTH_TOKEN"))

    def client(self):
        if self._client is None:
            import anthropic
            self._client = anthropic.Anthropic()
        return self._client

    def complete(self, req: AIRequest, model: str, effort: str | None) -> str:
        kwargs: dict[str, Any] = {"model": model, "max_tokens": req.max_tokens,
                                  "messages": [{"role": "user", "content": req.prompt}]}
        if req.system:
            kwargs["system"] = req.system
        if effort:
            kwargs["output_config"] = {"effort": effort}
        if model in self.FALLBACK_MODELS:
            response = self.client().beta.messages.create(betas=["server-side-fallback-2026-07-01"],
                                                          fallbacks="default", **kwargs)
        else:
            response = self.client().messages.create(**kwargs)
        if response.stop_reason == "refusal":
            raise RuntimeError("the model declined")
        text = "".join(b.text for b in response.content if b.type == "text")
        if not text.strip():
            raise RuntimeError(f"no text (stop reason {response.stop_reason})")
        return text


class SandboxProvider(Provider):
    """Offline stand-in. Answers with `responder(req)` or a fixed marker; never leaves the process."""
    name = "sandbox"

    def __init__(self, responder: Callable[[AIRequest], str] | None = None, enabled: bool | None = None):
        self.responder = responder
        self.enabled = enabled

    def available(self) -> bool:
        return self.enabled if self.enabled is not None else os.environ.get("TMAP_AI_SANDBOX") == "1"

    def complete(self, req: AIRequest, model: str, effort: str | None) -> str:
        if self.responder:
            return self.responder(req)
        return json.dumps({"sandbox": True, "task": req.task}) if req.want_json else f"[sandbox {req.task}]"


# -- router ------------------------------------------------------------------------------------
class AIRouter:
    def __init__(self, providers: list[Provider] | None = None):
        providers = providers if providers is not None else [ApexProvider(), ClaudeProvider(), SandboxProvider()]
        self.providers = {p.name: p for p in providers}

    def routes(self, session: Session | None, company_id: int | None, task: str) -> list[dict]:
        if task not in DEFAULT_ROUTES:
            raise ValueError(f"unknown AI task {task}")
        custom = get_setting(session, company_id, "ai_routes", None) if session is not None and company_id else None
        route = list((custom or {}).get(task) or DEFAULT_ROUTES[task])
        sandbox = self.providers.get("sandbox")
        if sandbox is not None and sandbox.available():
            route.append({"provider": "sandbox", "model": "sandbox"})
        return route

    def ask(self, session: Session | None, req: AIRequest, *, pod: str, company_id: int | None = None) -> AIResult:
        attempts: list[dict] = []
        for step in self.routes(session, company_id, req.task):
            provider = self.providers.get(step["provider"])
            if provider is None or not provider.available():
                attempts.append({**step, "ok": False, "error": "not configured"})
                continue
            started = time.monotonic()
            try:
                text = provider.complete(req, step["model"], step.get("effort"))
                ok, error = True, None
            except Exception as exc:  # any provider failure falls through to the next route
                text, ok, error = "", False, f"{type(exc).__name__}: {str(exc)[:200]}"
            ms = int((time.monotonic() - started) * 1000)
            attempts.append({**step, "ok": ok, "error": error, "ms": ms})
            if session is not None:
                session.add(AICall(company_id=company_id, pod=pod, task=req.task, provider=step["provider"],
                                   model=step["model"], ok=ok, error=error, ms=ms, chars_in=len(req.prompt),
                                   chars_out=len(text), at=utcnow()))
            if ok:
                return AIResult(text=text, provider=step["provider"], model=step["model"], attempts=attempts)
        raise AIUnavailable("no AI provider answered: " +
                            "; ".join(f"{a['provider']}/{a['model']}: {a['error']}" for a in attempts))


def usage_summary(session: Session, since: datetime) -> list[dict]:
    """Calls, failures and average time per task and provider: the weekly review's AI line."""
    out: dict[tuple, dict] = {}
    for c in session.scalars(select(AICall).where(AICall.at >= since)):
        row = out.setdefault((c.task, c.provider, c.model), {"task": c.task, "provider": c.provider,
                                                            "model": c.model, "calls": 0, "failed": 0, "ms": 0})
        row["calls"] += 1
        row["failed"] += 0 if c.ok else 1
        row["ms"] += c.ms
    for row in out.values():
        row["avg_ms"] = row.pop("ms") // max(row["calls"], 1)
    return sorted(out.values(), key=lambda r: (r["task"], r["provider"]))


_default: AIRouter | None = None


def default_router() -> AIRouter:
    """The process-wide router, built from the environment on first use."""
    global _default
    if _default is None:
        _default = AIRouter()
    return _default
