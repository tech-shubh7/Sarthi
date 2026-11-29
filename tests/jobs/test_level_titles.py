"""Level numbers and year ranges in job titles (2026-11-29: level-2 and "2-9y" titles reached a 1-year user)."""

import pytest

from sarthi.jobs.geo import seniority_of
from sarthi.jobs.requirements import min_years_required


@pytest.mark.parametrize(
    ("title", "level"),
    [
        ("SDE 2 - Backend", "mid"),
        ("SDE-2 Backend", "mid"),
        ("FDE II - (Full Stack) (Bengaluru)", "mid"),
        ("Data Science AI Engineer, Professional 2", "mid"),
        ("Software Engineer II, Google Cloud", "mid"),
        ("SDE III", "senior"),
        ("SDET 1", "junior"),
        ("Software Engineer 3 (Bengaluru)", "senior"),
        # years, not a level: unchanged
        ("Software Engineer 5-8 yrs", None),
        ("Engineer 3 (5+ yrs)", None),
        ("Developer 2 to 4 years", None),
        ("Backend Developer", None),
    ],
)
def test_level_numbers_in_titles(title: str, level: str | None) -> None:
    assert seniority_of(title) == level


@pytest.mark.parametrize(
    ("text", "years"),
    [
        ("React JS + Node JS Developer (2-9y)", 2),
        ("Python Developer-GENAI/Django/REACT - INF(2-9) YRS", 2),
        ("Backend Engineer (3 - 5 Yrs)", 3),
        ("Team of (2-9) people", None),  # a bracketed range without years is not experience
        ("Phone (0-9)", None),
    ],
)
def test_year_ranges_in_brackets(text: str, years: int | None) -> None:
    assert min_years_required(text) == years
