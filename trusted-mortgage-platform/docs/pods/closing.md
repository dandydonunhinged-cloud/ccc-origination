# Closing

| | |
|---|---|
| Key | `closing` |
| Status | partial |
| Working with neighbours by | 2027-04-10 |
| Layer | respiratory |
| Section | shared |

## Purpose

Closing details through recording.

## Scope

- Title and insurance contacts
- Cash to close
- Closing-document checklist
- Recording
- Wire verification and change detection
- Closing-date gating by the disclosure clock
- Texas home equity closing location
- Right-to-cancel end date

## Pod before

- `disclosures`
- `intake`
- `submission`

Consumes:

- `loan.cleared_to_close`
- `disclosure.clock.cleared`
- `loan.ended`

## Pod after

- `disclosures`
- `funding`
- `partners`
- `portal`
- `reporting`

Emits:

- `closing.scheduled`
- `loan.closed`

## Finds its own faults

- Closings inside three days with an open item
- Loans closed over 30 days without a recording

## Corrects automatically

- A task is opened for each open item
- A recording follow-up task is opened
- A closing scheduled before the earliest legal date is taken off the calendar

## Weekly review

- Days from clear to close to closing
- Unrecorded loans

## Done when

- A loan cannot be marked closed with an open closing item
- Funds cannot be released before the right to cancel ends
