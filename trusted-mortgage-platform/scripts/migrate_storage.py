"""Copy borrower documents from the local storage directory to the configured S3 store.

    TMAP_S3_...=... python scripts/migrate_storage.py [--dry-run] [--from DIR]

Files are copied exactly as stored (already encrypted: the file keys live in the database, so nothing
is decrypted here). Each copy is checked with a HEAD request and its size. Objects already in the
bucket are skipped, so the script can be re-run safely. Prints counts only. Exit 0 when every file
is in the bucket, 1 otherwise.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tmap.kernel import storage  # noqa: E402
from tmap.kernel.envfile import load_env  # noqa: E402


def migrate(local: storage.LocalStore, remote, dry_run: bool = False) -> dict[str, int]:
    counts = {"found": 0, "copied": 0, "skipped": 0, "failed": 0}
    for key, _ in sorted(local.stored()):
        counts["found"] += 1
        try:
            sealed = local._read(key)
            if remote.size(key) is not None:
                counts["skipped"] += 1
                continue
            if dry_run:
                counts["copied"] += 1
                continue
            remote._write(key, sealed)
            if remote.size(key) != len(sealed):
                raise RuntimeError("size mismatch after upload")
            counts["copied"] += 1
        except Exception:  # counts only: never print names or error text that could name a file
            counts["failed"] += 1
    return counts


def main() -> int:
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="count what would be copied, change nothing")
    ap.add_argument("--from", dest="src", default=None, help="local directory (default TMAP_STORAGE_DIR)")
    args = ap.parse_args()
    try:
        from tmap.kernel.s3store import S3Store
        remote = S3Store.from_env()
    except storage.StorageConfigError as exc:
        print(f"ERROR: {exc}")
        return 1
    counts = migrate(storage.LocalStore(args.src), remote, args.dry_run)
    label = "would copy" if args.dry_run else "copied"
    print(f"found {counts['found']}, {label} {counts['copied']}, already there {counts['skipped']}, "
          f"failed {counts['failed']}")
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
