"""Imports the lender data carried over from the old systems, as unverified rows.

    DATABASE_URL=sqlite:///./tmap.db python scripts/import_lenders.py \\
        [--wholesale PATH] [--matrix PATH] [--company-slug tmat] [--actor NAME]

Safe to run again: nothing already imported is duplicated. Nothing imported is usable until a
person verifies it.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tmap import bootstrap  # noqa: E402
from tmap.kernel.db import make_engine, make_session_factory  # noqa: E402
from tmap.pods.lenders.carryover import import_carryover  # noqa: E402

WHOLESALE = "/home/user/dandydonunhinged-cloud/mortgage-deals/wholesale_lenders_master.json"
MATRIX = "/home/user/clickclickclose-api/LENDER_ROUTING_MATRIX.json"

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--wholesale", default=WHOLESALE)
    ap.add_argument("--matrix", default=MATRIX)
    ap.add_argument("--company-slug", default=bootstrap.DEFAULT_COMPANY[0])
    ap.add_argument("--actor", default="import_lenders")
    args = ap.parse_args()
    for p in (args.wholesale, args.matrix):
        if not Path(p).is_file():
            sys.exit(f"file not found: {p}")
    engine = make_engine()  # DATABASE_URL from the environment
    bootstrap.init_db(engine)
    with make_session_factory(engine)() as s:
        company = bootstrap.ensure_company(s) if args.company_slug == bootstrap.DEFAULT_COMPANY[0] else None
        if company is None:
            from sqlalchemy import select
            from tmap.kernel.models import Company
            company = s.scalars(select(Company).where(Company.slug == args.company_slug)).one_or_none()
            if company is None:
                sys.exit(f"no company with slug {args.company_slug}")
        counts = import_carryover(s, bootstrap.build_registry(), company.id, args.wholesale, args.matrix, args.actor)
        s.commit()
    print(json.dumps(counts, indent=2))
