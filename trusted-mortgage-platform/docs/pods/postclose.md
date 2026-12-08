# Post-close and servicing handoff

| | |
|---|---|
| Key | `postclose` |
| Status | planned |
| Working with neighbours by | 2027-05-08 |
| Layer | memory+nervous |
| Section | shared |

## Purpose

Keeps the loan on record for life and feeds repeat business back to the front.

## Scope

- Note terms, servicer, maturity and prepay dates
- Refinance and repeat-deal triggers
- Attachment point for a future servicing module

## Pod before

- `comp`
- `funding`

Consumes:

- `loan.funded`
- `comp.reconciled`

## Pod after

- `crm`
- `outreach`

Emits:

- `prospect.identified`

## Finds its own faults

- Funded loans with no servicer recorded

## Corrects automatically

- A task is opened

## Weekly review

- Loans approaching a prepay-penalty end or balloon date

## Done when

- A funded loan reappears as a prospect when its trigger date arrives
