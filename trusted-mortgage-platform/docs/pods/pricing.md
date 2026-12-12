# Eligibility and pricing

| | |
|---|---|
| Key | `pricing` |
| Status | partial |
| Working with neighbours by | 2027-01-30 |
| Layer | brain |
| Section | shared |

## Purpose

For every product: pass, fail or exception on each guideline, with the reason and a price.

## Scope

- One calculation library: DSCR, PITIA, LTV, LTC, ARV ratios, reserves, DTI
- Eligibility with reasons
- Rate and compensation estimate by channel
- Multi-property and cross-collateral sizing

## Pod before

- `documents`
- `intake`
- `lenders`

Consumes:

- `loan.application.completed`
- `lenders.guideline.changed`
- `rates.published`
- `document.fact.verified`

## Pod after

- `disclosures`
- `documents`
- `underwriting_consumer`
- `underwriting_investor`

Emits:

- `loan.priced`

## Finds its own faults

- Reference deals whose answers changed
- Loans priced on superseded rate sheets

## Corrects automatically

- Affected loans are re-priced and the change is logged

## Weekly review

- Estimate versus the lender's actual terms

## Done when

- Every reference deal returns its known correct answer

## Carried over from

- clickclickclose-api/routing_engine.py
- clickclickclose/qualification_engine.py

Carried-over figures are unverified until checked against a current source.
