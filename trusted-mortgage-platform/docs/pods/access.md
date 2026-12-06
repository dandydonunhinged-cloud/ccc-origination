# Access and admin console

| | |
|---|---|
| Key | `access` |
| Status | planned |
| Working with neighbours by | 2026-12-12 |
| Layer | memory+nervous |
| Section | shared |

## Purpose

Staff sign-in, roles and the screens staff work in.

## Scope

- Password sign-in with a second factor
- Roles and per-record permissions
- Protection against forged requests
- Admin screens: leads, tasks, faults, weekly reviews, settings
- Markets switched on by state and loan section

## Pod before



Consumes:



## Pod after

- `compliance`

Emits:

- `company.settings.changed`

## Finds its own faults

- Accounts with no second factor
- Sessions past expiry still active

## Corrects automatically

- Expired sessions are revoked

## Weekly review

- Failed sign-in patterns
- Screens by load time

## Done when

- The owner can sign in, work a lead and close its task
- Every change shows in the audit log
