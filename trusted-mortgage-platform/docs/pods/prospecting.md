# Prospecting

| | |
|---|---|
| Key | `prospecting` |
| Status | partial |
| Working with neighbours by | 2026-12-24 |
| Layer | respiratory |
| Section | shared |

## Purpose

Lead farming: finds likely borrowers from property and owner records.

## Scope

- Property-data connector with file import as the fallback
- Prospect filters and saved searches
- De-duplication against contacts
- Residential consumer, investor and commercial lists
- Still to add: a live property-data connector, prospect outreach sequences, skip tracing

## Pod before

- `compliance`

Consumes:

- `contact.suppressed`

## Pod after

- `crm`
- `outreach`

Emits:

- `prospect.identified`

## Finds its own faults

- Imports that stopped part-way
- Prospects duplicated against existing contacts

## Corrects automatically

- Interrupted imports resume from the last row
- Duplicates are merged

## Weekly review

- Lead yield by list and filter
- Data source freshness

## Done when

- An imported list becomes prospects, each one de-duplicated and suppressible
