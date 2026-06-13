"""
engine — the pure, tested Indian income-tax calculation core.

Nothing in here does I/O, talks to a network, imports a web framework, or calls an
LLM. Input: a structured TaxProfile. Output: a structured TaxBreakdown. The API and
assistant layers import from here; they never reimplement tax logic.
"""

from .calculator import (
    DeductionSuggestion,
    calculate_tax,
    compare_regimes,
    suggest_deductions,
)
from .models import (
    AgeCategory,
    Deductions,
    HousePropertyIncome,
    OtherIncome,
    Regime,
    RegimeComparison,
    SalaryIncome,
    TaxBreakdown,
    TaxProfile,
)

__all__ = [
    "calculate_tax",
    "compare_regimes",
    "suggest_deductions",
    "DeductionSuggestion",
    "TaxProfile",
    "TaxBreakdown",
    "RegimeComparison",
    "Regime",
    "AgeCategory",
    "SalaryIncome",
    "HousePropertyIncome",
    "OtherIncome",
    "Deductions",
]
