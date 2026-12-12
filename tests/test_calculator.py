"""
tests/test_calculator.py

Worked-example unit tests for the engine, both regimes. Every expected number here
is computed by hand from the AY 2026-27 rules in engine/rules_ay2026_27.py and the
slab arithmetic — NOT copied from the engine's own output. If a rule figure is later
corrected, these expectations must be re-derived by hand, which is the point.

⚠️  These expectations are only as correct as the rules module. Verify the rules
    against incometax.gov.in (see the header of rules_ay2026_27.py).
"""

from decimal import Decimal

import pytest

from engine import (
    AgeCategory,
    Regime,
    TaxProfile,
    calculate_tax,
)
from engine.models import Deductions, OtherIncome, SalaryIncome


def D(x):
    return Decimal(str(x))


def salaried(gross_basic_only):
    """Profile with all income as basic salary (keeps std-deduction logic simple)."""
    return TaxProfile(salary=SalaryIncome(basic_salary=D(gross_basic_only)))


# --------------------------------------------------------------------------- #
# NEW REGIME — slab arithmetic
# --------------------------------------------------------------------------- #

def test_new_regime_zero_income():
    bd = calculate_tax(TaxProfile(), Regime.NEW)
    assert bd.total_tax == D(0)
    assert bd.taxable_income == D(0)


def test_new_regime_headline_no_tax_up_to_12_75_lakh():
    """Budget 2025 headline: a salaried person earning ₹12.75 lakh pays no tax,
    because the ₹75,000 standard deduction brings taxable income to ₹12,00,000,
    which is fully covered by the 87A rebate."""
    bd = calculate_tax(salaried(1275000), Regime.NEW)
    assert bd.standard_deduction == D(75000)
    assert bd.taxable_income == D(1200000)
    assert bd.tax_before_rebate == D(60000)   # 5% of 4L + 10% of 4L = 20k + 40k
    assert bd.rebate_87a == D(60000)
    assert bd.total_tax == D(0)


def test_new_regime_taxable_12_lakh_exactly_rebated():
    """Taxable income exactly at the ₹12,00,000 rebate limit → tax fully rebated."""
    profile = TaxProfile(salary=SalaryIncome(basic_salary=D(1200000)))
    # Force taxable == 12L by removing the standard deduction effect: use other income.
    profile = TaxProfile(other_income=OtherIncome(other=D(1200000)))
    bd = calculate_tax(profile, Regime.NEW)
    assert bd.standard_deduction == D(0)       # no salary ⇒ no standard deduction
    assert bd.taxable_income == D(1200000)
    assert bd.tax_before_rebate == D(60000)
    assert bd.rebate_87a == D(60000)
    assert bd.total_tax == D(0)


def test_new_regime_taxable_13_lakh():
    """Just past the rebate limit, marginal relief is NOT in play (tax 75k far
    exceeds nothing-special). 0-4L nil, 4-8L 5%=20k, 8-12L 10%=40k, 12-13L 15%=15k
    → 75,000 + 4% cess = 78,000."""
    profile = TaxProfile(other_income=OtherIncome(other=D(1300000)))
    bd = calculate_tax(profile, Regime.NEW)
    assert bd.taxable_income == D(1300000)
    assert bd.tax_before_rebate == D(75000)
    assert bd.rebate_87a == D(0)
    assert bd.cess == D(3000)
    assert bd.total_tax == D(78000)


def test_new_regime_rebate_marginal_relief_just_above_limit():
    """At ₹12,10,000 taxable, normal tax = 61,500 (20k + 40k + 15% of the ₹10,000
    in the 12-16L band) but marginal relief caps the post-rebate tax at the income
    earned above ₹12L, i.e. ₹10,000 (plus 4% cess = ₹10,400)."""
    profile = TaxProfile(other_income=OtherIncome(other=D(1210000)))
    bd = calculate_tax(profile, Regime.NEW)
    assert bd.tax_before_rebate == D(61500)    # 20k + 40k + 15% of 10k
    assert bd.tax_after_rebate == D(10000)     # marginal relief
    assert bd.total_tax == D(10400)


def test_new_regime_taxable_24_lakh_top_of_25pct_band():
    """0-4 nil, 4-8 5%=20k, 8-12 10%=40k, 12-16 15%=60k, 16-20 20%=80k,
    20-24 25%=1,00,000 → 3,00,000 + 4% cess = 3,12,000."""
    profile = TaxProfile(other_income=OtherIncome(other=D(2400000)))
    bd = calculate_tax(profile, Regime.NEW)
    assert bd.tax_before_rebate == D(300000)
    assert bd.total_tax == D(312000)


