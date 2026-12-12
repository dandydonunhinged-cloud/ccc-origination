"""Checks that this machine can reach APEX and that every model the AI routes name is there.

    python scripts/apex_check.py                # uses APEX_URL from the environment or .env
    python scripts/apex_check.py --url http://127.0.0.1:11434 --write

It asks APEX (Ollama-compatible) for its version and model list, then sends one short chat to
each model named in the routes, and prints what worked. With --write it saves the result to
local-reports/apex-check.json (no prompts, keys or personal data) so the cloud build can read it.
Exit code 0 when every route has at least one working model.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tmap.kernel.ai import DEFAULT_ROUTES  # noqa: E402
from tmap.kernel.envfile import load_env  # noqa: E402


def main() -> int:
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=os.environ.get("APEX_URL", "http://127.0.0.1:11434"))
    ap.add_argument("--write", action="store_true", help="save local-reports/apex-check.json")
    ap.add_argument("--timeout", type=float, default=90)
    args = ap.parse_args()
    import httpx

    url = args.url.rstrip("/")
    key = os.environ.get("APEX_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    report: dict = {"checked_at": datetime.now(timezone.utc).isoformat(), "url": url,
                    "machine": platform.system(), "version": None, "models_listed": [], "models": {},
                    "routes": {}, "errors": []}
    with httpx.Client(timeout=args.timeout, headers=headers) as c:
        try:
            report["version"] = c.get(f"{url}/api/version").json().get("version")
            report["models_listed"] = sorted(m["name"] for m in c.get(f"{url}/api/tags").json().get("models", []))
        except Exception as exc:
            report["errors"].append(f"cannot reach {url}: {type(exc).__name__}: {exc}")
            return finish(report, args.write, 2)
        wanted = sorted({s["model"] for r in DEFAULT_ROUTES.values() for s in r if s["provider"] == "apex"})
        for model in wanted:
            started = time.monotonic()
            try:
                r = c.post(f"{url}/api/chat", json={"model": model, "stream": False, "options": {"num_predict": 20},
                                                    "messages": [{"role": "user", "content": "Reply with the word ready."}]})
                r.raise_for_status()
                text = (r.json().get("message") or {}).get("content", "")
                report["models"][model] = {"ok": bool(text.strip()), "ms": int((time.monotonic() - started) * 1000)}
            except Exception as exc:
                near = [m for m in report["models_listed"] if m.split(":")[0] == model.split(":")[0]]
                report["models"][model] = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}",
                                           "similar_installed": near}
    for task, steps in DEFAULT_ROUTES.items():
        apex_models = [s["model"] for s in steps if s["provider"] == "apex"]
        report["routes"][task] = {"apex_models": apex_models,
                                  "apex_ok": any(report["models"].get(m, {}).get("ok") for m in apex_models)}
    ok = all(r["apex_ok"] for r in report["routes"].values())
    return finish(report, args.write, 0 if ok else 1)


def finish(report: dict, write: bool, code: int) -> int:
    print(json.dumps(report, indent=2))
    if write:
        out = ROOT / "local-reports" / "apex-check.json"
        out.parent.mkdir(exist_ok=True)
        out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"saved {out}")
    if code == 0:
        print("APEX: every route has a working model.")
    elif code == 1:
        print("APEX: reachable, but some route models did not answer. See 'models' and 'similar_installed'.")
    else:
        print("APEX: not reachable at that address.")
    return code


if __name__ == "__main__":
    sys.exit(main())
