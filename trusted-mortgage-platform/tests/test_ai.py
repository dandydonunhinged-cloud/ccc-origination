import json
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from tmap.kernel.ai import (AICall, AIRequest, AIRouter, AIUnavailable, ApexProvider, ClaudeProvider,
                            SandboxProvider, usage_summary)
from tmap.kernel.models import set_setting

from .conftest import T0


def apex(handler, url="http://apex.local:11434", key=None):
    return ApexProvider(base_url=url, api_key=key, transport=httpx.MockTransport(handler))


class FakeClaude:
    def __init__(self, text="claude answer", stop="end_turn"):
        self.calls = []
        reply = SimpleNamespace(stop_reason=stop, content=[SimpleNamespace(type="text", text=text)])

        def create(**kw):
            self.calls.append(kw)
            return reply
        self.messages = SimpleNamespace(create=create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=create))


def test_apex_answers_first_and_the_call_is_logged_without_content(session, company):
    seen = {}

    def handler(request):
        seen["body"], seen["auth"] = json.loads(request.content), request.headers.get("authorization")
        assert request.url.path == "/api/chat"
        return httpx.Response(200, json={"message": {"role": "assistant", "content": '{"rent": 2100}'}})

    router = AIRouter([apex(handler, key="k"), ClaudeProvider(FakeClaude())])
    out = router.ask(session, AIRequest(task="extract", prompt="Lease for Pat Example, SSN 123-45-6789",
                                        system="Return JSON", want_json=True), pod="documents", company_id=company.id)
    assert (out.provider, out.model, out.json()) == ("apex", "minimax-m3", {"rent": 2100})
    assert seen["body"]["format"] == "json" and seen["body"]["messages"][0]["role"] == "system"
    assert seen["auth"] == "Bearer k"
    call = session.scalars(select(AICall)).one()
    assert call.ok and call.provider == "apex" and call.chars_in > 0
    assert "123-45-6789" not in str([getattr(call, c.name) for c in AICall.__table__.columns])


def test_apex_failure_falls_through_to_claude(session, company):
    claude = FakeClaude("drafted")
    router = AIRouter([apex(lambda r: httpx.Response(503)), ClaudeProvider(claude)])
    out = router.ask(session, AIRequest(task="draft", prompt="Write a check-in note"), pod="outreach",
                     company_id=company.id)
    assert (out.provider, out.text) == ("claude", "drafted")
    assert claude.calls[0]["model"] == "claude-sonnet-5-5" and claude.calls[0]["fallbacks"] == "default"
    assert claude.calls[0]["output_config"] == {"effort": "medium"}
    assert [a["ok"] for a in out.attempts] == [False, True]
    assert [c.ok for c in session.scalars(select(AICall).order_by(AICall.id))] == [False, True]


def test_haiku_routes_use_the_plain_endpoint_and_refusals_fall_through(session, company):
    claude = FakeClaude(stop="refusal")
    router = AIRouter([ApexProvider(base_url=""), ClaudeProvider(claude), SandboxProvider(enabled=True)])
    out = router.ask(session, AIRequest(task="classify", prompt="x"), pod="t", company_id=company.id)
    assert out.provider == "sandbox" and "fallbacks" not in claude.calls[0]
    assert out.attempts[0]["error"] == "not configured"


def test_company_routes_override_defaults(session, company):
    set_setting(session, company.id, "ai_routes", {"review": [{"provider": "apex", "model": "deepseek-v4-pro"}]},
                actor="owner")
    used = {}

    def handler(request):
        used["model"] = json.loads(request.content)["model"]
        return httpx.Response(200, json={"message": {"content": "ok"}})

    AIRouter([apex(handler)]).ask(session, AIRequest(task="review", prompt="x"), pod="t", company_id=company.id)
    assert used["model"] == "deepseek-v4-pro"


def test_nothing_configured_is_a_clear_error(session, company):
    router = AIRouter([ApexProvider(base_url=""), ClaudeProvider(), SandboxProvider(enabled=False)])
    with pytest.raises(AIUnavailable, match="not configured"):
        router.ask(session, AIRequest(task="extract", prompt="x"), pod="t", company_id=company.id)
    with pytest.raises(ValueError):
        router.ask(session, AIRequest(task="decide_eligibility", prompt="x"), pod="t", company_id=company.id)


def test_usage_summary(session, company):
    router = AIRouter([SandboxProvider(enabled=True)])
    for _ in range(2):
        router.ask(session, AIRequest(task="extract", prompt="x"), pod="t", company_id=company.id)
    [row] = [r for r in usage_summary(session, T0) if r["provider"] == "sandbox"]
    assert row["calls"] == 2 and row["failed"] == 0


def test_env_file_fills_only_missing_values(tmp_path, monkeypatch):
    from tmap.kernel.envfile import load_env
    f = tmp_path / ".env"
    f.write_text("# comment\nAPEX_URL=http://127.0.0.1:11434\nTMAP_TEST_KEEP='new'\nnot a line\n")
    monkeypatch.delenv("APEX_URL", raising=False)
    monkeypatch.setenv("TMAP_TEST_KEEP", "old")
    assert load_env(f) == ["APEX_URL"]
    import os
    assert os.environ["APEX_URL"] == "http://127.0.0.1:11434" and os.environ["TMAP_TEST_KEEP"] == "old"
    monkeypatch.delenv("APEX_URL")
