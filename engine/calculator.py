"""
engine/calculator.py

The pure tax engine. No I/O, no network, no framework imports, no AI. It takes a
`TaxProfile`, applies the versioned rules, and returns a fully itemized
`TaxBreakdown` for one regime, or a `RegimeComparison` for both.

This is the ONLY place tax is computed. The API and the LLM layer call these
functions; they never reimplement the math. The LLM never computes — it reads the
breakdown this module emits and narrates it.

Public API:
    calculate_tax(profile, regime)  -> TaxBreakdown
    compare_regimes(profile)        -> RegimeComparison
    suggest_deductions(profile)     -> list[DeductionSuggestion]

Design choice worth understanding:
We define `gross_total_income` as total income across all heads BEFORE any
subtraction — standard deduction, HRA exemption, home-loan interest and Chapter
VI-A all appear as explicit deductions. This differs slightly from the ITR form
(where the standard deduction and HRA reduce the salary head before "gross total
income"), but it makes the breakdown read as a single clean ledger:
    gross income  −  every deduction we list  =  taxable income.
The final taxable income and tax are identical either way; this ordering is just
easier for the assistant to explain line by line.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from . import rules_ay2026_27 as rules
from .models import (
    AgeCategory,
    DeductionLine,
    Regime,
    RegimeComparison,
    SlabComputation,
    TaxBreakdown,
    TaxProfile,
)
from .rules_ay2026_27 import RegimeRules, Slab

ZERO = Decimal("0")
ONE_HUNDRED = Decimal("100")


# --------------------------------------------------------------------------- #
# Rounding helpers
# --------------------------------------------------------------------------- #

def _rupees(amount: Decimal) -> Decimal:
    """Round to whole rupees (half up). Used for intermediate money figures."""
    return amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def _round_tax_288b(amount: Decimal) -> Decimal:
    """Section 288B: the final tax payable is rounded to the nearest ₹10."""
    if amount <= ZERO:
        return ZERO
    return (amount / Decimal("10")).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * Decimal("10")


def _is_senior(age_category: AgeCategory) -> bool:
    return age_category in (AgeCategory.SENIOR_60_TO_80, AgeCategory.SUPER_SENIOR_80_PLUS)


# --------------------------------------------------------------------------- #
# Income aggregation
# --------------------------------------------------------------------------- #

def _gross_salary(profile: TaxProfile) -> Decimal:
    s = profile.salary
    return s.basic_salary + s.hra_received + s.other_allowances


def _other_sources_income(profile: TaxProfile) -> Decimal:
    o = profile.other_income
    return o.savings_account_interest + o.fixed_deposit_interest + o.other


def _gross_total_income(profile: TaxProfile) -> Decimal:
    """Total income before ANY deduction/exemption (see module docstring)."""
    return _gross_salary(profile) + _other_sources_income(profile)


# --------------------------------------------------------------------------- #
# HRA exemption (old regime only)
# --------------------------------------------------------------------------- #

def _hra_exemption(profile: TaxProfile) -> Decimal:
    """Section 10(13A): least of
        (a) actual HRA received,
        (b) 50% (metro) / 40% (non-metro) of basic salary,
        (c) rent paid in excess of 10% of basic salary.
    Returns ZERO if no HRA was received or no rent paid."""
    s = profile.salary
    if s.hra_received <= ZERO or s.rent_paid_annual <= ZERO or s.basic_salary <= ZERO:
        return ZERO
    pct = rules.HRA_METRO_PERCENT if s.lives_in_metro else rules.HRA_NON_METRO_PERCENT
    cap_on_basic = s.basic_salary * pct / ONE_HUNDRED
    rent_over_10pct = s.rent_paid_annual - (s.basic_salary * rules.HRA_RENT_MINUS_BASIC_PERCENT / ONE_HUNDRED)
    rent_over_10pct = max(ZERO, rent_over_10pct)
    return _rupees(min(s.hra_received, cap_on_basic, rent_over_10pct))


# --------------------------------------------------------------------------- #
# Chapter VI-A deductions (old regime only)
# --------------------------------------------------------------------------- #

def _chapter_via_lines(profile: TaxProfile) -> list[DeductionLine]:
    d = profile.deductions
    o = profile.other_income
    senior = _is_senior(profile.age_category)
    lines: list[DeductionLine] = []

    if d.section_80c > ZERO:
        lines.append(DeductionLine(
            label="Section 80C (PF, ELSS, LIC, PPF, principal, …)",
            claimed=d.section_80c,
            allowed=min(d.section_80c, rules.CAP_80C),
            note=f"Capped at ₹{rules.CAP_80C:,}",
            citation=rules.CITATIONS["80C"],
        ))

    if d.section_80ccd_1b > ZERO:
        lines.append(DeductionLine(
            label="Section 80CCD(1B) (additional NPS)",
            claimed=d.section_80ccd_1b,
            allowed=min(d.section_80ccd_1b, rules.CAP_80CCD_1B),
            note=f"Capped at ₹{rules.CAP_80CCD_1B:,}, over and above 80C",
            citation=rules.CITATIONS["80CCD(1B)"],
        ))

    if d.section_80d_self_family > ZERO:
        cap = rules.CAP_80D_SELF_SENIOR if senior else rules.CAP_80D_SELF_BELOW_60
        lines.append(DeductionLine(
            label="Section 80D (health insurance — self & family)",
            claimed=d.section_80d_self_family,
            allowed=min(d.section_80d_self_family, cap),
            note=f"Capped at ₹{cap:,} ({'senior' if senior else 'below 60'})",
            citation=rules.CITATIONS["80D"],
        ))

    if d.section_80d_parents > ZERO:
        cap = rules.CAP_80D_PARENTS_SENIOR if d.parents_are_senior else rules.CAP_80D_PARENTS_BELOW_60
        lines.append(DeductionLine(
            label="Section 80D (health insurance — parents)",
            claimed=d.section_80d_parents,
            allowed=min(d.section_80d_parents, cap),
            note=f"Capped at ₹{cap:,} ({'senior parents' if d.parents_are_senior else 'parents below 60'})",
            citation=rules.CITATIONS["80D"],
        ))

    # 80TTB (senior) covers savings + deposit interest; 80TTA (below 60) only savings.
    if senior:
        deposit_interest = o.savings_account_interest + o.fixed_deposit_interest
        if deposit_interest > ZERO:
            lines.append(DeductionLine(
                label="Section 80TTB (interest income — senior citizen)",
                claimed=deposit_interest,
                allowed=min(deposit_interest, rules.CAP_80TTB),
                note=f"Capped at ₹{rules.CAP_80TTB:,}",
                citation=rules.CITATIONS["80TTB"],
            ))
    else:
        if o.savings_account_interest > ZERO:
            lines.append(DeductionLine(
                label="Section 80TTA (savings-account interest)",
                claimed=o.savings_account_interest,
                allowed=min(o.savings_account_interest, rules.CAP_80TTA),
                note=f"Capped at ₹{rules.CAP_80TTA:,}",
                citation=rules.CITATIONS["80TTA"],
            ))

    if d.other_chapter_via > ZERO:
        # Kept simple in v1 — passed through without a specific cap.
        lines.append(DeductionLine(
            label="Other Chapter VI-A (80E / 80G / 80U / …)",
            claimed=d.other_chapter_via,
            allowed=d.other_chapter_via,
            note="Allowed as entered in v1 — verify the specific section cap",
            citation=rules.CITATIONS["other_via"],
        ))

    return lines


def _home_loan_line(profile: TaxProfile) -> DeductionLine | None:
    interest = profile.house_property.home_loan_interest_self_occupied
    if interest <= ZERO:
        return None
    return DeductionLine(
        label="Section 24(b) (home-loan interest — self-occupied)",
        claimed=interest,
        allowed=min(interest, rules.CAP_HOME_LOAN_INTEREST_SELF_OCCUPIED),
        note=f"Capped at ₹{rules.CAP_HOME_LOAN_INTEREST_SELF_OCCUPIED:,}",
        citation=rules.CITATIONS["home_loan"],
    )


# --------------------------------------------------------------------------- #
# Slab tax
# --------------------------------------------------------------------------- #

def _slab_tax(taxable_income: Decimal, slabs: list[Slab]) -> list[SlabComputation]:
    rows: list[SlabComputation] = []
    for slab in slabs:
        if taxable_income <= slab.lower:
            break
        upper = slab.upper if slab.upper is not None else taxable_income
        income_in_slab = min(taxable_income, upper) - slab.lower
        if income_in_slab <= ZERO:
            continue
        tax = _rupees(income_in_slab * slab.rate_percent / ONE_HUNDRED)
        rows.append(SlabComputation(
            lower=slab.lower,
            upper=slab.upper,
            rate_percent=slab.rate_percent,
            income_in_slab=income_in_slab,
            tax=tax,
        ))
    return rows


# --------------------------------------------------------------------------- #
# Rebate, surcharge, cess
# --------------------------------------------------------------------------- #

def _rebate_87a(taxable_income: Decimal, tax_before_rebate: Decimal, r: RegimeRules) -> Decimal:
    """Full rebate if total income is within the limit. The new regime also gets
    marginal relief just above it: tax cannot exceed the income earned beyond the
    limit. The old regime has no such relief, so its rebate simply stops."""
    if taxable_income <= r.rebate_income_limit:
        return min(tax_before_rebate, r.rebate_max)
    if not r.rebate_marginal_relief:
        return ZERO

    excess_over_limit = taxable_income - r.rebate_income_limit
    if tax_before_rebate > excess_over_limit:
        # Cap the post-rebate tax at the excess income — express as a rebate amount.
        return tax_before_rebate - excess_over_limit
    return ZERO


def _surcharge(
    taxable_income: Decimal, tax_after_rebate: Decimal, r: RegimeRules, slabs: list[Slab]
) -> tuple[Decimal, str]:
    """Returns (surcharge, note). Picks the highest applicable band, applies the
    new-regime cap, then applies marginal relief at the threshold."""
    if tax_after_rebate <= ZERO:
        return ZERO, ""

    def capped(rate: Decimal) -> Decimal:
        return rate if r.surcharge_max_rate is None else min(rate, r.surcharge_max_rate)

    rate = lower_rate = crossed = ZERO
    for band in r.surcharge_bands:
        if taxable_income > band.income_above:
            lower_rate, rate, crossed = rate, capped(band.rate_percent), band.income_above
    if rate == ZERO:
        return ZERO, ""

    surcharge = _rupees(tax_after_rebate * rate / ONE_HUNDRED)
    note = f"{rate}% surcharge (income above ₹{crossed:,})"

    # Marginal relief: tax + surcharge cannot exceed what was payable AT the
    # threshold (slab tax plus the lower band's surcharge) plus the income above it.
    tax_at_threshold = sum((row.tax for row in _slab_tax(crossed, slabs)), ZERO)
    payable_at_threshold = tax_at_threshold + _rupees(tax_at_threshold * lower_rate / ONE_HUNDRED)
    ceiling = payable_at_threshold + (taxable_income - crossed)
    if tax_after_rebate + surcharge > ceiling:
        surcharge = max(ZERO, ceiling - tax_after_rebate)
        note += f"; marginal relief applied (surcharge reduced to ₹{surcharge:,})"

    return surcharge, note


# --------------------------------------------------------------------------- #
# Public: single-regime computation
# --------------------------------------------------------------------------- #

def calculate_tax(profile: TaxProfile, regime: Regime) -> TaxBreakdown:
    if regime is Regime.NEW:
        return _calculate_new(profile)
    return _calculate_old(profile)


def _finalize(
    profile: TaxProfile,
    regime: Regime,
    r: RegimeRules,
    gross_total_income: Decimal,
    standard_deduction: Decimal,
    deduction_lines: list[DeductionLine],
    slabs: list[Slab],
) -> TaxBreakdown:
    """Shared tail end: total deductions → taxable income → slab tax → rebate →
    surcharge → cess → total. Identical for both regimes, which is the point of
    funnelling everything through `RegimeRules`."""
    allowed_via = sum((line.allowed for line in deduction_lines), ZERO)
    total_deductions = standard_deduction + allowed_via
    taxable_income = max(ZERO, gross_total_income - total_deductions)
    taxable_income = _rupees(taxable_income)

    slab_rows = _slab_tax(taxable_income, slabs)
    tax_before_rebate = sum((row.tax for row in slab_rows), ZERO)

    rebate = _rebate_87a(taxable_income, tax_before_rebate, r)
    tax_after_rebate = max(ZERO, tax_before_rebate - rebate)

    surcharge, surcharge_note = _surcharge(taxable_income, tax_after_rebate, r, slabs)

    cess = _rupees((tax_after_rebate + surcharge) * r.cess_percent / ONE_HUNDRED)
    total_tax = _round_tax_288b(tax_after_rebate + surcharge + cess)

    effective_rate = ZERO
    if gross_total_income > ZERO:
        effective_rate = (total_tax / gross_total_income * ONE_HUNDRED).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    citations = [
        rules.CITATIONS["new_regime" if regime is Regime.NEW else "old_regime"],
        rules.CITATIONS["std_deduction"],
    ]
    citations += [line.citation for line in deduction_lines if line.citation]
    if rebate > ZERO:
        citations.append(rules.CITATIONS["rebate_87a"])
    if surcharge > ZERO:
        citations.append(rules.CITATIONS["surcharge"])
    citations += [rules.CITATIONS["cess"], rules.CITATIONS["rounding"]]
    citations = list(dict.fromkeys(citations))   # de-duplicate, keep order

    return TaxBreakdown(
        regime=regime,
        assessment_year=profile.assessment_year,
        gross_total_income=gross_total_income,
        standard_deduction=standard_deduction,
        deduction_lines=deduction_lines,
        total_deductions=total_deductions,
        taxable_income=taxable_income,
        slabs=slab_rows,
        tax_before_rebate=tax_before_rebate,
        rebate_87a=rebate,
        tax_after_rebate=tax_after_rebate,
        surcharge=surcharge,
        surcharge_note=surcharge_note,
        cess=cess,
        total_tax=total_tax,
        effective_rate_percent=effective_rate,
        citations=citations,
    )


def _calculate_new(profile: TaxProfile) -> TaxBreakdown:
    """New regime: only the standard deduction survives. No HRA exemption, no
    Chapter VI-A, no self-occupied home-loan interest."""
    r = rules.new_regime_rules()
    gti = _gross_total_income(profile)
    std = min(r.standard_deduction, _gross_salary(profile))  # no salary ⇒ no std deduction
    return _finalize(profile, Regime.NEW, r, gti, std, [], rules.NEW_REGIME_SLABS)


def _calculate_old(profile: TaxProfile) -> TaxBreakdown:
    """Old regime: standard deduction + HRA exemption + 24(b) + Chapter VI-A."""
    r = rules.old_regime_rules()
    gti = _gross_total_income(profile)
    std = min(r.standard_deduction, _gross_salary(profile))

    lines: list[DeductionLine] = []

    hra = _hra_exemption(profile)
    if hra > ZERO:
        lines.append(DeductionLine(
            label="HRA exemption — section 10(13A)",
            claimed=profile.salary.hra_received,
            allowed=hra,
            note="Least of HRA received / % of basic / rent − 10% of basic",
            citation=rules.CITATIONS["hra"],
        ))

    home_loan = _home_loan_line(profile)
    if home_loan is not None:
        lines.append(home_loan)

    lines.extend(_chapter_via_lines(profile))

    slabs = rules.old_regime_slabs(profile.age_category)
    return _finalize(profile, Regime.OLD, r, gti, std, lines, slabs)


# --------------------------------------------------------------------------- #
# Public: compare both regimes
# --------------------------------------------------------------------------- #

def compare_regimes(profile: TaxProfile) -> RegimeComparison:
    old = calculate_tax(profile, Regime.OLD)
    new = calculate_tax(profile, Regime.NEW)

    if new.total_tax <= old.total_tax:
        recommended = Regime.NEW
        tax_saved = old.total_tax - new.total_tax
    else:
        recommended = Regime.OLD
        tax_saved = new.total_tax - old.total_tax

    if tax_saved == ZERO:
        note = "Both regimes give the same liability for this profile."
    else:
        cheaper = "new" if recommended is Regime.NEW else "old"
        note = f"The {cheaper} regime saves ₹{tax_saved:,} for this profile."

    return RegimeComparison(
        old_regime=old,
        new_regime=new,
        recommended=recommended,
        tax_saved=tax_saved,
        note=note,
        explanation=_explain_comparison(old, new, recommended),
        citations=list(dict.fromkeys(
            (old if recommended is Regime.OLD else new).citations + [rules.CITATIONS["new_regime"]]
        )),
    )


def _explain_comparison(old: TaxBreakdown, new: TaxBreakdown, recommended: Regime) -> str:
    """Plain-language reason built ONLY from figures already in the two breakdowns,
    so the assistant can quote it instead of improvising an explanation."""
    old_ded = old.total_deductions
    new_ded = new.total_deductions
    parts = [
        f"Old regime: taxable income ₹{old.taxable_income:,} after deductions of ₹{old_ded:,}, "
        f"tax ₹{old.total_tax:,}.",
        f"New regime: taxable income ₹{new.taxable_income:,} after deductions of ₹{new_ded:,}, "
        f"tax ₹{new.total_tax:,}.",
    ]
    if recommended is Regime.NEW:
        if new.rebate_87a > old.rebate_87a:
            parts.append(f"The new regime wins mainly because its section 87A rebate (₹{new.rebate_87a:,}) "
                         f"is larger than the old regime's (₹{old.rebate_87a:,}).")
        else:
            parts.append("The new regime's lower slab rates outweigh the deductions the old regime allows.")
    else:
        parts.append(f"The old regime wins because its deductions (₹{old_ded:,}, versus ₹{new_ded:,} "
                     "in the new regime) cut taxable income by more than the new regime's lower rates save.")
    return " ".join(parts)


# --------------------------------------------------------------------------- #
# Public: suggest deductions the user may be under-using (old regime)
# --------------------------------------------------------------------------- #

@dataclass
class DeductionSuggestion:
    section: str
    headroom: Decimal       # how much more could still be claimed
    cap: Decimal
    claimed: Decimal
    message: str
    citation: str = ""
    applies_to: str = "old regime only"   # these deductions do not exist in the new regime


def suggest_deductions(profile: TaxProfile) -> list[DeductionSuggestion]:
    """Flags old-regime Chapter VI-A headroom the user hasn't used. This is a hint
    generator for the assistant — it is NOT tax advice and computes no tax."""
    d = profile.deductions
    senior = _is_senior(profile.age_category)
    out: list[DeductionSuggestion] = []

    def add(section: str, claimed: Decimal, cap: Decimal, what: str, cite_key: str) -> None:
        headroom = max(ZERO, cap - claimed)
        if headroom > ZERO:
            out.append(DeductionSuggestion(
                section=section, headroom=headroom, cap=cap, claimed=claimed,
                message=(f"You can still claim up to ₹{headroom:,} under {section} ({what}). "
                         "This only reduces tax if you choose the old regime."),
                citation=rules.CITATIONS[cite_key],
            ))

    add("80C", d.section_80c, rules.CAP_80C, "PF, ELSS, PPF, LIC, principal repayment", "80C")
    add("80CCD(1B)", d.section_80ccd_1b, rules.CAP_80CCD_1B, "additional NPS contribution", "80CCD(1B)")
    add("80D self & family", d.section_80d_self_family,
        rules.CAP_80D_SELF_SENIOR if senior else rules.CAP_80D_SELF_BELOW_60, "health insurance premium", "80D")
    add("80D parents", d.section_80d_parents,
        rules.CAP_80D_PARENTS_SENIOR if d.parents_are_senior else rules.CAP_80D_PARENTS_BELOW_60,
        "parents' health insurance premium", "80D")

    # Exemption / property prompts: facts the user may not have supplied yet.
    s = profile.salary
    if s.hra_received > ZERO and s.rent_paid_annual <= ZERO:
        out.append(DeductionSuggestion(
            section="HRA exemption", headroom=ZERO, cap=ZERO, claimed=ZERO,
            message=("You receive HRA but no rent is entered. If you pay rent, tell me the annual "
                     "amount: the HRA exemption can reduce taxable income in the old regime."),
            citation=rules.CITATIONS["hra"],
        ))
    hl = profile.house_property.home_loan_interest_self_occupied
    if 0 < hl < rules.CAP_HOME_LOAN_INTEREST_SELF_OCCUPIED:
        out.append(DeductionSuggestion(
            section="24(b)", headroom=rules.CAP_HOME_LOAN_INTEREST_SELF_OCCUPIED - hl,
            cap=rules.CAP_HOME_LOAN_INTEREST_SELF_OCCUPIED, claimed=hl,
            message=(f"Home-loan interest of ₹{hl:,} is below the ₹{rules.CAP_HOME_LOAN_INTEREST_SELF_OCCUPIED:,} "
                     "cap; check the lender's certificate for the full year's interest. Old regime only."),
            citation=rules.CITATIONS["home_loan"],
        ))
    return out
