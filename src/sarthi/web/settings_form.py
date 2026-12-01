"""The profile as a web form, and a submitted form back to a profile, read as the Telegram setup reads it.

The same parsers as the chat (``sarthi.profile.answers``), so "12 LPA", "UK, UAE", "none" or "1.5 years" mean
the same here as there. Nothing is saved from here: the app saves what ``profile_from_form`` returns.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from sarthi.jobs.geo import country_name
from sarthi.jobs.models import Salary
from sarthi.profile.answers import (
    is_none,
    is_salary_skip,
    parse_countries,
    parse_salary,
    parse_years,
    split_list,
)
from sarthi.profile.models import (
    DEFAULT_JOB_AGE_DAYS,
    MAX_JOB_AGE_DAYS,
    Preferences,
    Profile,
    RemotePreference,
)

MAX_FIELD_CHARS = 2000
FIELDS = (
    "roles", "home", "countries", "visa_free", "languages", "remote", "years", "skills", "salary",
    "salary_max", "job_age", "job_window", "current_ctc", "notice_days", "notice_negotiable",
    "exclude_companies", "looking_for", "ruled_out",
)  # fmt: skip
REMOTE_CHOICES = {
    RemotePreference.OK.value: "Remote, hybrid or on-site",
    RemotePreference.ONLY.value: "Remote only",
    RemotePreference.NO.value: "No remote (on-site or hybrid)",
}
NEGOTIABLE_CHOICES = {"": "Not set (you answer on each form)", "yes": "Yes", "no": "No"}
MAX_NOTICE_DAYS = 180
_NOTICE = re.compile(r"(\d+(?:\.\d+)?)\s*(d|days?|w|weeks?|m|months?)?")
_NOTICE_UNIT_DAYS = {"": 1, "d": 1, "w": 7, "m": 30}
_NO_NOTICE = re.compile(r"immediate(ly)?|none|no notice|nil|0")


def _salary_text(salary: Salary | None) -> str:
    return (
        f"{salary.currency} {salary.minimum:,.2f} / {salary.period.value}"
        if salary and salary.minimum
        else ""
    )


def parse_notice_days(text: str) -> int | None:
    """Notice in days: "30", "30 days", "2 months", "6 weeks", "immediately" (0). None when unclear."""
    low = text.strip().lower().rstrip(".")
    if _NO_NOTICE.fullmatch(low):
        return 0
    match = _NOTICE.fullmatch(low)
    if match is None:
        return None
    days = float(match[1]) * _NOTICE_UNIT_DAYS[(match[2] or "")[:1]]
    return round(days) if days == round(days) and days <= MAX_NOTICE_DAYS else None


@dataclass
class FormResult:
    """A profile when the form was valid, else the problems (field -> message) and the typed values."""

    profile: Profile | None
    errors: dict[str, str] = field(default_factory=dict)
    values: dict[str, str] = field(default_factory=dict)


def _names(codes: frozenset[str] | set[str]) -> str:
    return ", ".join(sorted(country_name(c) for c in codes))


def form_values(profile: Profile | None) -> dict[str, str]:
    """The profile as the form's text fields (empty for a first setup)."""
    if profile is None:
        return {"remote": RemotePreference.OK.value, "job_age": str(DEFAULT_JOB_AGE_DAYS)}
    p = profile.preferences
    negotiable = {True: "yes", False: "no", None: ""}[p.notice_negotiable]
    return {
        "roles": ", ".join(p.roles),
        "home": country_name(p.home_country),
        "countries": _names(p.countries) or "none",
        "visa_free": _names(p.authorized_countries) or "none",
        "languages": ", ".join(p.languages),
        "remote": p.remote.value,
        "years": f"{p.years_experience:g}" if p.years_experience is not None else "",
        "skills": ", ".join((*profile.skills, *p.keywords)),
        "salary": _salary_text(p.min_salary),
        "salary_max": (
            f"{p.min_salary.currency} {p.min_salary.maximum:,.2f} / {p.min_salary.period.value}"
            if p.min_salary and p.min_salary.maximum is not None
            else ""
        ),
        "job_age": str(p.max_job_age_days),
        "job_window": "recent" if p.recent_discovery else ("today" if p.today_only else "custom"),
        "current_ctc": _salary_text(p.current_ctc),
        "notice_days": str(p.notice_days) if p.notice_days is not None else "",
        "notice_negotiable": negotiable,
        "exclude_companies": ", ".join(p.exclude_companies),
        "looking_for": p.looking_for,
        "ruled_out": p.ruled_out,
    }


def _countries(text: str, home: str, errors: dict[str, str], key: str) -> frozenset[str]:
    if not text.strip() or is_none(text):
        return frozenset()
    found = parse_countries(text)
    if found.unknown:
        errors[key] = f"Not a country I know: {', '.join(found.unknown[:3])}"
    return found.codes - {home}


def _kept(current: Profile | None) -> dict[str, Any]:
    """Preferences the form does not show (set in the chat): kept as they are."""
    if current is None:
        return {}
    p = current.preferences
    return {
        "employment_types": p.employment_types,
        "seniority": p.seniority,
        "exclude_keywords": p.exclude_keywords,
    }


