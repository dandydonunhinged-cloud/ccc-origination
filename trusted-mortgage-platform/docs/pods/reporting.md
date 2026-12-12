# Regulatory reporting (HMDA)

| | |
|---|---|
| Key | `reporting` |
| Status | partial |
| Working with neighbours by | 2027-05-08 |
| Layer | memory+nervous |
| Section | shared |

## Purpose

HMDA data for every application the company decides as the lender.

## Scope

- Reportable or not, by channel and dwelling
- Applicant demographics as given, kept apart
- Final action taken with denial reasons
- Completeness check
- Review export by year

## Pod before

- `closing`
- `funding`
- `intake`

Consumes:

- `loan.application.started`
- `loan.closed`
- `loan.funded`
- `loan.ended`

## Pod after



Emits:



## Finds its own faults

- Files that ended with no action recorded
- Reportable records missing data

## Corrects automatically

- A task is opened

## Weekly review

- Actions taken
- Share of applicants not providing race

## Done when

- Every reportable application has complete data within 30 days of its final action
