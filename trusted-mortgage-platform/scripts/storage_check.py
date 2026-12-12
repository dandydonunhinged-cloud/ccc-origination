"""Check that the configured document store works: put a random blob, read it back, delete it.

    python scripts/storage_check.py

Uses TMAP_STORAGE and the TMAP_S3_* settings (from the environment or .env). Prints OK or the error.
"""
from __future__ import annotations

import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tmap.kernel import crypto, storage  # noqa: E402
from tmap.kernel.envfile import load_env  # noqa: E402


def check(store: storage.Store) -> None:
    blob = secrets.token_bytes(64)
    stored = store.put(blob)
    try:
        if store.get(stored.key, stored.wrapped_key, stored.sha256) != blob:
            raise RuntimeError("read back different bytes")
        if not store.exists(stored.key):
            raise RuntimeError("stored object not found")
    finally:
        store.delete(stored.key)
    if store.exists(stored.key):
        raise RuntimeError("object still present after delete")


def main() -> int:
    load_env()
    try:
        import os
        if not os.environ.get("TMAP_SECRET_KEY"):
            os.environ["TMAP_SECRET_KEY"] = crypto.new_key()  # throwaway key just for this check
        store = storage.make_store()
        check(store)
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}")
        return 1
    print(f"OK ({type(store).__name__})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