def _salary_range(values: dict[str, str], home: str, errors: dict[str, str]) -> Salary | None:
    text = values["salary"]
    salary = None if not text or is_salary_skip(text) else parse_salary(text, home)
    if text and not is_salary_skip(text) and salary is None:
        errors["salary"] = "Write a salary such as 6 LPA, 80k GBP or USD 120000."
    ceiling_text = values["salary_max"]
    if not ceiling_text:
        return salary
    upper = parse_salary(ceiling_text, home)
    if salary is None:
        errors["salary_max"] = "Enter a minimum salary with the same currency and pay period."
    elif upper is None or (upper.currency, upper.period) != (salary.currency, salary.period):
        errors["salary_max"] = "Enter the maximum in the same currency and pay period as the minimum."
    elif upper.minimum is None or salary.minimum is None or upper.minimum < salary.minimum:
        errors["salary_max"] = "The maximum must be at least as high as the minimum."
    else:
        return salary.model_copy(update={"maximum": upper.minimum})
    return salary


def _job_age(text: str, current: Profile | None, errors: dict[str, str]) -> int:
    fallback = current.preferences.max_job_age_days if current else DEFAULT_JOB_AGE_DAYS
    if not text:
        return fallback
    days = int(text) if re.fullmatch(r"[0-9]{1,2}", text) else -1
    if not 0 <= days <= MAX_JOB_AGE_DAYS:
        errors["job_age"] = f"Enter 0 for today only or a number from 1 to {MAX_JOB_AGE_DAYS}."
    return days


def _job_window(values: dict[str, str], current: Profile | None, errors: dict[str, str]) -> tuple[int, bool]:
    window = values["job_window"]
    if window not in ("", "recent", "today", "custom"):
        errors["job_window"] = "Choose a job freshness window."
    if window == "today":
        return 0, False
    days = _job_age(values["job_age"], current, errors)
    if window == "custom":
        return days or DEFAULT_JOB_AGE_DAYS, False
    recent = window == "recent" or (
        not window and current is not None and current.preferences.recent_discovery
    )
    return days, recent


def profile_from_form(form: Mapping[str, str], current: Profile | None, resume_text: str = "") -> FormResult:
    """The edited profile, or the problems. ``resume_text`` replaces the resume when given."""
    values = {key: str(form.get(key, ""))[:MAX_FIELD_CHARS].strip() for key in FIELDS}
    errors: dict[str, str] = {}

    roles = tuple(r for r in split_list(values["roles"]) if r)[:12]
    if not roles:
        errors["roles"] = "Add at least one job title, e.g. Backend Engineer, AI Engineer."
    home_codes = parse_countries(values["home"]).codes if values["home"] else frozenset()
    if len(home_codes) != 1:
        errors["home"] = "Write the one country you live in, e.g. India or United Kingdom."
    home = next(iter(home_codes)) if len(home_codes) == 1 else "IN"
    countries = _countries(values["countries"], home, errors, "countries")
    visa_free = _countries(values["visa_free"], home, errors, "visa_free")
    remote = values["remote"] if values["remote"] in REMOTE_CHOICES else ""
    if not remote:
        errors["remote"] = "Pick one."
    years = parse_years(values["years"]) if values["years"] else None
    if values["years"] and years is None:
        errors["years"] = "Write years like 1, 1.5 or 2 years (0 for a fresher)."
    if "salary_max" not in form:
        values["salary_max"] = form_values(current).get("salary_max", "")
    salary = _salary_range(values, home, errors)
    days, recent = _job_window(values, current, errors)
    current_ctc = None
    if values["current_ctc"] and not is_salary_skip(values["current_ctc"]):
        current_ctc = parse_salary(values["current_ctc"], home)
        if current_ctc is None:
            errors["current_ctc"] = (
                "Write it like 6 LPA, 50000 INR per month or USD 90000, or leave it empty."
            )
    notice = parse_notice_days(values["notice_days"]) if values["notice_days"] else None
    if values["notice_days"] and notice is None:
        errors["notice_days"] = (
            "Write days from 0 to 180, like 30, 2 months or immediately, or leave it empty."
        )
    if values["notice_negotiable"] not in NEGOTIABLE_CHOICES:
        errors["notice_negotiable"] = "Pick one."
    languages = tuple(s for s in split_list(values["languages"]) if s)[:12]
    skills = tuple(s for s in split_list(values["skills"]) if s)[:60]
    excluded = tuple(c for c in split_list(values["exclude_companies"]) if c)[:50]
    if errors:
        return FormResult(None, errors, values)
    try:
        preferences = Preferences(
            roles=roles,
            home_country=home,
            countries=countries,
            authorized_countries=visa_free,
            languages=languages,
            remote=RemotePreference(remote),
            years_experience=years,
            min_salary=salary,
            max_job_age_days=days,
            recent_discovery=recent,
            current_ctc=current_ctc,
            notice_days=notice,
            notice_negotiable={"yes": True, "no": False}.get(values["notice_negotiable"]),
            exclude_companies=excluded,
            looking_for=values["looking_for"],
            ruled_out=values["ruled_out"],
            **_kept(current),
        )
        profile = Profile(
            preferences=preferences,
            skills=skills,
            resume_text=resume_text or (current.resume_text if current else ""),
        )
    except ValidationError as error:
        problem = error.errors()[0]
        return FormResult(None, {"form": f"{'.'.join(map(str, problem['loc']))}: {problem['msg']}"}, values)
    return FormResult(profile, {}, values)
