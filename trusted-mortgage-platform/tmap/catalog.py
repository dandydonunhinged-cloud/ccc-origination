"""Every pod in the system, built or planned, and how they connect.

This is the single source for the pod plans in docs/pods/. A test checks that
every event a pod consumes is emitted by another pod, and that the pods already
built match what is declared here.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class PodSpec:
    key: str
    title: str
    layer: str      # memory+nervous | brain | respiratory
    section: str    # shared | investor-commercial | consumer
    target: str     # date the pod is working end to end with its neighbours
    status: str     # built | partial | planned
    purpose: str
    scope: tuple[str, ...]
    consumes: tuple[str, ...] = ()
    emits: tuple[str, ...] = ()
    checks: tuple[str, ...] = ()
    corrections: tuple[str, ...] = ()
    weekly: tuple[str, ...] = ()
    done_when: tuple[str, ...] = ()
    carried_from: tuple[str, ...] = field(default=())


PODS: tuple[PodSpec, ...] = (
    PodSpec(
        "kernel", "Kernel", "memory+nervous", "shared", "2026-12-06", "built",
        "The backbone every pod plugs into: records, audit log, durable events with retry, "
        "tasks, self-checks, automatic correction and the weekly review.",
        ("Company, user, setting and audit records", "Event bus with per-subscriber retry and dead letters",
         "Task records", "Fault records and escalation", "Weekly optimization runs",
         "Still to add: database migrations, field encryption, document storage, job scheduling"),
        emits=("system.fault.escalated",),
        checks=("Deliveries stalled for over an hour", "Deliveries that failed every retry"),
        corrections=("Stalled deliveries are re-dispatched",),
        weekly=("Delivery counts, failure counts and average handling time per pod",
                "Faults corrected automatically versus escalated", "Dependencies behind the latest release"),
        done_when=("A failing handler is retried and never blocks other pods",
                   "A fault is corrected or lands as a task for a person exactly once"),
    ),
    PodSpec(
        "access", "Access and admin console", "memory+nervous", "shared", "2026-12-12", "partial",
        "Staff sign-in, roles and the screens staff work in.",
        ("Password sign-in with a second factor", "Roles and permissions by role",
         "Protection against forged requests", "Admin API: leads, tasks, faults, weekly reviews, markets",
         "Markets switched on by state and loan section",
         "Still to add: per-address sign-in throttling, password reset"),
        emits=("company.settings.changed",),
        checks=("Accounts with no second factor", "Sessions past expiry still active"),
        corrections=("Expired sessions are revoked",),
        weekly=("Failed sign-in patterns", "Screens by load time"),
        done_when=("The owner can sign in, work a lead and close its task", "Every change shows in the audit log"),
    ),
    PodSpec(
        "capture", "Lead capture", "respiratory", "shared", "2026-12-06", "built",
        "Takes inbound leads from any public channel and publishes them once.",
        ("Public lead endpoint", "Input validation and phone and email normalization",
         "Consent recorded with wording version", "Duplicate and bot suppression",
         "Still to add: rate limiting, embeddable form and rate widget, referral links"),
        emits=("lead.captured",),
        checks=("Accepted submissions that never produced an event",),
        corrections=("Missing events are published",),
        weekly=("Submissions by source and outcome",),
        done_when=("A submitted form becomes exactly one lead.captured event",
                   "A repeat submission inside ten minutes creates nothing new"),
    ),
    PodSpec(
        "crm", "CRM and lead pipeline", "memory+nervous", "shared", "2026-12-12", "partial",
        "Contacts, leads, scoring, routing and follow-up tasks.",
        ("Contact and lead records", "Lead scoring", "Routing by state and loan section",
         "First-contact and refer-out tasks", "Lead stages with allowed moves",
         "Still to add: notes and history, prospect and reply handling, referral attribution"),
        consumes=("lead.captured", "prospect.identified", "outreach.replied",
                  "partner.referral.submitted", "borrower.message.sent", "client.opportunity"),
        emits=("lead.created", "lead.stage.changed"),
        checks=("New leads with no follow-up task", "First-contact tasks past due"),
        corrections=("Missing follow-up tasks are created",),
        weekly=("Conversion by score band, to re-fit the scoring weights", "Time to first contact"),
        done_when=("A captured lead has a contact, a score, a route and a task within seconds",
                   "A public form can never overwrite an existing contact"),
        carried_from=("mortgage-deals/distribution/lead_scoring_bot.py",
                      "ccc-origination corpus: phase-3-first-contact"),
    ),
    PodSpec(
        "compliance", "Compliance gate", "brain", "shared", "2026-12-16", "partial",
        "One place that answers: may we contact this person, and may we take this loan here.",
        ("Consent and opt-out records", "Do-not-contact and quiet-hours rules",
         "State and licence gating by loan section", "Versioned disclosure and consent wording",
         "Attorney-approved text only: nothing here is self-edited",
         "Still to add: do-not-call list lookup, per-state zone tables beyond Texas, counsel review of the hours"),
        consumes=("lead.created", "outreach.unsubscribed", "company.settings.changed"),
        emits=("contact.suppressed",),
        checks=("Messages sent to a suppressed contact", "Leads in the pipeline for a switched-off market"),
        corrections=("Queued messages to suppressed contacts are cancelled",
                     "Mis-routed leads are moved to hold"),
        weekly=("Opt-out rate by channel and sequence", "Rule changes published by regulators, for review"),
        done_when=("An opt-out stops every channel within one dispatch cycle",),
    ),
    PodSpec(
        "outreach", "Outreach", "respiratory", "shared", "2026-12-20", "partial",
        "Email and text sequences to leads and prospects, with replies routed back to the CRM.",
        ("Email and SMS connectors with a sandbox mode", "Sequences and templates",
         "Send windows and throttling", "Reply and bounce handling",
         "Still to add: live email and SMS connectors with their webhooks, prospect sequences, open tracking"),
        consumes=("lead.created", "prospect.identified", "contact.suppressed", "lead.stage.changed"),
        emits=("outreach.sent", "outreach.replied", "outreach.unsubscribed"),
        checks=("Messages queued past their send window", "Bounce or complaint rate over threshold"),
        corrections=("Stuck messages are re-queued", "A sequence over the complaint threshold is paused"),
        weekly=("Open, reply and opt-out rate by template", "Best send time by segment"),
        done_when=("A new lead gets step one of its sequence", "A reply stops the sequence and opens a task"),
        carried_from=("mortgage-deals/distribution/email_sequence_bot.py",),
    ),
    PodSpec(
        "prospecting", "Prospecting", "respiratory", "shared", "2026-12-24", "partial",
        "Lead farming: finds likely borrowers from property and owner records.",
        ("Property-data connector with file import as the fallback", "Prospect filters and saved searches",
         "De-duplication against contacts", "Residential consumer, investor and commercial lists",
         "Still to add: a live property-data connector, prospect outreach sequences, skip tracing"),
        consumes=("contact.suppressed",),
        emits=("prospect.identified",),
        checks=("Imports that stopped part-way", "Prospects duplicated against existing contacts"),
        corrections=("Interrupted imports resume from the last row", "Duplicates are merged"),
        weekly=("Lead yield by list and filter", "Data source freshness"),
        done_when=("An imported list becomes prospects, each one de-duplicated and suppressible",),
    ),
    PodSpec(
        "site", "Public site and content", "respiratory", "shared", "2026-12-28", "partial",
        "The public pages that bring leads in, for consumer, investor and commercial borrowers.",
        ("Program pages for each section", "Forms wired to lead capture", "Calculators",
         "One consistent set of disclosures",
         "Still to add: live rates from the pricing pod, search-ranking data, the embeddable form for partner sites"),
        checks=("Broken links and forms", "Pages missing required disclosures"),
        corrections=("A page with a failing form falls back to the plain form",),
        weekly=("Traffic to lead conversion by page", "Search ranking movement"),
        done_when=("Every form on the site produces a lead in the CRM",),
        carried_from=("clickclickclose (program pages, calculator.html)", "mortgage-deals (product pages)"),
    ),
    PodSpec(
        "lenders", "Lender and product data", "memory+nervous", "shared", "2027-01-16", "partial",
        "The verified table of lenders, products, guidelines, rate sheets and compensation.",
        ("Lenders, products and guideline tiers", "State eligibility", "Rate sheets with effective dates",
         "Compensation by channel", "Verified-on date and source for every row",
         "Still to add: rate-sheet parsing, guideline document capture, the verification screen in /admin"),
        emits=("lenders.guideline.changed", "rates.published"),
        checks=("Guideline rows not verified in 90 days", "Rate sheets past their effective window"),
        corrections=("Stale rows are blocked from lender-ready files until re-verified",),
        weekly=("Rows due for re-verification", "Lenders with new programs to review"),
        done_when=("No unverified row can reach a lender-ready package",),
        carried_from=("mortgage-deals/wholesale_lenders_master.json",
                      "clickclickclose-api/LENDER_ROUTING_MATRIX.json", "mortgage-deals/products.py"),
    ),
    PodSpec(
        "intake", "Loan intake and application", "memory+nervous", "shared", "2027-01-23", "partial",
        "Turns a qualified lead into a loan file.",
        ("Borrower, entity, guarantor, property and loan request", "One loan across several properties",
         "Investor and commercial deal intake", "Consumer application (URLA 1003 data set)"),
        consumes=("lead.stage.changed",),
        emits=("loan.application.started", "loan.application.completed", "loan.application.received"),
        checks=("Applications idle past their follow-up date", "Required facts missing for the loan type"),
        corrections=("Idle applications get a follow-up task",),
        weekly=("Drop-off by application step",),
        done_when=("The three-property reference deal can be entered as one loan",),
        carried_from=("mortgage-deals/form_logic.py",),
    ),
    PodSpec(
        "pricing", "Eligibility and pricing", "brain", "shared", "2027-01-30", "partial",
        "For every product: pass, fail or exception on each guideline, with the reason and a price.",
        ("One calculation library: DSCR, PITIA, LTV, LTC, ARV ratios, reserves, DTI",
         "Eligibility with reasons", "Rate and compensation estimate by channel",
         "Multi-property and cross-collateral sizing"),
        consumes=("loan.application.completed", "lenders.guideline.changed", "rates.published",
                  "document.fact.verified"),
        emits=("loan.priced",),
        checks=("Reference deals whose answers changed", "Loans priced on superseded rate sheets"),
        corrections=("Affected loans are re-priced and the change is logged",),
        weekly=("Estimate versus the lender's actual terms",),
        done_when=("Every reference deal returns its known correct answer",),
        carried_from=("clickclickclose-api/routing_engine.py", "clickclickclose/qualification_engine.py"),
    ),
    PodSpec(
        "documents", "Documents", "brain", "shared", "2027-02-13", "partial",
        "Checklist, private storage and AI document reading with human confirmation.",
        ("Checklist by loan type, borrower type and lender", "Private storage with signed links",
         "AI extraction of facts", "A person confirms each fact before it counts"),
        consumes=("loan.application.completed", "loan.priced", "borrower.document.uploaded"),
        emits=("document.received", "document.fact.verified", "document.checklist.complete"),
        checks=("Uploads never read", "Extracted facts waiting on confirmation past a day"),
        corrections=("Unread uploads are re-queued",),
        weekly=("Extraction accuracy against confirmed values, by document type",),
        done_when=("A bank statement upload yields confirmed facts that feed pricing",),
        carried_from=("clickclickclose/saas/config.py (DOCUMENT_REQUIREMENTS)",),
    ),
    PodSpec(
        "underwriting_investor", "Underwriting: investor and commercial", "brain", "investor-commercial",
        "2027-02-27", "partial",
        "Fully underwrites business-purpose files to the chosen lender's guidelines.",
        ("DSCR, bridge, fix and flip, construction, portfolio, commercial", "Findings with sources",
         "Predicted conditions from the playbooks", "Lender-ready package"),
        consumes=("loan.priced", "document.fact.verified", "document.checklist.complete",
                  "lender.condition.received"),
        emits=("underwriting.findings.issued", "underwriting.condition.opened",
               "underwriting.condition.cleared", "loan.package.ready"),
        checks=("Packages with an open condition", "Findings built on facts later changed"),
        corrections=("Findings are re-run when a fact changes",),
        weekly=("Lender conditions we failed to predict, to add to the playbooks",),
        done_when=("A lender condition arriving after submission counts as a miss and is tracked",),
        carried_from=("ccc-origination/app/playbooks.py", "ccc-origination corpus: investor-underwriting-guide"),
    ),
    PodSpec(
        "underwriting_consumer", "Underwriting: consumer residential", "brain", "consumer",
        "2027-03-20", "partial",
        "Fully underwrites owner-occupied files: conventional, FHA, VA, USDA and non-QM.",
        ("Income, assets, credit and DTI", "Program rules and loan limits", "Findings and predicted conditions",
         "Lender-ready package"),
        consumes=("loan.priced", "document.fact.verified", "document.checklist.complete",
                  "lender.condition.received"),
        emits=("underwriting.findings.issued", "underwriting.condition.opened",
               "underwriting.condition.cleared", "loan.package.ready"),
        checks=("Program limits older than the current year", "Findings built on facts later changed",
                "Date-based rules (waiting periods, report ages) re-checked weekly"),
        corrections=("Findings are re-run when a fact changes", "Files are re-run when a loan limit is recorded"),
        weekly=("Agency guideline updates, for review", "Condition prediction hit rate"),
        done_when=("Reference consumer files return their known findings",),
        carried_from=("clickclickclose-api/underwriting_shadow.py",),
    ),
    PodSpec(
        "portal", "Borrower portal and messages", "respiratory", "shared", "2027-03-06", "partial",
        "Where the borrower signs in, uploads documents and sees status.",
        ("Sign-in by emailed link", "Upload against the checklist", "Messages", "Status"),
        consumes=("loan.application.completed", "underwriting.condition.opened", "disclosure.issued", "loan.submitted",
                  "loan.cleared_to_close", "loan.closed"),
        emits=("borrower.document.uploaded", "borrower.message.sent"),
        checks=("Sign-in links that were never delivered",),
        corrections=("Undelivered links are re-sent once",),
        weekly=("Time from request to upload",),
        done_when=("A borrower can only ever see their own loans and documents",),
    ),
    PodSpec(
        "submission", "Lender submission", "respiratory", "shared", "2027-03-13", "partial",
        "Sends the package and tracks the lender through to clear to close.",
        ("Submission records", "Lender conditions", "Approvals", "Clear to close"),
        consumes=("loan.package.ready", "disclosure.clock.cleared"),
        emits=("loan.submitted", "lender.condition.received", "loan.cleared_to_close"),
        checks=("Submissions with no lender response past the lender's turn time",),
        corrections=("A follow-up task is opened",),
        weekly=("Turn time and condition count by lender",),
        done_when=("A package cannot be submitted with an open internal condition",),
    ),
    PodSpec(
        "disclosures", "Consumer disclosures and reporting", "brain", "consumer", "2027-04-03", "partial",
        "The timed disclosures and reporting consumer loans require.",
        ("Loan Estimate and Closing Disclosure timing", "Tolerance checks", "HMDA data collection",
         "Attorney-approved templates only"),
        consumes=("loan.application.received", "loan.application.completed", "loan.priced", "closing.scheduled"),
        emits=("disclosure.issued", "disclosure.clock.cleared"),
        checks=("A disclosure deadline within one business day", "A closing scheduled inside a waiting period",
                "A changed circumstance not re-disclosed in time"),
        corrections=("The closing is blocked and a task is opened", "A task is opened for each disclosure due"),
        weekly=("Regulatory updates, for review", "Days from application to Loan Estimate", "Tolerance cures"),
        done_when=("No consumer loan can close inside a waiting period",),
    ),
    PodSpec(
        "closing", "Closing", "respiratory", "shared", "2027-04-10", "partial",
        "Closing details through recording.",
        ("Title and insurance contacts", "Cash to close", "Closing-document checklist", "Recording",
         "Wire verification and change detection", "Closing-date gating by the disclosure clock",
         "Texas home equity closing location", "Right-to-cancel end date"),
        consumes=("loan.cleared_to_close", "disclosure.clock.cleared"),
        emits=("closing.scheduled", "loan.closed"),
        checks=("Closings inside three days with an open item", "Loans closed over 30 days without a recording"),
        corrections=("A task is opened for each open item", "A recording follow-up task is opened",
                     "A closing scheduled before the earliest legal date is taken off the calendar"),
        weekly=("Days from clear to close to closing", "Unrecorded loans"),
        done_when=("A loan cannot be marked closed with an open closing item",
                   "Funds cannot be released before the right to cancel ends"),
    ),
    PodSpec(
        "funding", "Funding and loan sale", "respiratory", "shared", "2027-04-17", "partial",
        "Brokered, table-funded and own-name closings, warehouse line and sale to the investor.",
        ("Channel per loan", "Right-to-cancel hold on disbursement", "Wire checked against the verified details",
         "Warehouse advances, line limit and payoff with interest", "Investor commitment required before own-name funding",
         "Purchase advice compared with the commitment", "Rescission recorded and followed up"),
        consumes=("loan.closed",),
        emits=("loan.funded", "loan.sold"),
        checks=("Warehouse advances past their dwell limit", "Purchase advice that does not match the commitment",
                "Commitments expiring before the loan is sold"),
        corrections=("A task is opened; money is never moved automatically",),
        weekly=("Dwell time on the line", "Line usage", "Days from closing to funding"),
        done_when=("Every advance is matched to a payoff", "No loan funds before the right to cancel ends",
                   "No own-name loan funds without an investor commitment"),
        carried_from=("clickclickclose/mini_corr_integration.py",),
    ),
    PodSpec(
        "comp", "Compensation ledger", "memory+nervous", "shared", "2027-04-24", "partial",
        "Expected against received compensation, reconciled per loan.",
        ("Expected compensation by channel from the lender's verified schedule", "Gain on sale for own-name loans",
         "Received payments and reversals in an append-only ledger", "Reconciliation within a dollar",
         "Differences accepted only by a person with a reason"),
        consumes=("loan.funded", "loan.sold"),
        emits=("comp.reconciled",),
        checks=("Funded loans unpaid past 30 days", "Received amount differs from expected"),
        corrections=("A task is opened; ledger entries are never altered automatically",),
        weekly=("Compensation by lender and channel",),
        done_when=("Every funded loan is reconciled or has an open task",),
    ),
    PodSpec(
        "partners", "Agents and partners", "respiratory", "shared", "2027-05-01", "planned",
        "Agent accounts, referrals, free analysis tools and listings.",
        ("Agent accounts and referral links", "Referred-loan status view", "Analysis tools",
         "Agent-entered listings", "MLS connector, off until a membership exists"),
        consumes=("loan.submitted", "loan.cleared_to_close", "loan.closed", "loan.funded"),
        emits=("partner.referral.submitted",),
        checks=("Referrals with no matching lead",),
        corrections=("Orphan referrals are re-submitted to the CRM",),
        weekly=("Referrals and funded loans by partner",),
        done_when=("An agent sees the status of every loan they referred, and no others",),
    ),
    PodSpec(
        "postclose", "Post-close and servicing handoff", "memory+nervous", "shared", "2027-05-08", "partial",
        "Keeps the loan on record for life and feeds repeat business back to the front.",
        ("Note terms, servicer, first payment, maturity, prepay and balloon dates",
         "Dated triggers: maturity of short-term loans, prepay-penalty end, balloon, anniversary",
         "Rate watch: seasoned loans well above today's market rate",
         "Past clients return to the CRM as a call task, never an automated message; opted-out borrowers are skipped",
         "Attachment point for a future servicing module"),
        consumes=("loan.funded", "comp.reconciled"),
        emits=("client.opportunity",),
        checks=("Funded loans with no servicer recorded", "Triggers past their day and not fired"),
        corrections=("A task is opened", "Overdue triggers are fired"),
        weekly=("Loans approaching a prepay-penalty end, balloon or maturity date", "Opportunities raised"),
        done_when=("A funded loan reappears as a past-client lead when its trigger date arrives",
                   "A borrower who opted out is never brought back"),
    ),
)

BY_KEY = {p.key: p for p in PODS}


def wiring_problems() -> list[str]:
    emitted = {e for p in PODS for e in p.emits}
    return [f"{p.key} consumes {e}, which no pod emits" for p in PODS for e in p.consumes
            if e not in emitted]


def neighbours(key: str) -> tuple[list[str], list[str]]:
    """Pods directly upstream and downstream of a pod, by shared events."""
    me = BY_KEY[key]
    up = sorted({p.key for p in PODS if p.key != key and set(p.emits) & set(me.consumes)})
    down = sorted({p.key for p in PODS if p.key != key and set(p.consumes) & set(me.emits)})
    return up, down
