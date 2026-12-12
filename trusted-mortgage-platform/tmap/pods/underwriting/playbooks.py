"""When a lender condition is predicted, which stage it blocks, and what satisfies it.

Wording for each condition is in playbook_text.TEXT (carried over from the old system). This file adds
behaviour: `applies(ctx)` returns the reason the condition is expected on this file, or None.
"submission" conditions must be satisfied before the package goes to a lender; "closing" ones are
ordered or collected before closing and do not hold the package back.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from tmap.pods.underwriting.playbook_text import TEXT

RENT_BASED = {"dscr", "multifamily", "mixed_use", "small_balance_commercial", "foreign_national"}
HEAVY_REHAB_SHARE = 0.5  # rehab above half the as-is value is often treated as construction


@dataclass
class Ctx:
    loan: object
    parties: list
    props: list
    verified: dict


@dataclass(frozen=True)
class Playbook:
    code: str
    stage: str                       # submission | closing
    applies: Callable[[Ctx], str | None]
    satisfied_by: tuple[str, ...] = ()  # document codes; any one accepted (or each listed in all_of) satisfies
    all_of: bool = False
    third_party: bool = False        # ordered from an appraiser, title company and so on; a person marks it

    @property
    def title(self) -> str:
        from tmap.pods.underwriting.consumer_playbooks import text_for
        return text_for(self.code)["title"]


def _rehab(c: Ctx):
    return [p for p in c.props if p.rehab_budget_cents]


def _heavy(c: Ctx):
    return [p for p in _rehab(c) if p.as_is_value_cents and
            p.rehab_budget_cents > HEAVY_REHAB_SHARE * p.as_is_value_cents]


def _bought(c: Ctx):
    return [p for p in c.props if not p.owned]


def _entities(c: Ctx):
    return [p for p in c.parties if p.role == "entity"]


def _rent_based(c: Ctx) -> bool:
    return c.loan.loan_type in RENT_BASED


PLAYBOOKS: dict[str, Playbook] = {p.code: p for p in [
    Playbook("bank_statements", "submission", satisfied_by=("bank_statement",),
             applies=lambda c: "funds to close and reserves are verified from statements"),
    Playbook("entity_docs", "submission", all_of=True,
             satisfied_by=("entity_formation", "operating_agreement", "ein_letter", "good_standing"),
             applies=lambda c: "the borrower is an entity" if _entities(c) else None),
    Playbook("purchase_contract", "submission", satisfied_by=("purchase_contract",),
             applies=lambda c: f"{len(_bought(c))} property(ies) being bought"
             if c.loan.purpose == "purchase" and _bought(c) else None),
    Playbook("lease", "submission", satisfied_by=("lease", "rent_roll"),
             applies=lambda c: "the loan is sized on rent" if _rent_based(c) else None),
    Playbook("rehab_scope", "submission", satisfied_by=("rehab_budget",),
             applies=lambda c: f"rehab is planned on {len(_rehab(c))} property(ies)" if _rehab(c) else None),
    Playbook("construction_contract", "submission", third_party=True,
             applies=lambda c: "rehab is more than half the as-is value on "
             f"{len(_heavy(c))} property(ies); lenders often treat that as construction" if _heavy(c) else None),
    Playbook("builder_license", "submission", third_party=True,
             applies=lambda c: "a contractor will do heavy rehab" if _heavy(c) else None),
    Playbook("rent_comps", "closing", third_party=True,
             applies=lambda c: "the appraiser's rent schedule must support the rent used" if _rent_based(c) else None),
    Playbook("arv_comps", "closing", third_party=True,
             applies=lambda c: "the loan is sized on after-repair value"
             if any(p.after_repair_value_cents for p in c.props) else None),
    Playbook("appraisal", "closing", third_party=True, applies=lambda c: "every property securing the loan"),
    Playbook("title_commitment", "closing", third_party=True, applies=lambda c: "every property securing the loan"),
    Playbook("flood_cert", "closing", third_party=True, applies=lambda c: "every property securing the loan"),
    Playbook("insurance", "closing", satisfied_by=("insurance_quote",),
             applies=lambda c: "hazard insurance on every property"),
    Playbook("survey", "closing", third_party=True,
             applies=lambda c: "land or commercial property"
             if any((p.property_type or "") in ("land", "commercial", "mixed_use") for p in c.props)
             or c.loan.section == "commercial" else None),
]}

assert set(PLAYBOOKS) | {"other"} == set(TEXT), "every playbook text has behaviour, and the reverse"


def predict(ctx: Ctx) -> list[tuple[Playbook, str]]:
    out = []
    for pb in PLAYBOOKS.values():
        reason = pb.applies(ctx)
        if reason:
            out.append((pb, reason))
    return out
