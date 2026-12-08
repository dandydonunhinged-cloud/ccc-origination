# Lender and product data

| | |
|---|---|
| Key | `lenders` |
| Status | partial |
| Working with neighbours by | 2027-01-16 |
| Layer | memory+nervous |
| Section | shared |

## Purpose

The verified table of lenders, products, guidelines, rate sheets and compensation.

## Scope

- Lenders, products and guideline tiers
- State eligibility
- Rate sheets with effective dates
- Compensation by channel
- Verified-on date and source for every row
- Still to add: rate-sheet parsing, guideline document capture, the verification screen in /admin

## Pod before



Consumes:



## Pod after

- `pricing`

Emits:

- `lenders.guideline.changed`
- `rates.published`

## Finds its own faults

- Guideline rows not verified in 90 days
- Rate sheets past their effective window

## Corrects automatically

- Stale rows are blocked from lender-ready files until re-verified

## Weekly review

- Rows due for re-verification
- Lenders with new programs to review

## Done when

- No unverified row can reach a lender-ready package

## Carried over from

- mortgage-deals/wholesale_lenders_master.json
- clickclickclose-api/LENDER_ROUTING_MATRIX.json
- mortgage-deals/products.py

Carried-over figures are unverified until checked against a current source.
