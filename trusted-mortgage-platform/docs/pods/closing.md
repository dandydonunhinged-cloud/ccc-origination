# Closing

| | |
|---|---|
| Key | `closing` |
| Status | planned |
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

## Pod before

- `disclosures`
- `submission`

Consumes:

- `loan.cleared_to_close`
- `disclosure.clock.cleared`

## Pod after

- `disclosures`
- `funding`
- `partners`
- `portal`

Emits:

- `closing.scheduled`
- `loan.closed`

## Finds its own faults

- Closings inside three days with an open item

## Corrects automatically

- A task is opened for each open item

## Weekly review

- Days from clear to close to closing

## Done when

- A loan cannot be marked closed with an open closing item
