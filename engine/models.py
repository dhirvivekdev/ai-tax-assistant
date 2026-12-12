"""
engine/models.py

Data contract for the tax engine. These models define the SHAPE of inputs and
outputs only — they contain NO tax logic and NO actual rates/limits. All slabs,
caps, the 87A rebate limit, surcharge thresholds, and the cess rate live in the
versioned rules module (e.g. engine/rules_ay2026_27.py) and are applied by the
calculator. Verify those numbers against incometax.gov.in for AY 2026-27.

Design notes:
- Money is `Decimal`, never float, to avoid rounding errors. Construct from strings
  (Decimal("50000")) or ints, never from float literals.
- TaxProfile = raw user inputs. The engine decides what's allowed (e.g. it caps 80C,
  computes the HRA exemption, ignores old-regime deductions when computing the new
  regime). The user supplies amounts invested/paid; the engine never trusts them as
  pre-capped.
- TaxBreakdown = a fully itemized result so the conversation layer can explain every
  line without doing any math of its own.

Scope for v1 (note these limits in the README):
- Resident individual taxpayer. NRI / RNOR rules are out of scope.
- Salary, house-property interest (self-occupied), and other-sources income.
  Capital gains and business/professional income are out of scope for v1.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field

ZERO = Decimal("0")


class _Input(BaseModel):
    """Base for every INPUT model: unknown field names are an error, not ignored.

    Pydantic's default is to drop fields it doesn't know. For tax inputs that is
    dangerous: a caller (or an LLM) sending `"basic": 1200000` instead of
    `"basic_salary"` would silently get tax computed on a zero salary. Rejecting the
    typo surfaces it, and the assistant can retry with the right name."""
    model_config = ConfigDict(extra="forbid")


class Regime(str, Enum):
    OLD = "old"
    NEW = "new"


class AgeCategory(str, Enum):
    """Old-regime basic exemption and a few deduction caps depend on age.
    The new regime does not vary by age, but the engine still needs this for the
    old-regime computation."""
    BELOW_60 = "below_60"
    SENIOR_60_TO_80 = "senior_60_to_80"        # senior citizen
    SUPER_SENIOR_80_PLUS = "super_senior_80_plus"  # super senior citizen


# --------------------------------------------------------------------------- #
# INPUT: TaxProfile and its components
# --------------------------------------------------------------------------- #

class SalaryIncome(_Input):
    """Raw salary components. Gross salary = basic + hra_received + other_allowances.
    The HRA *exemption* (old regime only) is computed by the engine from basic,
    hra_received, rent_paid_annual, and lives_in_metro — do not pre-compute it here."""
    basic_salary: Decimal = Field(default=ZERO, ge=0, description="Basic pay, plus dearness allowance if it counts for retirement benefits")
    hra_received: Decimal = Field(default=ZERO, ge=0)
    other_allowances: Decimal = Field(default=ZERO, ge=0, description="LTA, special allowance, bonuses, etc.")
    rent_paid_annual: Decimal = Field(default=ZERO, ge=0, description="Annual rent paid; used for HRA exemption (old regime)")
    lives_in_metro: bool = Field(default=False, description="True ONLY for Delhi, Mumbai, Kolkata or Chennai (AY 2026-27); other cities are false")


class HousePropertyIncome(_Input):
    """v1 handles self-occupied property home-loan interest only (deductible under
    section 24(b), subject to a cap the engine applies). Let-out property is a stretch."""
    home_loan_interest_self_occupied: Decimal = Field(default=ZERO, ge=0)


class OtherIncome(_Input):
    savings_account_interest: Decimal = Field(default=ZERO, ge=0, description="Feeds 80TTA/80TTB deduction in old regime")
    fixed_deposit_interest: Decimal = Field(default=ZERO, ge=0)
    other: Decimal = Field(default=ZERO, ge=0, description="Any other taxable income from other sources")


class Deductions(_Input):
    """Chapter VI-A deductions — relevant to the OLD regime. The user enters amounts
    actually invested/paid; the engine applies the statutory caps (e.g. 80C limit).
    When computing the NEW regime, the engine ignores these (only the standard
    deduction and a few specific items survive there)."""
    section_80c: Decimal = Field(default=ZERO, ge=0, description="PF, ELSS, LIC, PPF, principal repayment, etc. — engine caps it")
    section_80ccd_1b: Decimal = Field(default=ZERO, ge=0, description="Additional NPS contribution — separate cap")
    section_80d_self_family: Decimal = Field(default=ZERO, ge=0, description="Health insurance premium (self + family)")
    section_80d_parents: Decimal = Field(default=ZERO, ge=0, description="Health insurance premium for parents")
    parents_are_senior: bool = Field(default=False, description="Raises the 80D cap for the parents' portion")
    other_chapter_via: Decimal = Field(default=ZERO, ge=0, description="80E, 80G, 80U, etc. — keep simple in v1")


class TaxProfile(_Input):
    """Everything the engine needs to compute tax under either regime.
    This is what the conversation layer fills in by asking the user questions."""
    assessment_year: str = Field(default="2026-27", description="Drives which rules module is used")
    age_category: AgeCategory = AgeCategory.BELOW_60

    salary: SalaryIncome = Field(default_factory=SalaryIncome)
    house_property: HousePropertyIncome = Field(default_factory=HousePropertyIncome)
    other_income: OtherIncome = Field(default_factory=OtherIncome)
    deductions: Deductions = Field(default_factory=Deductions)

    # Taxes already paid — needed to turn "tax liability" into "refund or payable".
    tds_deducted: Decimal = Field(default=ZERO, ge=0, description="Total TDS deducted (Form 16 / Form 26AS)")
    advance_tax_paid: Decimal = Field(default=ZERO, ge=0, description="Advance tax / self-assessment tax already paid")


# --------------------------------------------------------------------------- #
# OUTPUT: TaxBreakdown and its components
# --------------------------------------------------------------------------- #

class DeductionLine(BaseModel):
    """One allowed deduction, showing both what was claimed and what the engine
    actually allowed after applying the cap — this transparency is the point."""
    label: str
    claimed: Decimal
    allowed: Decimal
    note: str = ""
    citation: str = Field(default="", description="Statutory provision behind this line")


class SlabComputation(BaseModel):
    """Tax contributed by a single slab — lets the LLM walk the user through it."""
    lower: Decimal
    upper: Decimal | None = Field(default=None, description="None means the top open-ended slab")
    rate_percent: Decimal
    income_in_slab: Decimal
    tax: Decimal


class TaxBreakdown(BaseModel):
    """A complete, itemized computation for ONE regime. The conversation layer reads
    this and explains it — it should never recompute or restate these numbers itself."""
    regime: Regime
    assessment_year: str

    gross_total_income: Decimal
    standard_deduction: Decimal
    deduction_lines: list[DeductionLine] = Field(default_factory=list)
    total_deductions: Decimal
    taxable_income: Decimal

    slabs: list[SlabComputation] = Field(default_factory=list)
    tax_before_rebate: Decimal
    rebate_87a: Decimal
    tax_after_rebate: Decimal
    surcharge: Decimal = ZERO
    surcharge_note: str = ""
    cess: Decimal = Field(default=ZERO, description="Health & education cess (rate applied by the engine)")
    total_tax: Decimal

    effective_rate_percent: Decimal = Field(default=ZERO, description="total_tax / gross_total_income * 100")
    citations: list[str] = Field(default_factory=list, description="Provisions applied in this computation")


class RegimeComparison(BaseModel):
    """Result of running the same profile through both regimes."""
    old_regime: TaxBreakdown
    new_regime: TaxBreakdown
    recommended: Regime
    tax_saved: Decimal = Field(description="Liability under the costlier regime minus the recommended one")
    note: str = ""
    explanation: str = Field(default="", description="Why this regime wins, built from the two breakdowns")
    citations: list[str] = Field(default_factory=list, description="Provisions behind the recommendation")


# --------------------------------------------------------------------------- #
# OUTPUT: filing requirements and a structured return draft
# --------------------------------------------------------------------------- #

class FilingStatus(str, Enum):
    ON_TIME = "on_time"            # on or before the section 139(1) due date
    BELATED = "belated"            # after the due date, within section 139(4) window
    WINDOW_CLOSED = "window_closed"


class FilingRequirements(BaseModel):
    """Whether, how and by when the user must file. Pure data derived from the
    profile and an explicit `as_of` date (the engine never reads the clock)."""
    assessment_year: str
    as_of: date
    filing_required: bool
    filing_required_reason: str
    itr_form: str
    itr_form_reason: str
    due_date: date
    belated_deadline: date
    status: FilingStatus
    late_fee_234f: Decimal = ZERO
    old_regime_available: bool
    regime_note: str = ""
    documents: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)


class ReturnLine(BaseModel):
    label: str
    amount: Decimal
    citation: str = ""


class ReturnSection(BaseModel):
    name: str
    lines: list[ReturnLine] = Field(default_factory=list)


class ReturnDraft(BaseModel):
    """A structured, ITR-shaped DRAFT built only from engine figures. It is a
    worksheet to review before filing on the e-filing portal, not a filed return."""
    assessment_year: str
    itr_form: str
    regime: Regime
    sections: list[ReturnSection]
    tax_liability: Decimal = Field(description="Tax + late fee (if any)")
    taxes_paid: Decimal
    net_payable: Decimal = Field(description="Positive = tax still to pay; zero if refund due")
    refund_due: Decimal
    filing: FilingRequirements
    warnings: list[str] = Field(default_factory=list)
    disclaimer: str = ""
