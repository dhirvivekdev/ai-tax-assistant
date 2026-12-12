"""
tests/test_filing.py

Filing requirements, the return draft, rule citations and the explanation text. The
`as_of` date is always passed in, so none of these tests depend on today's date.
"""

from datetime import date
from decimal import Decimal as D

from engine import (
    FilingStatus,
    Regime,
    TaxProfile,
    compare_regimes,
    filing_requirements,
    prepare_return,
    suggest_deductions,
    calculate_tax,
)
from engine.models import Deductions, HousePropertyIncome, SalaryIncome

ON_TIME = date(2026, 7, 15)
BELATED = date(2026, 12, 12)
CLOSED = date(2027, 1, 15)


def salaried(basic: int, **kw) -> TaxProfile:
    return TaxProfile(salary=SalaryIncome(basic_salary=D(basic)), **kw)


# --- who must file --------------------------------------------------------- #

def test_filing_required_when_income_exceeds_basic_exemption():
    f = filing_requirements(salaried(1275000), Regime.NEW, ON_TIME)
    assert f.filing_required
    assert "exceeds the basic exemption" in f.filing_required_reason


def test_filing_not_required_below_exemption_but_refund_hint_with_tds():
    f = filing_requirements(salaried(250000, tds_deducted=D(3000)), Regime.NEW, ON_TIME)
    # 2.5L salary - 50,000 standard deduction = 2L, under the 2.5L exemption
    assert not f.filing_required
    assert "refund" in f.filing_required_reason


def test_filing_test_ignores_80c():
    """Section 139(1) looks at income BEFORE Chapter VI-A: 80C cannot get you out of filing."""
    p = salaried(400000, deductions=Deductions(section_80c=D(150000)))
    assert filing_requirements(p, Regime.OLD, ON_TIME).filing_required


# --- which form ------------------------------------------------------------ #

def test_itr1_up_to_50_lakh_and_itr2_above():
    assert filing_requirements(salaried(2000000), Regime.NEW, ON_TIME).itr_form.startswith("ITR-1")
    assert filing_requirements(salaried(6000000), Regime.NEW, ON_TIME).itr_form == "ITR-2"


# --- deadlines, late fee, regime availability ------------------------------ #

def test_on_time_has_no_fee_and_old_regime_open():
    f = filing_requirements(salaried(1500000), Regime.OLD, ON_TIME)
    assert f.status is FilingStatus.ON_TIME
    assert f.late_fee_234f == 0
    assert f.old_regime_available


def test_due_date_itself_is_still_on_time():
    assert filing_requirements(salaried(1500000), Regime.NEW, date(2026, 7, 31)).status is FilingStatus.ON_TIME


def test_belated_fee_5000_above_5_lakh_and_old_regime_closed():
    f = filing_requirements(salaried(1500000), Regime.NEW, BELATED)
    assert f.status is FilingStatus.BELATED
    assert f.late_fee_234f == 5000
    assert not f.old_regime_available
    assert "115BAC(6)" in f.regime_note


def test_belated_fee_1000_up_to_5_lakh():
    f = filing_requirements(salaried(450000), Regime.NEW, BELATED)
    assert f.late_fee_234f == 1000


def test_no_late_fee_when_filing_not_required():
    f = filing_requirements(salaried(250000), Regime.NEW, BELATED)
    assert f.late_fee_234f == 0


def test_window_closed_after_31_dec():
    f = filing_requirements(salaried(1500000), Regime.NEW, CLOSED)
    assert f.status is FilingStatus.WINDOW_CLOSED
    assert any("window ended" in w for w in f.warnings)


# --- return draft ---------------------------------------------------------- #

def test_return_draft_refund_when_tds_exceeds_tax():
    p = salaried(1275000, tds_deducted=D(40000))
    d = prepare_return(p, Regime.NEW, ON_TIME)
    assert d.tax_liability == 0
    assert d.refund_due == 40000
    assert d.net_payable == 0


