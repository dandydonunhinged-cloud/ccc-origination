"""Reads a local `.env` file (KEY=value lines) into the environment without overriding anything
already set. Used on a developer's own machine; production sets real environment variables."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def load_env(path: str | os.PathLike | None = None) -> list[str]:
    p = Path(path) if path else ROOT / ".env"
    loaded = []
    if not p.is_file():
        return loaded
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded
