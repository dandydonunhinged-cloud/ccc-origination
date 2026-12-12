# Trusted Mortgage Platform

One loan origination system, lead farming through closing, built as pods.
Build and test only until the licence is active in June 2027: no live consumer traffic before then.

## Layout

- `tmap/kernel/`: records, audit log, event bus, self-checks, weekly review.
- `tmap/pods/`: one folder per pod. Built so far: `capture`, `crm`, `access` (sign-in, admin API and the staff screens at `/admin`),
  `compliance`, `outreach` (sandbox sending unless live messaging is switched on),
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

## Live email and text

Nothing sends for real by default: outreach, portal sign-in links and partner mail all use sandbox senders.
They switch to real senders only when `TMAP_LIVE_MESSAGING=1` **and** every variable for that sender is set
(otherwise that channel stays in the sandbox). Set these in the environment or `.env`; never commit them.

- Email (SMTP, always encrypted: STARTTLS, or SSL on port 465): `TMAP_SMTP_HOST`, `TMAP_SMTP_PORT`
  (default 587), `TMAP_SMTP_USER`, `TMAP_SMTP_PASSWORD`, `TMAP_MAIL_FROM`.
- Text (Twilio): `TMAP_TWILIO_ACCOUNT_SID`, `TMAP_TWILIO_AUTH_TOKEN`, and either `TMAP_SMS_FROM` (E.164, like
  `+12145550100`) or `TMAP_TWILIO_MESSAGING_SERVICE_SID`.
- `TMAP_PUBLIC_URL`: the public https address of this app. Links in mail and the inbound text check use it.
- Inbound texts: point the Twilio number's "A message comes in" webhook (HTTP POST) at
  `{TMAP_PUBLIC_URL}/hooks/twilio/sms`. Requests are accepted only with a valid `X-Twilio-Signature`; STOP
  opts the person out and any other reply opens a task.

Before turning it on:

- Set up SPF, DKIM and DMARC for the sending domain, or mail will land in spam or be rejected.
- Register for Twilio A2P 10DLC (brand and campaign) before sending any US text, or carriers will block it.
- Outreach templates still need a named approver, and the company postal address must be set; live sending
  refuses both until they are.
- A failed send leaves the message queued and it is retried every 30 minutes.

Check a sender with one test message (prints success or the error, never credentials):

```
python scripts/send_test_message.py --email you@example.com
python scripts/send_test_message.py --sms +12145550100
```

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
