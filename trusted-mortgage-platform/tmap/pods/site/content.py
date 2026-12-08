"""What the public site says, as data.

DRAFT COPY for counsel review. Program descriptions are general by design: no rates, APRs,
payments, down-payment amounts or terms appear here, because stating any of them triggers
advertising disclosure rules. Do not add them. Copy is written in plain words for borrowers.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Program:
    key: str
    section: str  # investor | commercial | consumer; also the lead form's segment
    title: str
    summary: str
    audience: tuple[str, ...]      # who it is for
    how_it_works: tuple[str, ...]
    uses: tuple[str, ...]          # typical uses
    calculators: tuple[str, ...]   # keys from calc.CALCULATORS
    purpose: str                   # pre-fills the lead form's purpose

    @property
    def segment(self) -> str:
        return self.section

    @property
    def path(self) -> str:
        return f"/programs/{self.key}"


@dataclass(frozen=True)
class Section:
    key: str       # same as the lead segment
    path: str
    title: str
    intro: str
    points: tuple[str, ...]


SECTIONS: tuple[Section, ...] = (
    Section("investor", "/investor", "Loans for real estate investors",
            "Financing for people who buy, renovate, rent and sell residential investment property. "
            "Most of these loans look at the property and the deal first.",
            ("Business-purpose loans on non-owner-occupied property",
             "Programs for holding rentals and for short-term renovation projects",
             "Talk to a person who works with investors every day")),
    Section("commercial", "/commercial", "Loans for commercial and multifamily property",
            "Financing for apartment buildings, mixed-use property and smaller commercial buildings.",
            ("Business-purpose loans on non-owner-occupied property",
             "Review of the property income and the borrower together",
             "We match the deal to the right kind of lender")),
    Section("consumer", "/home-loans", "Home loans",
            "Financing to buy or refinance a home you will live in.",
            ("Conventional, FHA, VA and jumbo loans",
             "A plain-language walk through your options",
             "Questions answered before you decide anything")),
)
SECTION_BY_KEY = {s.key: s for s in SECTIONS}
SECTION_BY_PATH = {s.path: s for s in SECTIONS}

PROGRAMS: tuple[Program, ...] = (
    # -- investor ----------------------------------------------------------------------------------
    Program(
        "dscr-rental", "investor", "DSCR rental loans",
        "DSCR loans qualify on the property's rent rather than personal income.",
        ("Investors buying or refinancing a rental property",
         "Self-employed borrowers and people with several properties",
         "Borrowers who want the property to carry the loan"),
        ("The lender compares the property's rent with its monthly housing payment.",
         "That comparison is the debt service coverage ratio, or DSCR.",
         "Personal income is usually not the main test, though credit, reserves and the property still matter.",
         "Our DSCR calculator shows where a deal might land before you apply."),
        ("Buying a rental property", "Refinancing a rental", "Pulling cash out of a rental you own"),
        ("dscr", "payment"), "dscr"),
    Program(
        "fix-and-flip", "investor", "Fix and flip loans",
        "Short-term financing to buy a property, renovate it and sell it.",
        ("Investors who renovate and resell",
         "Value-add buyers who plan to refinance after the work",
         "Borrowers who need to move quickly on a purchase"),
        ("The loan is based on the property's cost, the renovation plan and its expected value after repairs.",
         "Renovation money is often released in stages as work is finished.",
         "Payments are commonly interest only until the loan is repaid from a sale or a refinance.",
         "The lender reviews the budget, the plan and your experience."),
        ("Buying a property that needs work", "Funding a renovation", "Exiting by sale or by refinancing"),
        ("fix-and-flip",), "fix_and_flip"),
    Program(
        "bridge", "investor", "Bridge loans",
        "Short-term financing that covers the gap between a purchase and a longer-term loan or a sale.",
        ("Investors who need to close before permanent financing is ready",
         "Owners of properties that are being repositioned or leased up",
         "Borrowers with a clear plan to repay"),
        ("A bridge loan is short term and is repaid by a sale or a refinance.",
         "The lender looks at the property, the plan to repay and the borrower.",
         "Terms and payment structure depend on the lender that funds the loan."),
        ("Closing quickly on a purchase", "Holding a property while it is stabilized",
         "Refinancing out of a short-term loan"),
        ("payment", "cash-to-close"), "bridge"),
    Program(
        "portfolio-blanket", "investor", "Portfolio and blanket loans",
        "One loan that covers several rental properties.",
        ("Investors who own or are buying several rentals",
         "Borrowers who want fewer loans to manage",
         "Owners who want to restructure what they have"),
        ("Several properties are pledged together under a single loan.",
         "The lender reviews each property and the portfolio as a whole.",
         "Rent from the properties is usually the main source of repayment."),
        ("Consolidating several loans into one", "Buying a group of rentals together",
         "Refinancing a portfolio"),
        ("dscr", "payment"), "blanket"),
    Program(
        "short-term-rental", "investor", "Short-term rental loans",
        "Financing for vacation and short-term rental properties, where income comes from nightly stays.",
        ("Owners and buyers of vacation rentals",
         "Hosts who list on rental platforms",
         "Investors whose income is seasonal"),
        ("Lenders that offer this program may use projected or past short-term rental income to size the loan.",
         "A market study or income history is often requested.",
         "Our DSCR calculator can be used with your own income estimate."),
        ("Buying a vacation rental", "Refinancing a short-term rental", "Moving from long-term to short-term rental"),
        ("dscr", "payment"), "str"),
    # -- commercial --------------------------------------------------------------------------------
    Program(
        "multifamily-5plus", "commercial", "Multifamily loans for five or more units",
        "Financing for apartment buildings of five or more units.",
        ("Owners and buyers of apartment buildings", "Investors moving from small rentals to larger buildings",
         "Operators who want to refinance or renovate"),
        ("The property's income and expenses are the starting point for the lender.",
         "The lender also reviews the borrower, the building's condition and the market.",
         "Different lenders and programs apply depending on the size and condition of the building."),
        ("Buying an apartment building", "Refinancing an existing building", "Funding renovation of a building"),
        ("dscr", "payment"), "multifamily"),
    Program(
        "mixed-use", "commercial", "Mixed-use property loans",
        "Financing for buildings that combine shops or offices with apartments.",
        ("Owners of buildings with a storefront and apartments above",
         "Investors buying small urban or main-street buildings"),
        ("The lender reviews both the commercial and the residential income.",
         "Programs differ on how much of the building can be commercial.",
         "Property condition and leases are reviewed."),
        ("Buying a mixed-use building", "Refinancing a mixed-use building"),
        ("dscr", "payment"), "mixed_use"),
    Program(
        "small-balance-commercial", "commercial", "Small-balance commercial loans",
        "Financing for smaller commercial buildings such as retail, office and light industrial.",
        ("Investors and business owners buying smaller commercial buildings",
         "Owners refinancing a commercial building"),
        ("The lender reviews the property's income, its condition and the borrower.",
         "Owner-occupied and investment properties are treated differently, and we will ask how the building is used.",
         "We match the deal to a lender that works with this size of loan."),
        ("Buying a small commercial building", "Refinancing a commercial building"),
        ("payment", "cash-to-close"), "small_balance"),
    # -- consumer ----------------------------------------------------------------------------------
    Program(
        "conventional", "consumer", "Conventional loans",
        "Home loans that are not backed by a government agency.",
        ("Buyers and homeowners with established credit", "People buying a primary home, a second home or refinancing"),
        ("Many conventional loans follow guidelines set by Fannie Mae or Freddie Mac.",
         "The lender looks at income, credit, assets and the property.",
         "Mortgage insurance may be required if you borrow a large share of the home's value."),
        ("Buying a home", "Refinancing to change a loan or take cash out"),
        ("payment", "cash-to-close"), "conventional"),
    Program(
        "fha", "consumer", "FHA loans",
        "Home loans insured by the Federal Housing Administration.",
        ("First-time buyers", "Buyers with less cash saved or a credit history that is still being built"),
        ("The Federal Housing Administration insures the loan, which lets lenders approve a wider range of borrowers.",
         "FHA loans have their own property standards and mortgage insurance requirements.",
         "The home must be your primary residence."),
        ("Buying a first home", "Refinancing an existing FHA loan"),
        ("payment", "cash-to-close"), "fha"),
    Program(
        "va", "consumer", "VA loans",
        "Home loans backed by the Department of Veterans Affairs for eligible veterans and service members.",
        ("Eligible veterans, active-duty service members and some surviving spouses",),
        ("You need a Certificate of Eligibility, which we can help you request.",
         "The VA backs part of the loan, and a funding fee may apply unless you are exempt.",
         "The home must be your primary residence."),
        ("Buying a home", "Refinancing a home loan"),
        ("payment", "cash-to-close"), "va"),
    Program(
        "jumbo", "consumer", "Jumbo loans",
        "Home loans for amounts above the limits that apply to conventional loans sold to Fannie Mae and Freddie Mac.",
        ("Buyers of higher-priced homes", "Borrowers with strong credit and reserves"),
        ("The conforming loan limit is set each year by the Federal Housing Finance Agency.",
         "Lenders usually review income, credit and savings more closely on larger loans.",
         "Guidelines vary from lender to lender."),
        ("Buying a higher-priced home", "Refinancing a larger loan"),
        ("payment", "cash-to-close"), "jumbo"),
)
PROGRAM_BY_KEY = {p.key: p for p in PROGRAMS}


def programs_in(section: str) -> list[Program]:
    return [p for p in PROGRAMS if p.section == section]
