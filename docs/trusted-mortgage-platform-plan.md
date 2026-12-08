# Trusted Mortgage Platform — build plan

Status: in build since 6 December 2026. Revised that day: the system is now built as pods, lead farming comes first, and consumer mortgages are inside the June 2027 scope. Where this document and `trusted-mortgage-platform/docs/pods/` differ, the pod plans are current. See section 5b.

## 1. What this is

One loan origination system for Trusted Mortgage Advisors of Texas, replacing seven partial codebases. It runs from finding a lead to closing the loan, and it delivers every file to the lender already underwritten, so the lender's underwriter signs off instead of asking for more documents.

The system must be fully working and proven on test data by June 2027, when the mortgage licence becomes available again. No real borrowers go through it before then.

## 2. Decisions this plan is built on

| Topic | Decision |
|---|---|
| Approach | New system. Carry over the lender data, rules, checklists, playbooks and research. Carry over none of the old application code. |
| Company | Built and branded for Trusted Mortgage Advisors of Texas. Every record is tagged with a company underneath, so it can be sold to other brokerages later without a rebuild. No customer sign-up or billing in the MVP. |
| Loans | Two sections: investor/commercial and direct consumer residential. Both are built and tested by June 2027. Investor/commercial is built first. |
| Consumer interest | Until the licence is active, consumer leads are captured and referred to a licensed originator, with wording that says so. The consumer pipeline is built and tested on test data, and switched on per state from the admin setting once licensed. |
| Channels | Brokered loans and loans closed in the company's own name (table-funded and mini-correspondent) are both in the MVP. |
| Underwriting | Full pre-underwriting to each lender's guidelines now. In-house credit decisions later. |
| States | Texas is the only state switched on at launch. Others are switched on from an admin screen. |
| After funding | Servicing is a later module that attaches to the same loan record. The MVP ends at closing and funding. |
| Users | One operator now. Staff accounts and roles exist from the start so people can be added. |
| AI | Provider is a setting. Claude is the default; self-hosted models are an option. |
| Agent side | Agent accounts and referral tracking, free deal-analysis tools, agent-entered listings, and an MLS feed connector. |
| Reasoning method | The multi-pass method from RPCCP is reused inside the system for hard deal structuring. RPCCP itself stays a separate product. |
| Studio | Moves out to its own repo. |
| Repos | Loan system: `trusted-mortgage-platform` (new, private). Studio: `dandon-studio` (new, private). `ccc-origination` is left as the archived prototype. |

## 3. Technology

- **Application:** Python 3.12, FastAPI, SQLAlchemy 2 with Alembic migrations, PostgreSQL.
- **Screens:** server-rendered pages with HTMX for interactivity. No separate front-end build.
- **Background work:** a job queue for document reading, emails, reminders and scheduled checks.
- **Documents:** private S3-compatible storage. Files are never public; every download is a short-lived signed link tied to the signed-in user.
- **Hosting:** Render web service, worker and managed PostgreSQL, as the old app already used Render.
- **Tests:** pytest, run on every change. No stage is finished until its tests pass.

Python is chosen because the rules being carried over are already in Python and the document-reading work is strongest there.

## 4. Rules that apply to every stage

- **Rules decide, AI assists.** Eligibility, pricing and underwriting findings come from deterministic rules that show their working. AI reads documents and drafts text, and a person confirms what it extracted before it counts.
- **One formula for each number.** DSCR, PITIA, LTV, LTC, ARV ratios and reserves each have one definition in one place, with per-lender variations stored as data.
- **Money is exact.** Amounts are stored in cents and rates as exact decimals.
- **Everything is logged.** Every change records who, when, and the before and after values.
- **Sensitive data is encrypted.** Tax IDs, identity numbers and bank details are encrypted field by field.
- **Outside services are plug-ins.** Credit, property data, email, SMS, e-signature, MLS and AI each sit behind a connector. The MVP ships with a manual-upload or sandbox version of each, and the real service is switched on when an account exists.
- **State and loan-type gating is enforced in code.** A deal in a state or loan type that is switched off cannot enter the pipeline.

## 5. Build stages

The system is built as four layers, each a foundation the later parts plug into:

| Layer | Contents | Built in |
|---|---|---|
| Memory | Records, documents, audit log | Stage 0 |
| Nervous system | Events, workflow, tasks, job queue. Every record change raises an event; reminders, status changes and recalculations all run through this one backbone. | Stage 0 |
| Brain | Rules, calculations, AI | Stage 1 |
| Respiratory system | Connectors in and out: leads, documents, email, text, lender packages | Stages 2 to 4 |

Memory and the nervous system are built together, because every record change is an event. No later stage builds its own reminders or status logic; it registers with the backbone. Servicing and further companies attach the same way.

Each stage ends with something usable and a demo deal run end to end.

### Stage 0 — Foundations

