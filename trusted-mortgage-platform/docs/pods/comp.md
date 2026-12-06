# Compensation ledger

| | |
|---|---|
| Key | `comp` |
| Status | planned |
| Working with neighbours by | 2027-04-24 |
| Layer | memory+nervous |
| Section | shared |

## Purpose

Expected against received compensation, reconciled per loan.

## Scope

- Expected compensation by channel
- Received payments
- Reconciliation

## Pod before

- `funding`

Consumes:

- `loan.funded`
- `loan.sold`

## Pod after

- `postclose`

Emits:

- `comp.reconciled`

## Finds its own faults

- Funded loans unpaid past 30 days
- Received amount differs from expected

## Corrects automatically

- A task is opened; ledger entries are never altered automatically

## Weekly review

- Compensation by lender and channel

## Done when

- Every funded loan is reconciled or has an open task
