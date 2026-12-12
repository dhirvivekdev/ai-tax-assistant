"""
engine/rules_ay2026_27.py

VERSIONED TAX RULES — Assessment Year 2026-27 (Financial Year 2025-26).

================================ READ THIS FIRST ===============================
These figures are encoded as DATA, not scattered magic numbers, so that moving to
a new assessment year is a new `rules_ayXXXX_XX.py` file plus new tests — never a
rewrite of the calculator.

⚠️  VERIFY EVERY NUMBER IN THIS FILE against an authoritative source before relying
    on it. Tax slabs, the 87A rebate limit, the standard deduction, surcharge
    thresholds and the cess rate change yearly and differ between regimes.

    Primary source : https://incometax.gov.in
    Budget basis   : Union Budget 2025 (presented 01 Feb 2025), which overhauled
                     the NEW regime for FY 2025-26 / AY 2026-27.

    The values below reflect the Budget 2025 announcements to the best of the
    author's knowledge. They are CONFIDENCE-FLAGGED, not certified. Each block
    notes what to confirm. Do not treat this as tax advice — see README.
===============================================================================

Money is `Decimal` throughout. Never introduce float here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from .models import AgeCategory, Regime

ASSESSMENT_YEAR = "2026-27"
FINANCIAL_YEAR = "2025-26"


def D(x: str | int) -> Decimal:
    """Decimal constructor guard — keeps every literal in this file a string/int,
    never a float, so we never inherit binary-float rounding error."""
    return Decimal(x)


# --------------------------------------------------------------------------- #
# Slab structure
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Slab:
    """A single income band. `upper=None` marks the top, open-ended band.
    `rate_percent` is a whole-number percentage (e.g. 5 means 5%)."""
    lower: Decimal
    upper: Decimal | None
    rate_percent: Decimal


# --------------------------------------------------------------------------- #
# NEW REGIME — default regime under section 115BAC for AY 2026-27.
# VERIFY: Budget 2025 revised slabs. Standard deduction ₹75,000 (salaried).
#         Full 87A rebate for total income up to ₹12,00,000 (rebate up to ₹60,000),
#         which — stacked with the ₹75,000 standard deduction — is the headline
#         "no tax up to ₹12.75 lakh salary" figure.
# --------------------------------------------------------------------------- #

NEW_REGIME_SLABS: list[Slab] = [
    Slab(D(0),        D(400000),  D(0)),
    Slab(D(400000),   D(800000),  D(5)),
    Slab(D(800000),   D(1200000), D(10)),
    Slab(D(1200000),  D(1600000), D(15)),
    Slab(D(1600000),  D(2000000), D(20)),
    Slab(D(2000000),  D(2400000), D(25)),
    Slab(D(2400000),  None,       D(30)),
]

NEW_REGIME_STANDARD_DEDUCTION = D(75000)
NEW_REGIME_87A_INCOME_LIMIT = D(1200000)   # total income up to which full rebate applies
NEW_REGIME_87A_MAX_REBATE = D(60000)       # cap on the rebate amount


# --------------------------------------------------------------------------- #
# OLD REGIME — opt-in. Slabs unchanged for several years; basic exemption depends
# on age. VERIFY exemption thresholds and that the old regime still exists in this
# form for AY 2026-27.
#   below 60      : exemption ₹2,50,000
#   senior 60-80  : exemption ₹3,00,000
#   super senior  : exemption ₹5,00,000
#   87A rebate    : total income up to ₹5,00,000 → rebate up to ₹12,500
#   standard ded. : ₹50,000 (salaried)
# --------------------------------------------------------------------------- #

OLD_REGIME_STANDARD_DEDUCTION = D(50000)
OLD_REGIME_87A_INCOME_LIMIT = D(500000)
OLD_REGIME_87A_MAX_REBATE = D(12500)

_OLD_BASIC_EXEMPTION: dict[AgeCategory, Decimal] = {
    AgeCategory.BELOW_60: D(250000),
    AgeCategory.SENIOR_60_TO_80: D(300000),
    AgeCategory.SUPER_SENIOR_80_PLUS: D(500000),
}


def old_regime_slabs(age_category: AgeCategory) -> list[Slab]:
    """Old-regime slabs with the age-appropriate basic exemption.
    Above the exemption the structure is the same for all ages:
        exemption..5,00,000  → 5%
        5,00,000..10,00,000  → 20%
        10,00,000..          → 30%
    For super-seniors the 5% band collapses (exemption already ₹5,00,000)."""
    exemption = _OLD_BASIC_EXEMPTION[age_category]
    slabs: list[Slab] = [Slab(D(0), exemption, D(0))]
    if exemption < D(500000):
        slabs.append(Slab(exemption, D(500000), D(5)))
    slabs.append(Slab(D(500000), D(1000000), D(20)))
    slabs.append(Slab(D(1000000), None, D(30)))
    return slabs


# --------------------------------------------------------------------------- #
# Chapter VI-A deduction caps (OLD regime). VERIFY each cap.
# --------------------------------------------------------------------------- #

CAP_80C = D(150000)                 # 80C / 80CCC / 80CCD(1) combined ceiling
CAP_80CCD_1B = D(50000)             # additional NPS, over and above 80C
CAP_80D_SELF_BELOW_60 = D(25000)    # health insurance: self+family, non-senior
CAP_80D_SELF_SENIOR = D(50000)      # health insurance: self+family, self is senior
CAP_80D_PARENTS_BELOW_60 = D(25000)
CAP_80D_PARENTS_SENIOR = D(50000)
CAP_80TTA = D(10000)                # savings-account interest, age < 60
CAP_80TTB = D(50000)               # savings + deposit interest, senior citizen

# Section 24(b) — interest on home loan for a SELF-OCCUPIED property (OLD regime).
CAP_HOME_LOAN_INTEREST_SELF_OCCUPIED = D(200000)

# HRA exemption ceiling — % of basic salary. Metro vs non-metro.
HRA_METRO_PERCENT = D(50)
HRA_NON_METRO_PERCENT = D(40)
HRA_RENT_MINUS_BASIC_PERCENT = D(10)   # rent paid in excess of 10% of basic


# --------------------------------------------------------------------------- #
# Surcharge — applies to the income-tax (before cess), for BOTH regimes, on high
# total incomes. Marginal relief applies and is handled by the calculator.
# VERIFY thresholds and the new-regime cap.
#   > ₹50 lakh   : 10%
#   > ₹1 crore   : 15%
#   > ₹2 crore   : 25%
#   > ₹5 crore   : 37%   (OLD regime only)
# Under section 115BAC the NEW regime surcharge is CAPPED AT 25% — the 37% band
# does not apply there.
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class SurchargeBand:
    income_above: Decimal     # surcharge applies when total income exceeds this
    rate_percent: Decimal


SURCHARGE_BANDS: list[SurchargeBand] = [
    SurchargeBand(D(5000000),  D(10)),
    SurchargeBand(D(10000000), D(15)),
    SurchargeBand(D(20000000), D(25)),
    SurchargeBand(D(50000000), D(37)),
]

NEW_REGIME_SURCHARGE_MAX_RATE = D(25)   # 115BAC caps surcharge at 25%


# --------------------------------------------------------------------------- #
# Health & Education Cess — on (income-tax + surcharge), both regimes.
# VERIFY: 4% for AY 2026-27.
# --------------------------------------------------------------------------- #

CESS_PERCENT = D(4)


# --------------------------------------------------------------------------- #
# Convenience bundles the calculator consumes, so it stays rules-agnostic.
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class RegimeRules:
    regime: Regime
    standard_deduction: Decimal
    rebate_income_limit: Decimal
    rebate_max: Decimal
    surcharge_bands: list[SurchargeBand]
    surcharge_max_rate: Decimal | None   # None = no cap (old regime)
    cess_percent: Decimal
    rebate_marginal_relief: bool = False   # 87A relief just above the limit


def new_regime_rules() -> RegimeRules:
    return RegimeRules(
        regime=Regime.NEW,
        standard_deduction=NEW_REGIME_STANDARD_DEDUCTION,
        rebate_income_limit=NEW_REGIME_87A_INCOME_LIMIT,
        rebate_max=NEW_REGIME_87A_MAX_REBATE,
        surcharge_bands=SURCHARGE_BANDS,
        surcharge_max_rate=NEW_REGIME_SURCHARGE_MAX_RATE,
        cess_percent=CESS_PERCENT,
        rebate_marginal_relief=True,   # new regime only (proviso to section 87A)
    )


def old_regime_rules() -> RegimeRules:
    return RegimeRules(
        regime=Regime.OLD,
        standard_deduction=OLD_REGIME_STANDARD_DEDUCTION,
        rebate_income_limit=OLD_REGIME_87A_INCOME_LIMIT,
        rebate_max=OLD_REGIME_87A_MAX_REBATE,
        surcharge_bands=SURCHARGE_BANDS,
        surcharge_max_rate=None,
        cess_percent=CESS_PERCENT,
    )


# --------------------------------------------------------------------------- #
# Rule citations — the statutory provision behind each line the engine emits, so
# every recommendation can say WHY. Strings only; no logic. Section numbers are
# under the Income-tax Act, 1961, which still governs AY 2026-27 (the Income-tax
# Act, 2025 applies from 1 April 2026, i.e. from AY 2027-28 — VERIFY before moving
# to the next year's rules module).
# --------------------------------------------------------------------------- #

CITATIONS: dict[str, str] = {
    "new_regime": "Section 115BAC(1A): new regime slabs; it is the default regime",
    "old_regime": "Opt-out of section 115BAC(1A); slabs per the First Schedule, Finance Act",
    "std_deduction": "Section 16(ia): standard deduction from salary",
    "hra": "Section 10(13A) read with Rule 2A: HRA exemption (old regime)",
    "home_loan": "Section 24(b): interest on a self-occupied home loan (old regime)",
    "rebate_87a": "Section 87A: rebate for resident individuals with total income within the limit",
    "surcharge": "Finance Act (First Schedule, Part III): surcharge on income-tax; capped at 25% under 115BAC",
    "cess": "Finance Act: 4% Health & Education Cess on tax plus surcharge",
    "rounding": "Section 288B: tax rounded to the nearest ten rupees",
    "80C": "Section 80C: PF, ELSS, PPF, LIC, principal repayment etc. (old regime)",
    "80CCD(1B)": "Section 80CCD(1B): additional NPS contribution (old regime)",
    "80D": "Section 80D: health-insurance premium (old regime)",
    "80TTA": "Section 80TTA: savings-account interest (old regime, below 60)",
    "80TTB": "Section 80TTB: deposit interest for senior citizens (old regime)",
    "other_via": "Chapter VI-A: other deductions (80E, 80G, 80U ...)",
}


# --------------------------------------------------------------------------- #
# Filing rules — AY 2026-27. VERIFY ON incometax.gov.in: these were confirmed
# from secondary sources (ClearTax, Bajaj Finserv, Business Today, taxguru, Dec
# 2026), not from the notified forms.
# --------------------------------------------------------------------------- #

# Individuals filing ITR-1 / ITR-2 (no business income, no audit): original due
# date under section 139(1). (ITR-3 / ITR-4 non-audit cases get 31 Aug 2026 —
# out of scope, this engine does not handle business income.)
FILING_DUE_DATE = date(2026, 7, 31)

# Belated return under section 139(4): last date.
BELATED_RETURN_DEADLINE = date(2026, 12, 31)

# Section 234F late fee for a return filed after the due date.
LATE_FEE_234F_UP_TO_5L = D(1000)
LATE_FEE_234F_ABOVE_5L = D(5000)
LATE_FEE_INCOME_THRESHOLD = D(500000)

# ITR-1 (Sahaj) is open to resident individuals with total income up to ₹50 lakh
# and no capital gains / business income (v1 scope has neither).
ITR1_TOTAL_INCOME_LIMIT = D(5000000)

# Section 115BAC(6): a salaried individual's choice of the OLD regime must be made
# in a return filed on or before the section 139(1) due date. A belated return
# is therefore treated as new-regime. ONE tribunal bench has ruled otherwise in a
# Form 10-IE context and benches disagree — flag as "likely", not certain.

DOCUMENT_CHECKLIST: list[str] = [
    "PAN and Aadhaar (linked)",
    "Form 16 from each employer (Part A and Part B)",
    "Form 26AS / Annual Information Statement (AIS) / TIS - match TDS and interest income",
    "Bank statements or interest certificates (savings and fixed deposits)",
    "Investment proofs for 80C / 80CCD(1B) / 80D (old regime only)",
    "Rent receipts and landlord PAN if annual rent exceeds Rs 1 lakh (HRA, old regime)",
    "Home-loan interest certificate (section 24(b), old regime)",
    "Bank account number and IFSC for any refund (must be pre-validated)",
]
