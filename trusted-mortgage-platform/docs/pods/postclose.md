# Post-close and servicing handoff

| | |
|---|---|
| Key | `postclose` |
| Status | partial |
| Working with neighbours by | 2027-05-08 |
| Layer | memory+nervous |
| Section | shared |

## Purpose

Keeps the loan on record for life and feeds repeat business back to the front.

## Scope

- Note terms, servicer, first payment, maturity, prepay and balloon dates
- Dated triggers: maturity of short-term loans, prepay-penalty end, balloon, anniversary
- Rate watch: seasoned loans well above today's market rate
- Past clients return to the CRM as a call task, never an automated message; opted-out borrowers are skipped
- Attachment point for a future servicing module

## Pod before

- `comp`
- `funding`

Consumes:

- `loan.funded`
- `comp.reconciled`

## Pod after

- `crm`

Emits:

- `client.opportunity`

## Finds its own faults

- Funded loans with no servicer recorded
- Triggers past their day and not fired

## Corrects automatically

- A task is opened
- Overdue triggers are fired

## Weekly review

- Loans approaching a prepay-penalty end, balloon or maturity date
- Opportunities raised

## Done when

- A funded loan reappears as a past-client lead when its trigger date arrives
- A borrower who opted out is never brought back
