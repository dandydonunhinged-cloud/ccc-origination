# Lender submission

| | |
|---|---|
| Key | `submission` |
| Status | partial |
| Working with neighbours by | 2027-03-13 |
| Layer | respiratory |
| Section | shared |

## Purpose

Sends the package and tracks the lender through to clear to close.

## Scope

- Submission records
- Lender conditions
- Approvals
- Clear to close

## Pod before

- `disclosures`
- `intake`
- `underwriting_consumer`
- `underwriting_investor`

Consumes:

- `loan.package.ready`
- `disclosure.clock.cleared`
- `loan.ended`

## Pod after

- `closing`
- `partners`
- `portal`
- `underwriting_consumer`
- `underwriting_investor`

Emits:

- `loan.submitted`
- `lender.condition.received`
- `loan.cleared_to_close`

## Finds its own faults

- Submissions with no lender response past the lender's turn time

## Corrects automatically

- A follow-up task is opened

## Weekly review

- Turn time and condition count by lender

## Done when

- A package cannot be submitted with an open internal condition
