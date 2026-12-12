# Agents and partners

| | |
|---|---|
| Key | `partners` |
| Status | partial |
| Working with neighbours by | 2027-05-01 |
| Layer | respiratory |
| Section | shared |

## Purpose

Agent accounts, referrals, free analysis tools and listings.

## Scope

- Partner accounts with referral codes and sign-in by emailed link
- Referrals become leads; the partner must confirm the person asked to be contacted
- Referred-loan status view: stage names only, and only once the borrower agrees to share
- Analysis tools: payment, DSCR, maximum purchase price, fix-and-flip
- Agent-entered listings
- MLS connector, off until a membership exists
- No referral fees: RESPA section 8

## Pod before

- `closing`
- `crm`
- `funding`
- `intake`
- `submission`

Consumes:

- `lead.created`
- `loan.application.started`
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

- Orphan referrals are re-submitted to the CRM, three times at most

## Weekly review

- Referrals and funded loans by partner
- Referrals that never reached the CRM

## Done when

- An agent sees the status of every loan they referred, and no others
- No loan detail beyond the stage name is ever shown to a partner
