# Funding and loan sale

| | |
|---|---|
| Key | `funding` |
| Status | partial |
| Working with neighbours by | 2027-04-17 |
| Layer | respiratory |
| Section | shared |

## Purpose

Brokered, table-funded and own-name closings, warehouse line and sale to the investor.

## Scope

- Channel per loan
- Right-to-cancel hold on disbursement
- Wire checked against the verified details
- Warehouse advances, line limit and payoff with interest
- Investor commitment required before own-name funding
- Purchase advice compared with the commitment
- Rescission recorded and followed up

## Pod before

- `closing`

Consumes:

- `loan.closed`

## Pod after

- `comp`
- `crm`
- `intake`
- `partners`
- `postclose`
- `reporting`

Emits:

- `loan.funded`
- `loan.sold`

## Finds its own faults

- Warehouse advances past their dwell limit
- Purchase advice that does not match the commitment
- Commitments expiring before the loan is sold

## Corrects automatically

- A task is opened; money is never moved automatically

## Weekly review

- Dwell time on the line
- Line usage
- Days from closing to funding

## Done when

- Every advance is matched to a payoff
- No loan funds before the right to cancel ends
- No own-name loan funds without an investor commitment

## Carried over from

- clickclickclose/mini_corr_integration.py

Carried-over figures are unverified until checked against a current source.
