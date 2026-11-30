"""Read explicit pay and compare it without assuming a currency or hours worked."""

from __future__ import annotations

import math
import re

from sarthi.jobs.models import Salary, SalaryPeriod

_THOUSAND = 1_000
_PERIODS_PER_YEAR = {SalaryPeriod.YEAR: 1, SalaryPeriod.MONTH: 12, SalaryPeriod.WEEK: 52}
_AMOUNT = r"[0-9]+(?:[.,][0-9]+)*(?:[ \u00a0\u202f][0-9]{3}(?![0-9]))*"
_LABEL = (
    r"^[^\S\n]*[-*]?[^\S\n]*(?:salary(?: range)?|pay(?: range)?|compensation|ctc|"
    r"gehalt|vergütung|salaire|rémunération|salario|sueldo|salário|remuneração|"
    r"salaris|lønn|lön)\s*[:\u2013-]\s*"
)
_DASH = r"(?:-|\u2013|\u2014|to|bis|à|até|\ba\b)"
# Symbols shared by multiple currencies, such as a bare dollar or yen sign, are deliberately ambiguous.
_SIGNS = {
    "₹": "INR", "£": "GBP", "€": "EUR", "us$": "USD", "ca$": "CAD",
    "au$": "AUD", "nz$": "NZD", "s$": "SGD", "hk$": "HKD", "r$": "BRL",
    "₩": "KRW", "₱": "PHP", "৳": "BDT",
}  # fmt: skip
_CURRENCY = r"(?:[A-Z]{3}|\$|¥|" + "|".join(map(re.escape, _SIGNS)) + ")"
_PERIOD_NAMES = {
    SalaryPeriod.YEAR: r"years?|yr|annum|yearly|annually|jahr|jährlich|ano|año|an|annuel(?:le)?",
    SalaryPeriod.MONTH: r"months?|mo|monthly|monat|monatlich|mes|mês|mensal|mensual|mois|mensuel(?:le)?",
    SalaryPeriod.WEEK: r"weeks?|wk|weekly|woche|semaine|semana",
    SalaryPeriod.DAY: r"days?|daily|tag|jour|día|dia",
    SalaryPeriod.HOUR: r"hours?|hr|hourly|stunde|heure|hora",
}
_PERIOD = "|".join(f"(?P<{period.value}>{names})" for period, names in _PERIOD_NAMES.items())
_BOUND = r"(?P<bound>up\s+to|from|starting\s+at|at\s+least)?\s*"
_LPA = re.compile(
    rf"{_LABEL}{_BOUND}(?P<low>{_AMOUNT})(?:\s*{_DASH}\s*(?P<high>{_AMOUNT}))?"
    r"\s*(?:lpa|lakhs?\s+per\s+annum)\b",
    re.I | re.M,
)
_FIRST = rf"(?:(?P<cur1>{_CURRENCY})\s*)?(?P<low>{_AMOUNT})\s*(?P<unit1>k)?"
_SECOND = rf"(?:(?P<cur2>{_CURRENCY})\s*)?(?P<high>{_AMOUNT})\s*(?P<unit2>k)?"
_PAY = re.compile(
    rf"{_LABEL}{_BOUND}{_FIRST}(?:\s*{_DASH}\s*{_SECOND})?"
    rf"(?:\s*(?P<cur3>{_CURRENCY})(?=\s*(?:/|per\b|par\b|por\b|pro\b|\b(?:a|al)\b)))?"
    rf"\s*(?:/|per\s+|par\s+|por\s+|pro\s+|a\s+|al\s+)?(?:{_PERIOD})\b",
    re.I | re.M,
)


def number_amount(text: str) -> float:
    """Read a monetary amount with decimal and grouping separators from common locales."""
    compact = re.sub(r"\s+", "", text)
    if "," in compact and "." in compact:
        decimal = "." if compact.rfind(".") > compact.rfind(",") else ","
    elif re.search(r"[,.]\d{1,2}$", compact):
        decimal = compact[max(compact.rfind("."), compact.rfind(","))]
    else:
        return float(compact.replace(",", "").replace(".", ""))
    grouping = "," if decimal == "." else "."
    return float(compact.replace(grouping, "").replace(decimal, "."))


def comparable_pay(amount: float, offer: Salary, floor: Salary) -> float | None:
    """Express an amount in the requested period if the original amounts are comparable."""
    if offer.currency != floor.currency:
        return None
    if offer.period == floor.period:
        return amount
    source, target = _PERIODS_PER_YEAR.get(offer.period), _PERIODS_PER_YEAR.get(floor.period)
    return amount * source / target if source is not None and target is not None else None


def _currency(raw: str) -> str:
    return _SIGNS.get(raw.lower(), raw.upper() if raw.isascii() and raw.isalpha() else "")


def disclosed_pay(description: str) -> Salary | None:
    """Read a labelled range with an explicit currency and period when structured pay is absent."""
    clean = description.replace("**", "")
    match = _LPA.search(clean) or _PAY.search(clean)
    if match is None:
        return None
    fields = match.groupdict()
    low = number_amount(match["low"])
    high = number_amount(match["high"]) if match["high"] else low
    if match.re is _LPA:
        currency, period, lower_scale, upper_scale = "INR", SalaryPeriod.YEAR, 100_000, 100_000
    else:
        currencies = {_currency(fields[key] or "") for key in ("cur1", "cur2", "cur3") if fields[key]}
        if len(currencies) != 1 or "" in currencies:
            return None
        currency = currencies.pop()
        period = next(period for period in SalaryPeriod if fields[period.value])
        lower_scale = _THOUSAND if fields["unit1"] or (fields["unit2"] and low < _THOUSAND) else 1
        upper_scale = _THOUSAND if fields["unit2"] or (fields["unit1"] and high < _THOUSAND) else 1
    first = low * lower_scale
    second = high * upper_scale if match["high"] else first
    if not (math.isfinite(first) and math.isfinite(second)) or second < first:
        return None
    bound = (match["bound"] or "").lower().strip()
    return Salary(
        currency=currency,
        period=period,
        minimum=None if bound == "up to" else first,
        maximum=None if bound and bound != "up to" and not match["high"] else second,
    )
