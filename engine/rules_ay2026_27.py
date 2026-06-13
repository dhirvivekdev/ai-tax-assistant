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


def new_regime_rules() -> RegimeRules:
    return RegimeRules(
        regime=Regime.NEW,
        standard_deduction=NEW_REGIME_STANDARD_DEDUCTION,
        rebate_income_limit=NEW_REGIME_87A_INCOME_LIMIT,
        rebate_max=NEW_REGIME_87A_MAX_REBATE,
        surcharge_bands=SURCHARGE_BANDS,
        surcharge_max_rate=NEW_REGIME_SURCHARGE_MAX_RATE,
        cess_percent=CESS_PERCENT,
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
