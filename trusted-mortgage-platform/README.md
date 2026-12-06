# Trusted Mortgage Platform

One loan origination system, lead farming through closing, built as pods.
Build and test only until the licence is active in June 2027: no live consumer traffic before then.

## Layout

- `tmap/kernel/`: records, audit log, event bus, self-checks, weekly review.
- `tmap/pods/`: one folder per pod. Built so far: `capture`, `crm`.
- `tmap/catalog.py`: every pod, its neighbours, its checks and its target date.
- `docs/pods/`: one plan per pod, generated from the catalog.
- `tests/`: kernel, lead flow and pod-contract tests.

## Run

```
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest
.venv/bin/uvicorn tmap.app:create_app --factory     # web
.venv/bin/python -m tmap.worker                      # event delivery, self-checks, weekly review
.venv/bin/python scripts/render_pod_plans.py         # after editing the catalog
```

`DATABASE_URL` selects the database (SQLite file by default, Postgres in production).

## Rules

See `docs/pods/README.md`. In short: a pod talks to other pods only through declared events,
finds and corrects its own operational faults, escalates what it cannot correct once, and
proposes (never self-applies) upgrades in a weekly review.
