# Funding and loan sale

| | |
|---|---|
| Key | `funding` |
| Status | planned |
| Working with neighbours by | 2027-04-17 |
| Layer | respiratory |
| Section | shared |

## Purpose

Brokered, table-funded and own-name closings, warehouse line and sale to the investor.

## Scope

- Channel per loan
- Warehouse advances and payoff
- Investor commitment and purchase advice

## Pod before

- `closing`

Consumes:

- `loan.closed`

## Pod after

- `comp`
- `partners`
- `postclose`

Emits:

- `loan.funded`
- `loan.sold`

## Finds its own faults

- Warehouse advances past their dwell limit
- Purchase advice that does not match the commitment

## Corrects automatically

- A task is opened; money is never moved automatically

## Weekly review

- Dwell time on the line

## Done when

- Every advance is matched to a payoff

## Carried over from

- clickclickclose/mini_corr_integration.py

Carried-over figures are unverified until checked against a current source.