def test_new_regime_surcharge_above_50_lakh():
    """Taxable ₹60,00,000: tax = 3,00,000 (to 24L) + 30% of 36L = 13,80,000.
    Surcharge 10% (>50L) = 1,38,000. Cess 4% of 15,18,000 = 60,720.
    Total = 15,78,720."""
    profile = TaxProfile(other_income=OtherIncome(other=D(6000000)))
    bd = calculate_tax(profile, Regime.NEW)
    assert bd.tax_before_rebate == D(1380000)
    assert bd.surcharge == D(138000)
    assert bd.cess == D(60720)
    assert bd.total_tax == D(1578720)


# --------------------------------------------------------------------------- #
# OLD REGIME — slab arithmetic, rebate, age
# --------------------------------------------------------------------------- #

def test_old_regime_taxable_5_lakh_fully_rebated():
    """Old-regime 87A: taxable income up to ₹5,00,000 → tax 12,500 fully rebated."""
    profile = TaxProfile(other_income=OtherIncome(other=D(500000)))
    bd = calculate_tax(profile, Regime.OLD)
    assert bd.taxable_income == D(500000)
    assert bd.tax_before_rebate == D(12500)    # 5% of (5L − 2.5L)
    assert bd.rebate_87a == D(12500)
    assert bd.total_tax == D(0)


def test_old_regime_taxable_10_lakh():
    """5% of 2.5L = 12,500; 20% of 5L = 1,00,000 → 1,12,500 + 4% cess = 1,17,000."""
    profile = TaxProfile(other_income=OtherIncome(other=D(1000000)))
    bd = calculate_tax(profile, Regime.OLD)
    assert bd.tax_before_rebate == D(112500)
    assert bd.total_tax == D(117000)


def test_old_regime_senior_higher_exemption():
    """Senior (60-80) basic exemption ₹3,00,000. Taxable ₹5,00,000 → 5% of 2L =
    10,000, fully rebated under 87A → total 0."""
    profile = TaxProfile(
        age_category=AgeCategory.SENIOR_60_TO_80,
        other_income=OtherIncome(other=D(500000)),
    )
    bd = calculate_tax(profile, Regime.OLD)
    assert bd.tax_before_rebate == D(10000)
    assert bd.total_tax == D(0)


def test_old_regime_super_senior_exemption_5_lakh():
    """Super senior (80+) basic exemption ₹5,00,000: no 5% band. Taxable ₹8,00,000
    → 20% of (8L − 5L) = 60,000 + 4% cess = 62,400."""
    profile = TaxProfile(
        age_category=AgeCategory.SUPER_SENIOR_80_PLUS,
        other_income=OtherIncome(other=D(800000)),
    )
    bd = calculate_tax(profile, Regime.OLD)
    assert bd.tax_before_rebate == D(60000)
    assert bd.total_tax == D(62400)


# --------------------------------------------------------------------------- #
# Deductions — caps and HRA
# --------------------------------------------------------------------------- #

def test_old_regime_80c_is_capped():
    """₹2,00,000 claimed under 80C is allowed only up to ₹1,50,000."""
    profile = TaxProfile(
        salary=SalaryIncome(basic_salary=D(1500000)),
        deductions=Deductions(section_80c=D(200000)),
    )
    bd = calculate_tax(profile, Regime.OLD)
    line = next(line for line in bd.deduction_lines if "80C" in line.label)
    assert line.claimed == D(200000)
    assert line.allowed == D(150000)


def test_hra_exemption_least_of_three_metro():
    """Basic 6L, HRA received 3L, rent 3.6L, metro:
        (a) 3,00,000 received
        (b) 50% of 6L = 3,00,000
        (c) rent − 10% basic = 3.6L − 60k = 3,00,000
    → exemption 3,00,000."""
    profile = TaxProfile(salary=SalaryIncome(
        basic_salary=D(600000),
        hra_received=D(300000),
        rent_paid_annual=D(360000),
        lives_in_metro=True,
    ))
    bd = calculate_tax(profile, Regime.OLD)
    hra_line = next(line for line in bd.deduction_lines if "HRA" in line.label)
    assert hra_line.allowed == D(300000)


