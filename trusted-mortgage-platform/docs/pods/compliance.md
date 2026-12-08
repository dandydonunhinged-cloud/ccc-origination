# Compliance gate

| | |
|---|---|
| Key | `compliance` |
| Status | partial |
| Working with neighbours by | 2026-12-16 |
| Layer | brain |
| Section | shared |

## Purpose

One place that answers: may we contact this person, and may we take this loan here.

## Scope

- Consent and opt-out records
- Do-not-contact and quiet-hours rules
- State and licence gating by loan section
- Versioned disclosure and consent wording
- Attorney-approved text only: nothing here is self-edited
- Still to add: do-not-call list lookup, per-state zone tables beyond Texas, counsel review of the hours

## Pod before

- `access`
- `crm`
- `outreach`

Consumes:

- `lead.created`
- `outreach.unsubscribed`
- `company.settings.changed`

## Pod after

- `outreach`
- `prospecting`

Emits:

- `contact.suppressed`

## Finds its own faults

- Messages sent to a suppressed contact
- Leads in the pipeline for a switched-off market

## Corrects automatically

- Queued messages to suppressed contacts are cancelled
- Mis-routed leads are moved to hold

## Weekly review

- Opt-out rate by channel and sequence
- Rule changes published by regulators, for review

## Done when

- An opt-out stops every channel within one dispatch cycle
