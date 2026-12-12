# CRM and lead pipeline

| | |
|---|---|
| Key | `crm` |
| Status | partial |
| Working with neighbours by | 2026-12-12 |
| Layer | memory+nervous |
| Section | shared |

## Purpose

Contacts, leads, scoring, routing and follow-up tasks.

## Scope

- Contact and lead records
- Lead scoring
- Routing by state and loan section
- First-contact and refer-out tasks
- Lead stages with allowed moves
- Still to add: notes and history, prospect and reply handling, referral attribution

## Pod before

- `capture`
- `funding`
- `intake`
- `outreach`
- `partners`
- `portal`
- `postclose`
- `prospecting`

Consumes:

- `lead.captured`
- `prospect.identified`
- `outreach.replied`
- `partner.referral.submitted`
- `borrower.message.sent`
- `client.opportunity`
- `loan.ended`
- `loan.funded`

## Pod after

- `compliance`
- `intake`
- `outreach`
- `partners`

Emits:

- `lead.created`
- `lead.stage.changed`

## Finds its own faults

- New leads with no follow-up task
- First-contact tasks past due

## Corrects automatically

- Missing follow-up tasks are created

## Weekly review

- Conversion by score band, to re-fit the scoring weights
- Time to first contact

## Done when

- A captured lead has a contact, a score, a route and a task within seconds
- A public form can never overwrite an existing contact

## Carried over from

- mortgage-deals/distribution/lead_scoring_bot.py
- ccc-origination corpus: phase-3-first-contact

Carried-over figures are unverified until checked against a current source.
