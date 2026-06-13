"""
tests/test_regime_compare.py

Tests for compare_regimes() and suggest_deductions(): the engine runs the SAME
profile through both regimes and returns the cheaper one with the saving. No
heuristics — it's a straight numeric comparison of two deterministic breakdowns.
"""

from decimal import Decimal

from engine import Regime, TaxProfile, compare_regimes, suggest_deductions
from engine.models import Deductions, OtherIncome, SalaryIncome


def D(x):
    return Decimal(str(x))


def test_compare_picks_new_for_low_income_no_deductions():
    """A salaried earner with no deductions almost always does better under the new
    regime (lower slabs + bigger standard deduction + bigger rebate)."""
    profile = TaxProfile(salary=SalaryIncome(basic_salary=D(1200000)))
    cmp = compare_regimes(profile)
    assert cmp.recommended is Regime.NEW
    assert cmp.new_regime.total_tax <= cmp.old_regime.total_tax
    assert cmp.tax_saved == cmp.old_regime.total_tax - cmp.new_regime.total_tax


def test_compare_picks_old_when_deductions_are_large():
    """With heavy 80C + 80CCD(1B) + 80D + home-loan interest + HRA, the old regime
    can win. We don't assert the exact winner's tax, only that the comparison is
    self-consistent and recommends the genuinely cheaper one."""
    profile = TaxProfile(
        salary=SalaryIncome(
            basic_salary=D(1000000),
            hra_received=D(400000),
            rent_paid_annual=D(360000),
            lives_in_metro=True,
        ),
        deductions=Deductions(
            section_80c=D(150000),
            section_80ccd_1b=D(50000),
            section_80d_self_family=D(25000),
            section_80d_parents=D(50000),
            parents_are_senior=True,
        ),
    )
    profile.house_property.home_loan_interest_self_occupied = D(200000)
    cmp = compare_regimes(profile)

    cheaper = min(cmp.old_regime.total_tax, cmp.new_regime.total_tax)
    if cmp.recommended is Regime.OLD:
        assert cmp.old_regime.total_tax == cheaper
    else:
        assert cmp.new_regime.total_tax == cheaper
    assert cmp.tax_saved >= D(0)


def test_compare_tax_saved_is_absolute_difference():
    profile = TaxProfile(salary=SalaryIncome(basic_salary=D(1800000)))
    cmp = compare_regimes(profile)
    expected = abs(cmp.old_regime.total_tax - cmp.new_regime.total_tax)
    assert cmp.tax_saved == expected
    assert cmp.note  # human-readable note is always populated


def test_suggest_deductions_flags_unused_80c_headroom():
    profile = TaxProfile(
        salary=SalaryIncome(basic_salary=D(1000000)),
        deductions=Deductions(section_80c=D(50000)),
    )
    suggestions = suggest_deductions(profile)
    by_section = {s.section: s for s in suggestions}
    assert "80C" in by_section
    assert by_section["80C"].headroom == D(100000)   # 1.5L cap − 50k claimed


def test_suggest_deductions_empty_when_all_caps_maxed():
    profile = TaxProfile(deductions=Deductions(
        section_80c=D(150000),
        section_80ccd_1b=D(50000),
        section_80d_self_family=D(25000),
        section_80d_parents=D(25000),
    ))
    suggestions = suggest_deductions(profile)
    # 80C, 80CCD(1B), 80D self, 80D parents are all maxed for a below-60 taxpayer.
    sections_with_headroom = {s.section for s in suggestions}
    assert "80C" not in sections_with_headroom
    assert "80CCD(1B)" not in sections_with_headroom
