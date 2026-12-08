# Underwriting: investor and commercial

| | |
|---|---|
| Key | `underwriting_investor` |
| Status | planned |
| Working with neighbours by | 2027-02-27 |
| Layer | brain |
| Section | investor-commercial |

## Purpose

Fully underwrites business-purpose files to the chosen lender's guidelines.

## Scope

- DSCR, bridge, fix and flip, construction, portfolio, commercial
- Findings with sources
- Predicted conditions from the playbooks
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

- Packages with an open condition
- Findings built on facts later changed

## Corrects automatically

- Findings are re-run when a fact changes

## Weekly review

- Lender conditions we failed to predict, to add to the playbooks

## Done when

- A lender condition arriving after submission counts as a miss and is tracked

## Carried over from

- ccc-origination/app/playbooks.py
- ccc-origination corpus: investor-underwriting-guide

Carried-over figures are unverified until checked against a current source.
