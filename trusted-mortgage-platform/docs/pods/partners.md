# Agents and partners

| | |
|---|---|
| Key | `partners` |
| Status | planned |
| Working with neighbours by | 2027-05-01 |
| Layer | respiratory |
| Section | shared |

## Purpose

Agent accounts, referrals, free analysis tools and listings.

## Scope

- Agent accounts and referral links
- Referred-loan status view
- Analysis tools
- Agent-entered listings
- MLS connector, off until a membership exists

## Pod before

- `closing`
- `funding`
- `submission`

Consumes:

- `loan.submitted`
- `loan.cleared_to_close`
- `loan.closed`
- `loan.funded`

## Pod after

- `crm`

Emits:

- `partner.referral.submitted`

## Finds its own faults

- Referrals with no matching lead

## Corrects automatically

- Orphan referrals are re-submitted to the CRM

## Weekly review

- Referrals and funded loans by partner

## Done when

- An agent sees the status of every loan they referred, and no others
