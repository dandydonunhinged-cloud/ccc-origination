# For any Claude session working in this repo

Don runs a larger system on his own Windows computer that this repo does not contain. A cloud session
starts with no memory of it. Read this before saying something does not exist.

- **The brain.** Local service at `localhost:5000` (`POST /api/brain/query`) on Don's computer. Local
  only; a cloud container cannot reach it.
- **The university.** A research library at `C:\DandyDon\memory\university\`, built by earlier Claude
  sessions: 50+ department folders of source summaries, each with a SYNTHESIS.md, and an
  AGENT_BRIEF.md with its rules. It includes a communications college with film and broadcast
  departments. Follow its existing structure; do not design a new one.
- **Spock.** The showrunner's logic officer. Runs on Don's computer (local models plus a Claude session
  working in `C:\DandyDon\showrunner`). The Spock bridge is file-based
  (`C:\DandyDon\spock\chat_bridge\`), not a network service.
- **Related repo.** `dandydonunhinged-cloud/showrunner` holds the production pipeline code.
- **Reaching the local system from a cloud session.** List Don's sessions and message the one running
  on his computer, or schedule a task into it. Do not ask for the brain or any port to be exposed.
- **Production rules.** No invented facts or quotes, no stock footage, truth over partisanship. Use the
  Adobe subscription Don already pays for; ask before spending on any other paid generator. Use a
  cheaper model for lookup research, one agent at a time.
- **Current content plans.** `docs/research/` and `docs/series/`.
