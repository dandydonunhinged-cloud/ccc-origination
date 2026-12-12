# Consumer disclosures and reporting

| | |
|---|---|
| Key | `disclosures` |
| Status | partial |
| Working with neighbours by | 2027-04-03 |
| Layer | brain |
| Section | consumer |

## Purpose

The timed disclosures and reporting consumer loans require.

## Scope

- Loan Estimate and Closing Disclosure timing
- Tolerance checks
- QM points and fees, general QM price limit, safe harbor, higher-priced and high-cost tests
- Yearly thresholds and APOR entered and verified by a person
- HMDA data collection
- Attorney-approved templates only

## Pod before

- `closing`
- `intake`
- `pricing`

Consumes:

- `loan.application.received`
- `loan.application.completed`
- `loan.priced`
- `closing.scheduled`

## Pod after

- `closing`
- `portal`
- `submission`

Emits:

- `disclosure.issued`
- `disclosure.clock.cleared`

## Finds its own faults

- A disclosure deadline within one business day
- A closing scheduled inside a waiting period
- A changed circumstance not re-disclosed in time

## Corrects automatically

- The closing is blocked and a task is opened
- A task is opened for each disclosure due

## Weekly review

- Regulatory updates, for review
- Days from application to Loan Estimate
- Tolerance cures

## Done when

- No consumer loan can close inside a waiting period