def test_return_draft_net_payable_and_late_fee_included():
    p = salaried(1500000, tds_deducted=D(100000))
    bd = calculate_tax(p, Regime.NEW)
    d = prepare_return(p, Regime.NEW, BELATED)
    assert d.tax_liability == bd.total_tax + 5000
    assert d.net_payable == bd.total_tax + 5000 - 100000
    assert d.refund_due == 0


def test_return_draft_uses_engine_figures_not_its_own():
    p = salaried(1500000)
    bd = calculate_tax(p, Regime.NEW)
    d = prepare_return(p, Regime.NEW, ON_TIME)
    totals = {l.label: l.amount for s in d.sections for l in s.lines}
    assert totals["Taxable income"] == bd.taxable_income
    assert totals["Total tax (rounded)"] == bd.total_tax


def test_old_regime_after_due_date_warns():
    d = prepare_return(salaried(1500000), Regime.OLD, BELATED)
    assert "Old regime requested" in d.warnings[0]


def test_return_draft_says_interest_not_computed():
    d = prepare_return(salaried(1500000), Regime.NEW, ON_TIME)
    assert any("234B" in w for w in d.warnings)
    assert "not certified" in d.disclaimer


# --- citations and explanation --------------------------------------------- #

def test_every_deduction_line_cites_its_section():
    p = TaxProfile(
        salary=SalaryIncome(basic_salary=D(1000000), hra_received=D(300000), rent_paid_annual=D(240000),
                            lives_in_metro=True),
        deductions=Deductions(section_80c=D(150000), section_80ccd_1b=D(50000), section_80d_self_family=D(20000)),
        house_property=HousePropertyIncome(home_loan_interest_self_occupied=D(150000)),
    )
    bd = calculate_tax(p, Regime.OLD)
    assert bd.deduction_lines
    assert all(line.citation for line in bd.deduction_lines)
    assert any("Section 80C" in c for c in bd.citations)
    assert any("87A" in c for c in bd.citations) is False   # no rebate at this income


def test_new_regime_breakdown_cites_115bac_and_87a():
    bd = calculate_tax(salaried(1275000), Regime.NEW)
    assert any("115BAC" in c for c in bd.citations)
    assert any("87A" in c for c in bd.citations)


def test_comparison_explains_itself_with_engine_numbers():
    cmp = compare_regimes(salaried(1275000))
    assert cmp.recommended is Regime.NEW
    assert "87A" in cmp.explanation
    assert f"₹{cmp.new_regime.total_tax:,}" in cmp.explanation
    assert cmp.citations


def test_old_regime_win_is_explained_by_deductions():
    p = TaxProfile(
        salary=SalaryIncome(basic_salary=D(1500000), hra_received=D(600000), rent_paid_annual=D(540000),
                            lives_in_metro=True),
        deductions=Deductions(section_80c=D(150000), section_80ccd_1b=D(50000), section_80d_self_family=D(25000)),
        house_property=HousePropertyIncome(home_loan_interest_self_occupied=D(200000)),
    )
    cmp = compare_regimes(p)
    assert cmp.recommended is Regime.OLD
    assert "deductions" in cmp.explanation


# --- suggestions ----------------------------------------------------------- #

def test_suggestions_carry_citation_and_regime_scope():
    out = suggest_deductions(salaried(1000000))
    assert out
    assert all(s.citation and s.applies_to == "old regime only" for s in out)
    assert all("old regime" in s.message for s in out if s.section in {"80C", "80CCD(1B)"})


def test_hra_prompt_when_hra_but_no_rent():
    p = TaxProfile(salary=SalaryIncome(basic_salary=D(800000), hra_received=D(200000)))
    assert any(s.section == "HRA exemption" for s in suggest_deductions(p))


def test_home_loan_headroom_suggestion():
    p = TaxProfile(salary=SalaryIncome(basic_salary=D(800000)),
                   house_property=HousePropertyIncome(home_loan_interest_self_occupied=D(120000)))
    s = next(x for x in suggest_deductions(p) if x.section == "24(b)")
    assert s.headroom == 80000


def test_itr1_lists_the_disqualifiers_it_cannot_check():
    f = filing_requirements(salaried(1500000), Regime.NEW, ON_TIME)
    assert any("company director" in w for w in f.warnings)
