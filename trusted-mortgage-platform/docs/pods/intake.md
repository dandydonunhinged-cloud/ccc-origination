# Loan intake and application

| | |
|---|---|
| Key | `intake` |
| Status | partial |
| Working with neighbours by | 2027-01-23 |
| Layer | memory+nervous |
| Section | shared |

## Purpose

Turns a qualified lead into a loan file.

## Scope

- Borrower, entity, guarantor, property and loan request
- One loan across several properties
- Investor and commercial deal intake
- Consumer application (URLA 1003 data set)

## Pod before

- `crm`
- `funding`

Consumes:

- `lead.stage.changed`
- `loan.funded`

## Pod after

- `closing`
- `crm`
- `disclosures`
- `documents`
- `partners`
- `portal`
- `pricing`
- `reporting`
- `submission`

Emits:

- `loan.application.started`
- `loan.application.completed`
- `loan.application.received`
- `loan.ended`

## Finds its own faults

- Applications idle past their follow-up date
- Required facts missing for the loan type

## Corrects automatically

- Idle applications get a follow-up task

## Weekly review

- Drop-off by application step

## Done when

- The three-property reference deal can be entered as one loan

## Carried over from

- mortgage-deals/form_logic.py

Carried-over figures are unverified until checked against a current source.
