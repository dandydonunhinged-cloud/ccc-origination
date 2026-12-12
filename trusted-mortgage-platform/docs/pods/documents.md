# Documents

| | |
|---|---|
| Key | `documents` |
| Status | partial |
| Working with neighbours by | 2027-02-13 |
| Layer | brain |
| Section | shared |

## Purpose

Checklist, private storage and AI document reading with human confirmation.

## Scope

- Checklist by loan type, borrower type and lender
- Private storage with signed links
- AI extraction of facts
- A person confirms each fact before it counts

## Pod before

- `intake`
- `portal`
- `pricing`

Consumes:

- `loan.application.completed`
- `loan.priced`
- `borrower.document.uploaded`

## Pod after

- `pricing`
- `underwriting_consumer`
- `underwriting_investor`

Emits:

- `document.received`
- `document.fact.verified`
- `document.checklist.complete`

## Finds its own faults

- Uploads never read
- Extracted facts waiting on confirmation past a day

## Corrects automatically

- Unread uploads are re-queued

## Weekly review

- Extraction accuracy against confirmed values, by document type

## Done when

- A bank statement upload yields confirmed facts that feed pricing

## Carried over from

- clickclickclose/saas/config.py (DOCUMENT_REQUIREMENTS)

Carried-over figures are unverified until checked against a current source.
