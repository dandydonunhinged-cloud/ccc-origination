# Trusted Mortgage Platform

One loan origination system, lead farming through closing, built as pods.
Build and test only until the licence is active in June 2027: no live consumer traffic before then.

## Layout

- `tmap/kernel/`: records, audit log, event bus, self-checks, weekly review.
- `tmap/pods/`: one folder per pod. Built so far: `capture`, `crm`, `access` (sign-in, admin API and the staff screens at `/admin`),
  `compliance`, `outreach` (sandbox sending only: nothing leaves the system yet),
  `prospecting` (CSV import and a sandbox property-data search), `site` (public pages, calculators and
  lead forms; preview mode until launch).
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
`TMAP_SECRET_KEY` is required for sign-in: it encrypts stored secrets. Generate one with
`python -c "from tmap.kernel.crypto import new_key; print(new_key())"` and keep it out of the repo.
`TMAP_INSECURE_COOKIES=1` allows sign-in over plain http on a local machine only.
`TMAP_ALLOWED_HOSTS` lists the public host names when a proxy rewrites the Host header.

First owner account: `python scripts/create_owner.py --email you@example.com --name "Your Name"`.

## Database changes

The app upgrades its database on start-up from the migrations in `tmap/migrations/versions`,
so data is kept across releases. After changing a model, run
`python -m scripts.new_migration "what changed"`, read the generated file (a renamed column
shows up as a drop plus an add; change it to an alter so the data is kept), and commit it.
`tests/test_migrations.py` fails if a model and the migrations disagree. A database made
before migrations existed is adopted automatically if it matches the first migration; if it
does not, start-up stops and lists the differences instead of guessing.

## On the owner's machine (with APEX)

See `local/README.md`: one install script, an APEX check, and a prompt for a local Claude Code session.

## Rules

Which model builds and reviews what: `docs/model-routing.md`.

See `docs/pods/README.md`. In short: a pod talks to other pods only through declared events,
finds and corrects its own operational faults, escalates what it cannot correct once, and
proposes (never self-applies) upgrades in a weekly review.

## Going live

Open **Readiness** in the staff console (`/admin/readiness`). It lists everything still standing between
this install and taking real business-purpose loans, each with what to do and where:

- **Business items** (any staff member can see them): company postal address, counsel-approved
  business-purpose certification and consent wording, verified investor lenders, outreach template
  approvals, staff second factors, open self-check faults. The company profile form is on the same page
  (owner only).
- **Server settings** (owners and admins only; names, never values): PostgreSQL, a valid encryption key,
  secure cookies, no printed sign-in links, a real AI provider, an https public address and matching
  allowed hosts, private object storage for documents, live email and text.

Set `TMAP_ENV=production` on the live server. The web app and the worker then refuse to start while any
server setting is marked *Must fix*, and say which ones, so an install can never quietly run with test
settings. Development (the default) never blocks.
