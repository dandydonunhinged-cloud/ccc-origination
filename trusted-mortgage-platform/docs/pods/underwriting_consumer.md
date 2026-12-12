# Underwriting: consumer residential

| | |
|---|---|
| Key | `underwriting_consumer` |
| Status | partial |
| Working with neighbours by | 2027-03-20 |
| Layer | brain |
| Section | consumer |

## Purpose

Fully underwrites owner-occupied files: conventional, FHA, VA, USDA and non-QM.

## Scope

- Income, assets, credit and DTI
- Program rules and loan limits
- Findings and predicted conditions
- Lender-ready package

## Pod before

- `documents`
- `pricing`
- `submission`

Consumes:

- `loan.priced`
- `document.fact.verified`
- `document.checklist.complete`
- `lender.condition.received`

## Pod after

- `portal`
- `submission`

Emits:

- `underwriting.findings.issued`
- `underwriting.condition.opened`
- `underwriting.condition.cleared`
- `loan.package.ready`

## Finds its own faults

- Program limits older than the current year
- Findings built on facts later changed
- Date-based rules (waiting periods, report ages) re-checked weekly

## Corrects automatically

- Findings are re-run when a fact changes
- Files are re-run when a loan limit is recorded

## Weekly review

- Agency guideline updates, for review
- Condition prediction hit rate

## Done when

- Reference consumer files return their known findings

## Carried over from

- clickclickclose-api/underwriting_shadow.py

Carried-over figures are unverified until checked against a current source.
