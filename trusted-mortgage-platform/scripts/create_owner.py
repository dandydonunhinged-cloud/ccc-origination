"""Creates the first owner account. The password is typed, never passed on the command line.

    python scripts/create_owner.py --email you@example.com --name "Your Name" [--nmls 123456]
"""
from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tmap import bootstrap  # noqa: E402
from tmap.kernel.db import make_engine, make_session_factory  # noqa: E402
from tmap.kernel.envfile import load_env  # noqa: E402

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--nmls", help="personal NMLS number; stored, not shown publicly")
    args = ap.parse_args()
    load_env()
    password = getpass.getpass("Password (12+ characters): ")
    if password != getpass.getpass("Again: "):
        sys.exit("passwords do not match")
    engine = make_engine()
    bootstrap.init_db(engine)
    with make_session_factory(engine)() as s:
        company = bootstrap.ensure_company(s)
        user = bootstrap.build_registry().get("access").create_user(
            s, company.id, email=args.email, full_name=args.name, password=password, nmls_id=args.nmls,
            actor="setup")
        s.commit()
        print(f"created owner {user.email}. Sign in and set up the second factor.")
