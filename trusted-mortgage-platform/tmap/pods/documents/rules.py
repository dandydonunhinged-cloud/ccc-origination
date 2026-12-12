"""What each loan file must collect, and what can be read from each kind of document.

Pure data and pure functions: no database. The checklist depends on the section, loan type,
purpose, the parties (person or entity, employment) and each property (bought or owned, rented,
rehab, units). Lender-specific extras are added when a lender is chosen.
"""
from __future__ import annotations

from dataclasses import dataclass

# fact types: money (whole cents after parsing), date (YYYY-MM-DD), int, text
DOC_TYPES: dict[str, dict] = {
    "photo_id": {"label": "Government photo ID", "scope": "person",
                 "facts": {"full_name": "text", "expiration_date": "date"}},
    "bank_statement": {"label": "Bank statements, two most recent months", "scope": "person", "count": 2,
                       "facts": {"account_holder": "text", "institution": "text", "account_last4": "text",
                                 "statement_end_date": "date", "ending_balance": "money"}},
    "entity_formation": {"label": "Articles of organization or incorporation", "scope": "entity",
                         "facts": {"entity_name": "text", "formation_state": "text", "formation_date": "date"}},
    "operating_agreement": {"label": "Operating agreement showing ownership", "scope": "entity",
                            "facts": {"entity_name": "text"}},
    "ein_letter": {"label": "IRS EIN letter", "scope": "entity", "facts": {"entity_name": "text"}},
    "good_standing": {"label": "Certificate of good standing", "scope": "entity",
                      "facts": {"entity_name": "text", "issue_date": "date"}},
    "track_record": {"label": "Investment track record (properties bought, sold, held)", "scope": "person",
                     "facts": {"deals_last_36_months": "int"}},
    "purchase_contract": {"label": "Signed purchase contract", "scope": "property",
                          "facts": {"purchase_price": "money", "closing_date": "date", "buyer_name": "text"}},
    "lease": {"label": "Current lease", "scope": "property",
              "facts": {"monthly_rent": "money", "lease_start": "date", "lease_end": "date"}},
    "rent_roll": {"label": "Current rent roll", "scope": "property",
                  "facts": {"total_monthly_rent": "money", "units": "int", "occupied_units": "int"}},
    "t12": {"label": "Trailing twelve months operating statement", "scope": "property",
            "facts": {"gross_income": "money", "operating_expenses": "money", "net_operating_income": "money"}},
    "rehab_budget": {"label": "Rehab budget and scope of work", "scope": "property",
                     "facts": {"total_budget": "money"}},
    "insurance_quote": {"label": "Hazard insurance quote or declarations page", "scope": "property",
                        "facts": {"annual_premium": "money"}},
    "tax_bill": {"label": "Property tax bill or certificate", "scope": "property",
                 "facts": {"annual_taxes": "money", "tax_year": "int"}},
    "payoff_statement": {"label": "Mortgage payoff statement", "scope": "property",
                         "facts": {"payoff_amount": "money", "good_through": "date"}},
    "pay_stub": {"label": "Pay stubs covering the last 30 days", "scope": "person",
                 "facts": {"employer": "text", "pay_date": "date", "ytd_gross": "money"}},
    "w2": {"label": "W-2s for the last two years", "scope": "person", "count": 2,
           "facts": {"employer": "text", "tax_year": "int", "wages": "money"}},
    "tax_return": {"label": "Personal tax returns, last two years", "scope": "person", "count": 2,
                   "facts": {"tax_year": "int", "adjusted_gross_income": "money"}},
    "business_tax_return": {"label": "Business tax returns, last two years", "scope": "person", "count": 2,
                            "facts": {"tax_year": "int", "net_income": "money"}},
    "ytd_pnl": {"label": "Year-to-date profit and loss", "scope": "person",
                "facts": {"period_end": "date", "net_income": "money"}},
    "va_coe": {"label": "VA certificate of eligibility", "scope": "person", "facts": {"full_name": "text"}},
    "passport": {"label": "Passport and visa", "scope": "person",
                 "facts": {"full_name": "text", "expiration_date": "date"}},
    # Pulled by staff, never asked of the borrower: hidden from the portal.
    "credit_report": {"label": "Tri-merge credit report", "scope": "person", "staff_only": True,
                      "facts": {"report_date": "date", "middle_score": "int", "monthly_debt_payments": "money"}},
    "gift_letter": {"label": "Signed gift letter and proof of transfer", "scope": "person",
                    "facts": {"donor_name": "text", "relationship": "text", "amount": "money"}},
    "letter_of_explanation": {"label": "Letter of explanation", "scope": "person",
                              "facts": {"subject": "text", "event_date": "date"}},
}


def staff_only(code: str) -> bool:
    return bool(DOC_TYPES.get(code, {}).get("staff_only"))

# A confirmed fact that replaces a stated figure in pricing: (doc type, fact) -> property field.
PROPERTY_TARGETS = {
    ("lease", "monthly_rent"): "monthly_rent",
    ("rent_roll", "total_monthly_rent"): "monthly_rent",
    ("tax_bill", "annual_taxes"): "annual_taxes",
    ("insurance_quote", "annual_premium"): "annual_insurance",
    ("purchase_contract", "purchase_price"): "purchase_price",
    ("rehab_budget", "total_budget"): "rehab_budget",
    ("payoff_statement", "payoff_amount"): "existing_liens",
}