- Create `trusted-mortgage-platform`; set up the project, database migrations, tests and deployment.
- Company, user and role records; sign-in with password and a second factor; session handling; protection against forged requests.
- Memory: core records (borrower, entity, property, deal, document), audit log, field encryption, document storage.
- Nervous system: event log, deal workflow with defined allowed steps, tasks and reminders, job queue.
- Admin screens for company settings, branding, states and loan types switched on, and connector settings.
- Move the Studio into `dandon-studio` with its own sign-in and database, and confirm its tests pass there.

### Stage 1 — Underwriting core

- **Lender and product data.** One table set for lenders, products, guideline tiers (credit, LTV, DSCR, loan size, property type, experience, reserves), state eligibility, and compensation by channel. Imported from the 115-lender file, the 96-lender matrix and the product catalog, then reconciled. Every row carries a "verified on" date and source; unverified rows are marked and cannot be used for a lender-ready file.
- **Rate sheets.** Entry and upload of lender rate sheets with effective dates, so pricing estimates come from dated data.
- **Deal intake.** Borrower, entity, guarantors, property, loan request, and the facts each loan type needs (rent, rehab budget, ARV, construction budget, experience).
- **Calculations.** The single calculation library described in section 4.
- **Eligibility and pricing.** For each product: pass, fail or exception on every guideline, with the reason, an estimated rate range and estimated compensation by channel.
- **Document checklist.** Generated from loan type, borrower type and chosen lender. Upload by staff in this stage.
- **Document reading.** AI extracts the key facts from bank statements, leases, entity papers, purchase contracts, insurance and appraisals. A person confirms each extracted fact, and confirmed facts feed the calculations.
- **Findings and predicted conditions.** The system compares the verified file to the lender's guidelines, lists what the lender will ask for (using the carried-over condition playbooks), and tracks each item to cleared.
- **Lender-ready package.** One indexed package: summary, calculations with their sources, findings, cleared conditions, and the documents in the lender's order.
- **Multi-property and cross-collateral deals.** One loan secured by several properties, each with its own value, repairs and after-repair value, with a combined loan-to-value, loan-to-cost and day-one advance. The old routing engine scored one property per deal and returned no lender for a real three-property rehab request, so this is a required feature. The reference case is the three-property deal (values $30K, $30K, $275K; repairs $30K, $60K, $50K; after-repair values $150K, $200K, $500K; credit about 550) and it becomes a test case.
- **Hard-deal structuring.** The multi-pass reasoning method proposes alternative structures for deals that fail, limited to products that actually exist in the lender table.

### Stage 2 — Processing through close

- Borrower portal: secure sign-in by emailed link, document upload against the checklist, messages, status.
- Email and SMS through connectors, with templates and a record of every message sent.
- Tasks, reminders and a daily work queue.
- Lender submission tracking: submissions, lender conditions, approvals, clear to close.
- Closing: closing details, title and insurance contacts, cash to close, recording, funding confirmation.
- Compensation ledger: expected against received, by type, reconciled per loan.
- **Channel per loan.** Brokered, table-funded or mini-correspondent, recorded from intake.
- **Own-name closings.** Warehouse line records and advances, funding, closing-document checklist (documents prepared through an outside document provider connector), investor commitment, purchase advice, loan sale and warehouse payoff.

### Stage 3 — Lead farming and CRM

- Contacts, companies, lead pipeline, lead scoring (starting from the carried-over weights), notes and history.
- Inbound capture: public site forms, embeddable rate widget, referral links, all landing as leads with their source.
- Prospect finding: import and filter property and owner records through the property-data connector to build outreach lists.
- Outreach sequences by email and SMS, with consent records, opt-out handling and do-not-contact checks built in.
- Public site: program pages and research content, rebuilt from the old sites with one consistent set of disclosures.
- Consumer path: education pages plus capture-and-refer, with the lead routed to a referral partner record.

### Stage 4 — Agent and investor tools

- Agent accounts, profiles and personal referral links; a view of every referred loan's status.
- Free tools: investment property calculator, DSCR and rehab analysis, "can this property be financed" check, pre-qualification letter request.
- Agent-entered listings with a public page and an attached financing estimate.
- MLS feed connector, built and tested against sample data, switched on when a broker membership and data agreement exist.

### Stage 5 — Launch readiness (complete before June 2027)

- Independent security review and fixes.
- Real services connected and tested: credit, property data, email, SMS, e-signature.
- Licence details, NMLS number and disclosures entered and reviewed by a compliance attorney.
- Backup and restore tested; data retention rules set.
- A full rehearsal: ten demo deals of different types taken from lead to funding.

### After the MVP

- Servicing module (payment history, escrow, payoff).
- Customer sign-up, subscriptions and billing for other brokerages.
- Consumer mortgage origination (application, disclosures, reporting).
- In-house credit decisions.

## 5a. Estimated timeline (from the day work starts)

