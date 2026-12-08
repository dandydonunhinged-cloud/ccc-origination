# Kernel

| | |
|---|---|
| Key | `kernel` |
| Status | built |
| Working with neighbours by | 2026-12-06 |
| Layer | memory+nervous |
| Section | shared |

## Purpose

The backbone every pod plugs into: records, audit log, durable events with retry, tasks, self-checks, automatic correction and the weekly review.

## Scope

- Company, user, setting and audit records
- Event bus with per-subscriber retry and dead letters
- Task records
- Fault records and escalation
- Weekly optimization runs
- Still to add: database migrations, field encryption, document storage, job scheduling

## Pod before



Consumes:



## Pod after



Emits:

- `system.fault.escalated`

## Finds its own faults

- Deliveries stalled for over an hour
- Deliveries that failed every retry

## Corrects automatically

- Stalled deliveries are re-dispatched

## Weekly review

- Delivery counts, failure counts and average handling time per pod
- Faults corrected automatically versus escalated
- Dependencies behind the latest release

## Done when

- A failing handler is retried and never blocks other pods
- A fault is corrected or lands as a task for a person exactly once
