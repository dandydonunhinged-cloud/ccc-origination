# Pods

The system is built as pods. Each has its own plan, linked below, generated from `tmap/catalog.py`.

## Schedule

- **December 2026:** everything lead farming needs, ready for a month of testing in January.
- **January 2027:** lead farming test month; lender data, intake and pricing are built alongside.
- **February to early May 2027:** underwriting, portal, submission, disclosures, closing, funding, compensation, partners, post-close.
- **May 2027:** security review, real services connected, full rehearsal. Operational in June 2027.

| Working by | Pod | Section | Status |
|---|---|---|---|
| 2026-12-06 | [Kernel](kernel.md) | shared | built |
| 2026-12-06 | [Lead capture](capture.md) | shared | built |
| 2026-12-12 | [Access and admin console](access.md) | shared | partial |
| 2026-12-12 | [CRM and lead pipeline](crm.md) | shared | partial |
| 2026-12-16 | [Compliance gate](compliance.md) | shared | partial |
| 2026-12-20 | [Outreach](outreach.md) | shared | partial |
| 2026-12-24 | [Prospecting](prospecting.md) | shared | partial |
| 2026-12-28 | [Public site and content](site.md) | shared | partial |
| 2027-01-16 | [Lender and product data](lenders.md) | shared | partial |
| 2027-01-23 | [Loan intake and application](intake.md) | shared | partial |
| 2027-01-30 | [Eligibility and pricing](pricing.md) | shared | partial |
| 2027-02-13 | [Documents](documents.md) | shared | partial |
| 2027-02-27 | [Underwriting: investor and commercial](underwriting_investor.md) | investor-commercial | partial |
| 2027-03-06 | [Borrower portal and messages](portal.md) | shared | partial |
| 2027-03-13 | [Lender submission](submission.md) | shared | partial |
| 2027-03-20 | [Underwriting: consumer residential](underwriting_consumer.md) | consumer | partial |
| 2027-04-03 | [Consumer disclosures and reporting](disclosures.md) | consumer | partial |
| 2027-04-10 | [Closing](closing.md) | shared | partial |
| 2027-04-17 | [Funding and loan sale](funding.md) | shared | partial |
| 2027-04-24 | [Compensation ledger](comp.md) | shared | partial |
| 2027-05-01 | [Agents and partners](partners.md) | shared | partial |
| 2027-05-08 | [Post-close and servicing handoff](postclose.md) | shared | partial |
| 2027-05-08 | [Regulatory reporting (HMDA)](reporting.md) | shared | partial |

## Rules every pod follows

- **Contract.** A pod declares the events it consumes and emits. It may emit nothing else, and a test fails if it consumes an event no pod emits. That is how each pod is proven to work with the pod before and after it.
- **Finds its own faults.** Each pod ships self-checks that run every five minutes against live data.
- **Corrects what is safe to correct.** A failed check runs the pod's correction, then the check runs again. Operational faults (stuck work, missing tasks, stale data) are corrected automatically.
- **Escalates the rest, once.** A fault that is not corrected becomes one task for a person. Money, compliance wording, underwriting rules and credit decisions are never changed automatically.
- **Weekly review.** Every seven days each pod reports its numbers, its own findings and any dependency behind the latest release. Findings are proposals: an upgrade is applied as a tested change, not live in production.
- **Tests.** A pod is not done until its own tests and its contract tests with its neighbours pass.
