# Consumer disclosures and reporting

| | |
|---|---|
| Key | `disclosures` |
| Status | planned |
| Working with neighbours by | 2027-04-03 |
| Layer | brain |
| Section | consumer |

## Purpose

The timed disclosures and reporting consumer loans require.

## Scope

- Loan Estimate and Closing Disclosure timing
- Tolerance checks
- HMDA data collection
- Attorney-approved templates only

## Pod before

- `closing`
- `intake`
- `pricing`

Consumes:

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

## Corrects automatically

- The closing is blocked and a task is opened

## Weekly review

- Regulatory updates, for review

## Done when

- No consumer loan can close inside a waiting period