def test_new_regime_ignores_hra_and_80c():
    """The new regime grants neither HRA exemption nor 80C — only the standard
    deduction. Same inputs, the new regime's only deduction line set is empty."""
    profile = TaxProfile(
        salary=SalaryIncome(
            basic_salary=D(600000), hra_received=D(300000),
            rent_paid_annual=D(360000), lives_in_metro=True,
        ),
        deductions=Deductions(section_80c=D(150000)),
    )
    bd = calculate_tax(profile, Regime.NEW)
    assert bd.deduction_lines == []
    assert bd.standard_deduction == D(75000)


def test_home_loan_interest_capped_old_regime():
    profile = TaxProfile(
        salary=SalaryIncome(basic_salary=D(2000000)),
    )
    profile.house_property.home_loan_interest_self_occupied = D(300000)
    bd = calculate_tax(profile, Regime.OLD)
    line = next(line for line in bd.deduction_lines if "24(b)" in line.label)
    assert line.allowed == D(200000)   # capped from 3L


def test_standard_deduction_not_given_without_salary():
    """No salary income ⇒ no standard deduction in either regime."""
    profile = TaxProfile(other_income=OtherIncome(fixed_deposit_interest=D(400000)))
    assert calculate_tax(profile, Regime.NEW).standard_deduction == D(0)
    assert calculate_tax(profile, Regime.OLD).standard_deduction == D(0)


# --------------------------------------------------------------------------- #
# Invariants that must hold for any profile
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("income", [0, 250000, 700000, 1275000, 2500000, 12000000])
@pytest.mark.parametrize("regime", [Regime.OLD, Regime.NEW])
def test_total_tax_never_negative(income, regime):
    profile = TaxProfile(salary=SalaryIncome(basic_salary=D(income)))
    bd = calculate_tax(profile, regime)
    assert bd.total_tax >= D(0)
    assert bd.taxable_income >= D(0)
    assert bd.tax_after_rebate >= D(0)


# --- rebate and surcharge edge cases ------------------------------------- #

def _salary_with_taxable(taxable: int, regime: Regime, age: str = "below_60") -> TaxProfile:
    """Salary that lands exactly on `taxable` after the standard deduction."""
    std = 75000 if regime is Regime.NEW else 50000
    return TaxProfile.model_validate({"age_category": age, "salary": {"basic_salary": str(taxable + std)}})


@pytest.mark.parametrize("regime, taxable, expected", [
    # Old regime has no marginal relief on 87A: 12,500 + 200 = 12,700, plus 4% cess.
    (Regime.OLD, 501000, 13210),
    # 50L: tax at threshold 10,80,000 + 10,000 extra income = 10,90,000, plus cess.
    (Regime.NEW, 5010000, 1133600),
    # 1Cr: threshold tax 25,80,000 + 10% surcharge = 28,38,000; + 10,000; plus cess.
    (Regime.NEW, 10010000, 2961920),
    # 2Cr: threshold tax 55,80,000 + 15% = 64,17,000; + 10,000; plus cess.
    (Regime.NEW, 20010000, 6684080),
    # Old regime 5Cr: threshold tax 1,48,12,500 + 25% = 1,85,15,625; + 10,000; plus cess.
    (Regime.OLD, 50010000, 19266650),
])
def test_threshold_tax(regime, taxable, expected):
    assert calculate_tax(_salary_with_taxable(taxable, regime), regime).total_tax == D(expected)


@pytest.mark.parametrize("regime", [Regime.OLD, Regime.NEW])
@pytest.mark.parametrize("age", ["below_60", "senior_60_to_80", "super_senior_80_plus"])
@pytest.mark.parametrize("threshold", [500000, 1200000, 5000000, 10000000, 20000000, 50000000])
def test_earning_more_never_lowers_tax(regime, age, threshold):
    taxes = [
        calculate_tax(_salary_with_taxable(threshold + step, regime, age), regime).total_tax
        for step in (-10000, -100, 0, 100, 10000, 100000, 1000000)
    ]
    assert taxes == sorted(taxes)


# Regression from the first live model run: the model sent "basic" instead of
# "basic_salary", pydantic silently dropped it, and tax was computed on ₹0.

@pytest.mark.parametrize("bad", [
    {"salary": {"basic": 1200000}},
    {"deductions": {"80c": 150000}},
    {"salary_income": {"basic_salary": 1200000}},
])
def test_unknown_input_fields_are_rejected_not_ignored(bad):
    from pydantic import ValidationError
    from engine import TaxProfile

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        TaxProfile.model_validate(bad)
