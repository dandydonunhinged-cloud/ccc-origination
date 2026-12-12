# Running the platform on the owner's machine, with APEX

The cloud build cannot reach APEX, because APEX runs on the owner's computer. This folder lets the computer
install and run the platform itself, check APEX, and send the result back to the cloud build.

## For the owner

Open Claude Code on the computer where APEX runs, in any folder, and paste the prompt from the next section.
Or run these steps yourself:

```powershell
git clone https://github.com/dandydonunhinged-cloud/ccc-origination.git   # skip if already cloned
cd ccc-origination
git fetch origin claude/keen-babbage-j09qge
git checkout claude/keen-babbage-j09qge
cd trusted-mortgage-platform
powershell -ExecutionPolicy Bypass -File local\install.ps1
.venv\Scripts\python.exe scripts\create_owner.py --email you@example.com --name "Your Name"
powershell -ExecutionPolicy Bypass -File local\start.ps1        # then open http://127.0.0.1:8000/admin
```

On macOS, Linux or WSL, run `bash local/install.sh` instead.

## Prompt for the local Claude Code session

> You are on the owner's own computer, where the APEX router and Ollama run. Set up the Trusted Mortgage
> Platform here and connect it to APEX. Work in the `ccc-origination` repository on branch
> `claude/keen-babbage-j09qge` (clone it from github.com/dandydonunhinged-cloud/ccc-origination if it is
> not on this machine, otherwise fetch and check out that branch). Then:
>
> 1. In `trusted-mortgage-platform`, run `powershell -ExecutionPolicy Bypass -File local\install.ps1`
>    (`bash local/install.sh` if this is not Windows). Fix anything that stops it, such as a missing Python
>    3.12+. Do not change application code to make tests pass. If a test fails, stop and report it.
> 2. Find out how APEX is served on this machine. Read `apex_backend.py` and `apex_router.py`, wherever
>    they live, to learn the host, the port, and whether APEX accepts Ollama's `POST /api/chat`
>    (`{"model", "messages", "stream": false}` returning `{"message": {"content"}}`).
>    - If APEX accepts that request, set `APEX_URL` in `trusted-mortgage-platform\.env` to APEX's own
>      address, so calls go through APEX's routing.
>    - If APEX does not accept it, keep `APEX_URL` pointing at Ollama (`http://127.0.0.1:11434`). Then write
>      down APEX's real request and response shape for `/api/llm/route` in
>      `local-reports\apex-interface.md`: method, path, port, a sample request and a sample response, with
>      no keys or personal data.
> 3. Run `.venv\Scripts\python.exe scripts\apex_check.py --write`. If some route models are missing,
>    look at `similar_installed` in the output and say which installed models should replace them. Do not
>    pull large models without asking the owner.
> 4. Commit only `trusted-mortgage-platform/local-reports/apex-check.json` and
>    `local-reports/apex-interface.md` (if written), and push to `claude/keen-babbage-j09qge`. Never commit
>    `.env`, the database file, keys or logs. If the push is rejected, run
>    `git pull --no-rebase origin claude/keen-babbage-j09qge` and push again.
> 5. Report back in plain words: whether install and tests passed, where APEX answers, which models
>    worked, and anything the owner has to decide.

## What the scripts do

| Step | install.ps1 / install.sh |
|---|---|
| Python | Finds Python 3.12 or newer, or stops and says to install it |
| Packages | Creates `.venv` and installs the platform with its test tools |
| Settings | Writes `.env` with a new encryption key, a local SQLite database, plain-http sign-in for this machine only, and `APEX_URL` if Ollama/APEX answers on port 11434. Existing values are never overwritten |
| Tests | Runs the full test suite and stops if anything fails |
| APEX | Runs `scripts/apex_check.py --write`, which saves `local-reports/apex-check.json` |

`start.ps1` starts the background worker and the web app together. Ctrl+C stops both.

## Changing which APEX model a task uses

The defaults are in `tmap/kernel/ai.py` (`DEFAULT_ROUTES`). To change them for the company without touching
code, store an `ai_routes` setting. For example, to use `gpt-oss:120b` for classification:

```json
{"classify": [{"provider": "apex", "model": "gpt-oss:120b"},
              {"provider": "claude", "model": "claude-haiku-5-5", "effort": "low"}]}
```

## Document storage

On this machine documents stay in the local `storage/` folder (`TMAP_STORAGE=local`, the default). To use a bucket
instead, set `TMAP_STORAGE=s3` and `TMAP_S3_ENDPOINT`, `TMAP_S3_BUCKET`, `TMAP_S3_ACCESS_KEY_ID`,
`TMAP_S3_SECRET_ACCESS_KEY` (optional `TMAP_S3_REGION`, `TMAP_S3_PREFIX`, `TMAP_S3_SSE=1`) in `.env`.
The bucket must be private with public access blocked. No CORS rules and no lifecycle rules are needed: downloads go
through the app's signed links and retention is managed by the app. Run `python scripts/storage_check.py` to test it and
`python scripts/migrate_storage.py [--dry-run]` to copy existing files. Full details are in the main README.

## Live email and text (off until you set it up)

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

Before turning it on: set up SPF, DKIM and DMARC for the sending domain; register Twilio A2P 10DLC before any
US texting; outreach templates still need a named approver. Full details are in the main `README.md`. Test with
`.venv\Scripts\python.exe scripts\send_test_message.py --email you@example.com` (or `--sms +1...`).

## Safety

- `.env` holds the encryption key. It is ignored by git and must never be committed or shared.
- `local-reports/` is committed, so it must only ever hold model names, timings and errors.
- Until the licence is active, nothing sends real email or texts: leave `TMAP_LIVE_MESSAGING` unset. Outreach
  stays in sandbox mode on this machine too.