RENTAL_TYPES = {"dscr", "foreign_national", "multifamily", "mixed_use", "small_balance_commercial"}
REHAB_TYPES = {"fix_flip", "bridge", "blanket"}
COMMERCIAL_TYPES = {"multifamily", "mixed_use", "small_balance_commercial"}


@dataclass(frozen=True)
class Item:
    code: str
    reason: str
    party_index: int | None = None     # index into the parties list given
    property_index: int | None = None  # index into the properties list given
    required: bool = True

    @property
    def label(self) -> str:
        return DOC_TYPES[self.code]["label"]

    @property
    def count(self) -> int:
        return DOC_TYPES[self.code].get("count", 1)


def build_checklist(*, section: str, loan_type: str | None, purpose: str | None, parties: list, properties: list) -> list[Item]:
    """`parties` and `properties` are objects with the intake fields (role, employment, citizenship;
    owned, units, rehab_budget_cents, occupancy). Returns items in a stable order without duplicates."""
    items: list[Item] = []
    people = [(i, p) for i, p in enumerate(parties) if p.role in ("borrower", "co_borrower", "guarantor")]
    entities = [(i, p) for i, p in enumerate(parties) if p.role == "entity"]
    borrowers = [(i, p) for i, p in people if p.role in ("borrower", "co_borrower")]
    signers = [(i, p) for i, p in people if p.role == "guarantor"] or borrowers

    for i, p in (people if section == "consumer" else signers):
        if (p.citizenship or "") == "foreign_national":
            items.append(Item("passport", "foreign national identification", party_index=i))
        else:
            items.append(Item("photo_id", "identity of each person who signs", party_index=i))
    # Assets: down payment, closing costs and reserves are verified from statements.
    for i, p in (people if section == "consumer" else signers):
        items.append(Item("bank_statement", "funds to close and reserves", party_index=i))

    for i, e in entities:
        items += [Item("entity_formation", "the borrowing entity exists", party_index=i),
                  Item("operating_agreement", "who owns and may sign for the entity", party_index=i),
                  Item("ein_letter", "the entity's tax ID", party_index=i),
                  Item("good_standing", "the entity is in good standing", party_index=i)]

    if section != "consumer" and loan_type in REHAB_TYPES:
        for i, p in signers:
            items.append(Item("track_record", "experience sets leverage on rehab loans", party_index=i,
                              required=False))

    for j, prop in enumerate(properties):
        if purpose == "purchase" and not prop.owned:
            items.append(Item("purchase_contract", "price and terms of the purchase", property_index=j))
        # Any lien on a property securing the loan is paid off at closing, whatever the purpose.
        if prop.owned and (purpose in ("refinance", "cash_out") or getattr(prop, "existing_liens_cents", None)):
            items.append(Item("payoff_statement", "the lien being paid off", property_index=j,
                              required=bool(getattr(prop, "existing_liens_cents", None))))
        if section != "consumer":
            if loan_type in COMMERCIAL_TYPES or (prop.units or 1) >= 5:
                items += [Item("rent_roll", "income from every unit", property_index=j),
                          Item("t12", "operating history", property_index=j)]
            elif loan_type in RENTAL_TYPES:
                items.append(Item("lease", "rent supports the payment", property_index=j,
                                  required=prop.owned))  # a purchase may not have a tenant yet
            if loan_type in REHAB_TYPES and (prop.rehab_budget_cents or 0) > 0:
                items.append(Item("rehab_budget", "what the rehab funds pay for", property_index=j))
        items += [Item("insurance_quote", "insurance in the payment", property_index=j),
                  Item("tax_bill", "taxes in the payment", property_index=j)]

    if section == "consumer":
        for i, p in borrowers:
            kind = ((p.employment or {}).get("type") or "").lower()
            if kind in ("self_employed", "self-employed", "1099", "business_owner"):
                items += [Item("tax_return", "two years of self-employment income", party_index=i),
                          Item("business_tax_return", "two years of business income", party_index=i),
                          Item("ytd_pnl", "current-year income", party_index=i)]
            else:
                items += [Item("pay_stub", "current income", party_index=i),
                          Item("w2", "two years of wage history", party_index=i)]
        for i, p in borrowers:
            items.append(Item("credit_report", "credit history and debts", party_index=i))
        if loan_type == "va":
            for i, p in borrowers[:1]:
                items.append(Item("va_coe", "VA entitlement", party_index=i))

    seen, out = set(), []
    for it in items:
        k = (it.code, it.party_index, it.property_index)
        if k not in seen:
            seen.add(k)
            out.append(it)
    return out


def extraction_prompt(code: str, text: str) -> tuple[str, str]:
    """System and user prompts asking for this document type's facts as JSON."""
    spec = DOC_TYPES[code]
    fields = "\n".join(f'- "{name}": {kind}' for name, kind in spec["facts"].items())
    system = ("You read mortgage loan documents and return facts as JSON. Use only what the document says. "
              "For each fact return {\"value\": ..., \"quote\": \"the few words it came from\"}, or null if the "
              "document does not state it. Money as a plain number like 2150.00. Dates as YYYY-MM-DD. "
              "Never return full account numbers, Social Security numbers or tax IDs: last four digits only.")
    user = (f"Document type: {spec['label']}\nFacts to return:\n{fields}\n\n"
            f"Return one JSON object with exactly those keys.\n\nDocument text:\n{text}")
    return system, user
