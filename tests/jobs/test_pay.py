"""Disclosed salary survives country-specific labels, spacing, and number formats."""

import pytest

from sarthi.jobs.models import Salary
from sarthi.jobs.pay import comparable_pay, disclosed_pay


@pytest.mark.parametrize(
    ("line", "currency", "period", "lower", "upper"),
    [
        ("Salary: 4 to 6 LPA", "INR", "year", 400_000, 600_000),
        ("Salary: USD 70,000–95k per year", "USD", "year", 70_000, 95_000),
        ("Salary: CA$ 55–90k per year", "CAD", "year", 55_000, 90_000),
        ("Pay: from GBP 2,800 per month", "GBP", "month", 2_800, None),
        ("Salaire: 35 000–45 000 EUR par an", "EUR", "year", 35_000, 45_000),
        ("Gehalt: € 50.000–65.000 pro Jahr", "EUR", "year", 50_000, 65_000),
        ("Salário: R$ 8.500,50 por mês", "BRL", "month", 8_500.5, 8_500.5),
        ("Salary: up to JPY 5,000,000 per year", "JPY", "year", None, 5_000_000),
    ],
)
def test_reads_explicit_salary_formats(
    line: str, currency: str, period: str, lower: float | None, upper: float | None
) -> None:
    assert disclosed_pay(line) == Salary.model_validate(
        {"currency": currency, "period": period, "minimum": lower, "maximum": upper}
    )


@pytest.mark.parametrize(
    "line",
    [
        "Salary: $80k per year",
        "Salary: ¥5,000 per day",
        "Salary: USD 50k–EUR 100k per year",
        "Expected salary: USD 85k per year",
        "Salary: 80000 per year",
    ],
)
def test_ambiguous_compensation_is_not_inferred(line: str) -> None:
    assert disclosed_pay(line) is None


def test_rate_conversion_requires_currency_and_compatible_units() -> None:
    us_annual = Salary(currency="USD", minimum=48_000)
    cad_annual = Salary(currency="CAD", minimum=48_000)
    assert comparable_pay(4_000, Salary(currency="USD", period="month"), us_annual) == 48_000
    assert comparable_pay(4_000, Salary(currency="USD", period="month"), cad_annual) is None
    assert comparable_pay(70, Salary(currency="USD", period="hour"), us_annual) is None
