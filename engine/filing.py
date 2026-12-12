"""
engine/filing.py

Filing requirements and a structured return draft. Still pure: the engine never reads
the clock, so "today" is an explicit `as_of` argument, and every figure comes from
`calculate_tax` or the versioned rules module.

Public API:
    filing_requirements(profile, regime, as_of) -> FilingRequirements
    prepare_return(profile, regime, as_of)      -> ReturnDraft

Design choices worth understanding:
- "Must I file?" (section 139(1)) looks at income BEFORE Chapter VI-A deductions and
  compares it with the basic exemption. We use the lowest (old-regime, age-based)
  exemption, i.e. the conservative reading: telling someone they need not file when
  they must is worse than the reverse.
- The old regime is only offered when the return is filed by the section 139(1) due
  date (section 115BAC(6)). After that, `old_regime_available` is False and
  `prepare_return` warns if the old regime is requested anyway.
- Interest under sections 234A/B/C is NOT computed (it needs payment dates). The
  draft says so explicitly rather than quietly under-reporting.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from . import rules_ay2026_27 as rules
from .calculator import (
    _gross_salary,
    _gross_total_income,
    _home_loan_line,
    _hra_exemption,
    calculate_tax,
)
from .models import (
    FilingRequirements,
    FilingStatus,
    Regime,
    ReturnDraft,
    ReturnLine,
    ReturnSection,
    TaxProfile,
)

ZERO = Decimal("0")

DISCLAIMER = (
    "Educational draft, not certified tax advice and not a filed return. Check every "
    "figure against Form 16, Form 26AS and AIS, then file on incometax.gov.in."
)


def _income_for_filing_test(profile: TaxProfile) -> Decimal:
    """Income as section 139(1) sees it: after the standard deduction, HRA exemption
    and home-loan interest, but BEFORE Chapter VI-A (80C etc.)."""
    old = rules.old_regime_rules()
    std = min(old.standard_deduction, _gross_salary(profile))
    home_loan = _home_loan_line(profile)
    return max(
        ZERO,
        _gross_total_income(profile)
        - std
        - _hra_exemption(profile)
        - (home_loan.allowed if home_loan else ZERO),
    )


def filing_requirements(profile: TaxProfile, regime: Regime, as_of: date) -> FilingRequirements:
    breakdown = calculate_tax(profile, regime)
    total_income = breakdown.taxable_income

    # ---- must the user file? -------------------------------------------------
    exemption = rules.old_regime_slabs(profile.age_category)[0].upper
    assert exemption is not None
    test_income = _income_for_filing_test(profile)
    warnings: list[str] = []
    if test_income > exemption:
        required = True
        reason = (f"Income before Chapter VI-A deductions (₹{test_income:,}) exceeds the basic "
                  f"exemption limit (₹{exemption:,}).")
    elif profile.tds_deducted > ZERO:
        required = False
        reason = (f"Income (₹{test_income:,}) is within the basic exemption limit (₹{exemption:,}), "
                  "so filing is not mandatory. You should still file to claim a refund of the TDS deducted.")
    else:
        required = False
        reason = (f"Income (₹{test_income:,}) is within the basic exemption limit (₹{exemption:,}), "
                  "so filing is not mandatory.")

    # ---- which form? ---------------------------------------------------------
    if total_income <= rules.ITR1_TOTAL_INCOME_LIMIT:
        form = "ITR-1 (Sahaj)"
        form_reason = (f"Resident individual with salary, one house property and other-sources income, "
                       f"total income ₹{total_income:,} (limit ₹{rules.ITR1_TOTAL_INCOME_LIMIT:,}).")
    else:
        form = "ITR-2"
        form_reason = (f"Total income ₹{total_income:,} exceeds the ITR-1 limit of "
                       f"₹{rules.ITR1_TOTAL_INCOME_LIMIT:,}.")

    # ---- timing, late fee, regime availability -------------------------------
    if as_of <= rules.FILING_DUE_DATE:
        status = FilingStatus.ON_TIME
    elif as_of <= rules.BELATED_RETURN_DEADLINE:
        status = FilingStatus.BELATED
    else:
        status = FilingStatus.WINDOW_CLOSED

    late_fee = ZERO
    if status is not FilingStatus.ON_TIME and required:
        late_fee = (rules.LATE_FEE_234F_ABOVE_5L if total_income > rules.LATE_FEE_INCOME_THRESHOLD
                    else rules.LATE_FEE_234F_UP_TO_5L)

    old_available = status is FilingStatus.ON_TIME
    if old_available:
        regime_note = "You can choose either regime in this return (section 115BAC(6))."
    else:
        regime_note = ("The due date has passed. A salaried individual can choose the old regime only in "
                       "a return filed by the due date, so a belated return is filed under the new regime "
                       "(section 115BAC(6)).")

    if status is FilingStatus.BELATED:
        warnings.append(f"The due date ({rules.FILING_DUE_DATE:%d %b %Y}) has passed. You can still file a "
                        f"belated return until {rules.BELATED_RETURN_DEADLINE:%d %b %Y} (section 139(4)).")
        warnings.append("Interest under section 234A applies on any tax still unpaid; it is not computed here.")
    elif status is FilingStatus.WINDOW_CLOSED:
        warnings.append(f"The belated-return window ended on {rules.BELATED_RETURN_DEADLINE:%d %b %Y}. "
                        "Ask a CA or check the portal about options for a late return.")
    warnings.append("The figures here follow ITR-1/ITR-2 scope: salary, one self-occupied property, "
                    "other-sources income. Capital gains and business income are not handled.")

    if form.startswith("ITR-1"):
        warnings.append("ITR-1 is not allowed if you are a company director, held unlisted shares, have "
                        "foreign assets or income, or are carrying forward a loss. Use ITR-2 in those cases.")

    citations = [
        "Section 139(1): obligation to file and due date",
        "Section 139(4): belated return",
        "Section 234F: late-filing fee",
        "Section 115BAC(6): option for the old regime",
    ]
    return FilingRequirements(
        assessment_year=profile.assessment_year,
        as_of=as_of,
        filing_required=required,
        filing_required_reason=reason,
        itr_form=form,
        itr_form_reason=form_reason,
        due_date=rules.FILING_DUE_DATE,
        belated_deadline=rules.BELATED_RETURN_DEADLINE,
        status=status,
        late_fee_234f=late_fee,
        old_regime_available=old_available,
        regime_note=regime_note,
        documents=list(rules.DOCUMENT_CHECKLIST),
        warnings=warnings,
        citations=citations,
    )


def prepare_return(profile: TaxProfile, regime: Regime, as_of: date) -> ReturnDraft:
    """Assemble the engine's numbers into ITR-shaped sections with refund / payable."""
    bd = calculate_tax(profile, regime)
    filing = filing_requirements(profile, regime, as_of)

    salary_lines = [
        ReturnLine(label="Gross salary", amount=_gross_salary(profile)),
        ReturnLine(label="Standard deduction", amount=bd.standard_deduction,
                   citation=rules.CITATIONS["std_deduction"]),
    ]
    other_sources = (profile.other_income.savings_account_interest
                     + profile.other_income.fixed_deposit_interest
                     + profile.other_income.other)

    deduction_lines = [
        ReturnLine(label=line.label, amount=line.allowed, citation=line.citation)
        for line in bd.deduction_lines
    ]
    sections = [
        ReturnSection(name="Income from salary", lines=salary_lines),
        ReturnSection(name="Income from other sources",
                      lines=[ReturnLine(label="Interest and other income", amount=other_sources)]),
        ReturnSection(name="Deductions and exemptions", lines=deduction_lines),
        ReturnSection(name="Total income", lines=[
            ReturnLine(label="Gross total income", amount=bd.gross_total_income),
            ReturnLine(label="Total deductions (incl. standard deduction)", amount=bd.total_deductions),
            ReturnLine(label="Taxable income", amount=bd.taxable_income),
        ]),
        ReturnSection(name="Tax computation", lines=[
            ReturnLine(label="Tax on taxable income", amount=bd.tax_before_rebate),
            ReturnLine(label="Rebate u/s 87A", amount=bd.rebate_87a, citation=rules.CITATIONS["rebate_87a"]),
            ReturnLine(label="Surcharge", amount=bd.surcharge, citation=rules.CITATIONS["surcharge"]),
            ReturnLine(label="Health & education cess", amount=bd.cess, citation=rules.CITATIONS["cess"]),
            ReturnLine(label="Total tax (rounded)", amount=bd.total_tax, citation=rules.CITATIONS["rounding"]),
            ReturnLine(label="Late-filing fee u/s 234F", amount=filing.late_fee_234f),
        ]),
        ReturnSection(name="Taxes paid", lines=[
            ReturnLine(label="TDS deducted", amount=profile.tds_deducted),
            ReturnLine(label="Advance / self-assessment tax", amount=profile.advance_tax_paid),
        ]),
    ]

    liability = bd.total_tax + filing.late_fee_234f
    paid = profile.tds_deducted + profile.advance_tax_paid
    net = liability - paid

    warnings = list(filing.warnings)
    if regime is Regime.OLD and not filing.old_regime_available:
        warnings.insert(0, "Old regime requested but the return would be belated: " + filing.regime_note)
    if paid == ZERO:
        warnings.append("No TDS or advance tax entered. Check Form 26AS / AIS before filing.")
    warnings.append("Interest under sections 234B and 234C (advance-tax shortfall) is not computed.")

    return ReturnDraft(
        assessment_year=profile.assessment_year,
        itr_form=filing.itr_form,
        regime=regime,
        sections=sections,
        tax_liability=liability,
        taxes_paid=paid,
        net_payable=max(ZERO, net),
        refund_due=max(ZERO, -net),
        filing=filing,
        warnings=warnings,
        disclaimer=DISCLAIMER,
    )