| Stage | Estimate |
|---|---|
| 0. Foundations | 1 to 2 weeks |
| 1. Underwriting core | 3 to 5 weeks |
| 2. Processing through close | 3 to 4 weeks |
| 3. Lead farming and CRM | 2 to 3 weeks |
| 4. Agent and investor tools | 2 to 3 weeks |
| 5. Launch readiness | 3 to 4 weeks |
| Total | 14 to 21 weeks |

The underwriting core is usable about 6 to 7 weeks in. These are estimates, not measurements. Four outside tracks should start in parallel with the build, because they set the real pace: verifying lender guidelines, vendor accounts, attorney review, and warehouse line and investor approvals.

## 5b. Revision of 6 December 2026: pods

The stages above are replaced by 22 pods. Each pod has its own plan in `trusted-mortgage-platform/docs/pods/`, generated from `tmap/catalog.py`, with its purpose, scope, the pods before and after it, its self-checks, its automatic corrections, its weekly review and its done criteria.

**Order.** Lead farming is tested for the whole of January 2027, so its pods are built first, in December 2026. This replaces "underwriting core first".

| When | Pods |
|---|---|
| December 2026 | kernel, access, capture, crm, compliance, outreach, prospecting, site |
| January 2027 | Lead farming test month. Built alongside: lenders, intake, pricing |
| February to March 2027 | documents, investor underwriting, portal, submission, consumer underwriting |
| April to early May 2027 | disclosures, closing, funding, compensation, partners, post-close |
| May 2027 | Security review, real services connected, full rehearsal |

**Every pod:**

- talks to other pods only through declared events, and a test fails if a pod consumes an event nothing emits;
- runs self-checks every five minutes, corrects operational faults itself, and escalates what it cannot correct once, as a task;
- runs a weekly review that reports its numbers, its own findings, and dependencies behind the latest release.

**Limit on automatic change.** Weekly reviews and upgrades produce proposals that go through tests and review. Underwriting rules, compliance wording, money and ledgers are never changed automatically, because an unreviewed change there is a regulatory and financial risk.

**Built so far (8 December):** every pod needed for the January lead-farming test: kernel, lead capture, CRM, staff sign-in with admin screens, the compliance gate, outreach sequences in sandbox mode (nothing is really sent), prospecting (list import and a sandbox property search), and the public site in preview mode, and the lender data model with the old lender lists imported as unverified (185 lenders, 358 programs), with 311 passing tests.

## 6. What is carried over, and from where

| Item | Source |
|---|---|
| Lender and product data | `mortgage-deals/wholesale_lenders_master.json`, `clickclickclose-api/LENDER_ROUTING_MATRIX.json`, `mortgage-deals/products.py` and `product_catalog.json` |
| Eligibility thresholds, rate adjustment grids, hard stops | `clickclickclose-api/routing_engine.py`, `clickclickclose/qualification_engine.py`, `mortgage-deals/form_logic.py`, `ccc-origination/app/scenario.py` |
| Underwriting rules by loan type | `ccc-origination/static/mortgage/corpus/investor-underwriting-guide`, `dscr-pain-points` |
| Document checklists | `clickclickclose/saas/config.py`, `ccc-origination` phase-4 research page |
| Condition playbooks | `ccc-origination/app/playbooks.py` |
| Channel and compensation planner | `clickclickclose/mini_corr_integration.py` |
| Calculator, multi-property tips | `clickclickclose/calculator.html`, `clickclickclose/saas/scenario_engine.py` |
| Lead scoring, email sequence copy | `mortgage-deals/distribution/` |
| Multi-pass reasoning prompts | `clickclickclose-help/rpccp.py` |
| Consumer agency rules (kept for the later consumer phase) | `clickclickclose-api/underwriting_shadow.py` |

All carried-over figures are treated as unverified until checked against a current lender source.

## 7. How each stage is checked

- Automated tests for every calculation and rule, including a set of reference deals with known correct answers. The 14 scenarios in `mortgage-deals/stress_test.py` are the starting set.
- Tests that a deal in a switched-off state or loan type is refused.
- Tests that one user cannot see another company's or another borrower's records or documents.
- A demo deal run through the new stage in a browser before the stage is called done.

## 8. Things only you can settle

1. **Rotate the Microsoft 365 mail certificate.** Its private key is in the public `clickclickclose` repo.
2. **Compliance attorney review** of: the Texas business-purpose position, how agents may be given tools or anything of value in return for referrals, consumer capture-and-refer wording, and the mini-correspondent structure.
3. **NMLS display.** 225597 is the owner's personal NMLS number. It is stored as the originator's number on the user record and is not shown on any public page until the licence is active. Still needed: the company NMLS number for Trusted Mortgage Advisors of Texas, if it has one.
4. **Warehouse line and investor approvals** for own-name closings. Until these exist, that part runs on test data only.
5. **Vendor accounts** for credit, property data, email and SMS, e-signature, and a closing-document provider.
6. **MLS membership** and data agreement, if the live listing feed is wanted at launch.
