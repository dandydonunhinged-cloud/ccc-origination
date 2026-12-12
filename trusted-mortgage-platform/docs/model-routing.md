# Which model does which work

Every task in this build goes to the cheapest model that can do it well, at the lowest effort that does it well.
The lead session plans, splits the work, and reviews everything before it is committed.

| Model | Effort | Use it for |
|---|---|---|
| Haiku | low | Searches and inventories of old repos, listing files, regenerating pod plans, status and health checks, summarising logs, simple renames. |
| Sonnet | medium | Building a pod from its catalog entry and an existing pod as the pattern; writing its tests; screens and pages from a clear brief; connectors to documented APIs; routine fixes with a known cause. |
| Opus | high | Architecture and the kernel; anything that decides money, pricing, underwriting, compliance or consent; security (sign-in, encryption, permissions); reviewing every Sonnet build before commit; diagnosing failures whose cause is not known. |
| Opus | max | Only when the owner asks for it. |

## Rules

- A Sonnet build is never committed unreviewed. The review is done at Opus, high effort, and looks hardest at compliance, money and security.
- Work in the "Opus" row is not handed down to save cost. Rules that decide a loan, a price, or whether a person may be contacted are written or rewritten at Opus.
- Independent work runs in parallel: for example, Sonnet builds one pod while Haiku inventories material for the next.
- When a cheaper model's work comes back wrong twice for the same task, the task moves up one model.
- The weekly self-optimisation reviews are produced by the pods themselves (no model); reading them and deciding which proposals to act on is Opus work.

## APEX router

APEX is the company's own router to local models and Ollama Cloud models. Its calls cost nothing per call,
so it goes first wherever the work is routine.

**Inside the running system** (`tmap/kernel/ai.py`). Every AI request names a task, and each task has an
ordered route; the first provider that answers wins and a failure falls through to the next.

| Task | First | Fallback |
|---|---|---|
| extract (facts from documents) | APEX `minimax-m3` | Claude Haiku, low |
| classify | APEX `gpt-oss:20b` | Claude Haiku, low |
| draft (wording a person approves) | APEX `minimax-m3` | Claude Sonnet, medium |
| review (second read before a lender sees a file) | Claude Opus, high | APEX `kimi-k2.6` |
| optimize (weekly write-up) | APEX `kimi-k2.6` | Claude Sonnet, medium |

A company can change any route with the `ai_routes` setting. AI output is a suggestion: no rule, price,
eligibility answer or consent record is written from it without a rule or a person accepting it.
Calls are logged without their text, because prompts can hold borrower data.

**While building.** Bulk drafting, summarising and first-pass extraction go to APEX when this session can
reach it (the owner's computer attached through Remote Control, or APEX reachable at a URL this
environment allows). Until then that work stays on Haiku. APEX output used in the build is reviewed the
same way as Sonnet output.

Configuration: `APEX_URL` (and `APEX_API_KEY` if APEX requires one) for APEX; `ANTHROPIC_API_KEY` for
Claude; `TMAP_AI_SANDBOX=1` for offline runs.
