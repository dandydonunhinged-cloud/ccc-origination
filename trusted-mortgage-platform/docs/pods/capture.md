# Lead capture

| | |
|---|---|
| Key | `capture` |
| Status | built |
| Working with neighbours by | 2026-12-06 |
| Layer | respiratory |
| Section | shared |

## Purpose

Takes inbound leads from any public channel and publishes them once.

## Scope

- Public lead endpoint
- Input validation and phone and email normalization
- Consent recorded with wording version
- Duplicate and bot suppression
- Still to add: rate limiting, embeddable form and rate widget, referral links

## Pod before



Consumes:



## Pod after

- `crm`

Emits:

- `lead.captured`

## Finds its own faults

- Accepted submissions that never produced an event

## Corrects automatically

- Missing events are published

## Weekly review

- Submissions by source and outcome

## Done when

- A submitted form becomes exactly one lead.captured event
- A repeat submission inside ten minutes creates nothing new
