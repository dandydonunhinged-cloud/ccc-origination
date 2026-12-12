# Borrower portal and messages

| | |
|---|---|
| Key | `portal` |
| Status | partial |
| Working with neighbours by | 2027-03-06 |
| Layer | respiratory |
| Section | shared |

## Purpose

Where the borrower signs in, uploads documents and sees status.

## Scope

- Sign-in by emailed link
- Upload against the checklist
- Messages
- Status

## Pod before

- `closing`
- `disclosures`
- `intake`
- `submission`
- `underwriting_consumer`
- `underwriting_investor`

Consumes:

- `loan.application.completed`
- `underwriting.condition.opened`
- `disclosure.issued`
- `loan.submitted`
- `loan.cleared_to_close`
- `loan.closed`

## Pod after

- `crm`
- `documents`

Emits:

- `borrower.document.uploaded`
- `borrower.message.sent`

## Finds its own faults

- Sign-in links that were never delivered

## Corrects automatically

- Undelivered links are re-sent once

## Weekly review

- Time from request to upload

## Done when

- A borrower can only ever see their own loans and documents
