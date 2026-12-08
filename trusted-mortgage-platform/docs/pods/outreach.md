# Outreach

| | |
|---|---|
| Key | `outreach` |
| Status | partial |
| Working with neighbours by | 2026-12-20 |
| Layer | respiratory |
| Section | shared |

## Purpose

Email and text sequences to leads and prospects, with replies routed back to the CRM.

## Scope

- Email and SMS connectors with a sandbox mode
- Sequences and templates
- Send windows and throttling
- Reply and bounce handling
- Still to add: live email and SMS connectors with their webhooks, prospect sequences, open tracking

## Pod before

- `compliance`
- `crm`
- `postclose`
- `prospecting`

Consumes:

- `lead.created`
- `prospect.identified`
- `contact.suppressed`
- `lead.stage.changed`

## Pod after

- `compliance`
- `crm`

Emits:

- `outreach.sent`
- `outreach.replied`
- `outreach.unsubscribed`

## Finds its own faults

- Messages queued past their send window
- Bounce or complaint rate over threshold

## Corrects automatically

- Stuck messages are re-queued
- A sequence over the complaint threshold is paused

## Weekly review

- Open, reply and opt-out rate by template
- Best send time by segment

## Done when

- A new lead gets step one of its sequence
- A reply stops the sequence and opens a task

## Carried over from

- mortgage-deals/distribution/email_sequence_bot.py

Carried-over figures are unverified until checked against a current source.
