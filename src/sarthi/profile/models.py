"""The user's profile: what they want (preferences) and what they bring (resume, skills).

The preference shape combines OpenApply's targets (titles, keywords, excluded companies and keywords, salary
floor) with Openings' free-text sections (``looking_for``, ``ruled_out``) and Sarthi's global fields: home
country, countries the user can work in, countries where no visa is needed.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from sarthi.clock import local_day_start
from sarthi.jobs.models import CountryCode, EmploymentType, Salary, Seniority

DEFAULT_JOB_AGE_DAYS = 7
RECENT_DISCOVERY_HOURS = 36
MAX_JOB_AGE_DAYS = 90

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class RemotePreference(StrEnum):
    """How the user feels about remote work."""

    OK = "ok"  # remote, hybrid or on-site
    ONLY = "only"  # remote jobs only
    NO = "no"  # on-site or hybrid only


class Preferences(BaseModel):
    """What the user is looking for."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    roles: tuple[ShortText, ...] = Field(min_length=1, description="Target job titles.")
    keywords: tuple[ShortText, ...] = Field(default=(), description="Skills and tools to look for in jobs.")
    home_country: CountryCode = Field(
        description="Where the user lives; decides country-limited remote jobs."
    )
    countries: frozenset[CountryCode] = Field(
        default=frozenset(),
        description="Countries the user would work in on-site or hybrid. Empty: home only.",
    )
    authorized_countries: frozenset[CountryCode] = Field(
        default=frozenset(),
        description="Countries where the user needs no visa sponsorship. Empty: home only.",
    )
    languages: tuple[ShortText, ...] = Field(
        default=(),
        max_length=12,
        description='Languages the user speaks, with a level when known ("German B1"). English is assumed; '
        "no other language is.",
    )
    remote: RemotePreference = RemotePreference.OK
    seniority: frozenset[Seniority] = Field(default=frozenset(), description="Wanted levels. Empty: any.")
    employment_types: frozenset[EmploymentType] = frozenset({EmploymentType.FULL_TIME})
    years_experience: float | None = Field(default=None, ge=0, le=60)
    min_salary: Salary | None = None
    max_job_age_days: int = Field(default=DEFAULT_JOB_AGE_DAYS, ge=0, le=MAX_JOB_AGE_DAYS)
    recent_discovery: bool = False
    # Asked by most Indian forms (Naukri, Darwinbox, Greenhouse for Indian companies); only fill forms, never
    # decide a match (2026-11-29). The amount is ``minimum``, as for the salary floor.
    current_ctc: Salary | None = Field(default=None, description="What the user is paid now (CTC).")
    notice_days: int | None = Field(default=None, ge=0, le=180, description="Notice period in days; 0: none.")
    notice_negotiable: bool | None = None
    exclude_companies: tuple[ShortText, ...] = ()
    exclude_keywords: tuple[ShortText, ...] = ()
    looking_for: str = Field(default="", max_length=2000)
    ruled_out: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def _salary_floor_has_a_minimum(self) -> Self:
        if self.min_salary is not None and self.min_salary.minimum is None:
            raise ValueError("min_salary needs a minimum amount")
        if self.current_ctc is not None and self.current_ctc.minimum is None:
            raise ValueError("current_ctc needs an amount")
        return self

    @property
    def today_only(self) -> bool:
        """Whether listings must have been published during the local calendar day."""
        return not self.recent_discovery and self.max_job_age_days == 0

    def job_cutoff(self, now: datetime) -> datetime:
        """The earliest eligible publication time for the profile's job window."""
        if self.recent_discovery:
            return now - timedelta(hours=RECENT_DISCOVERY_HOURS)
        return local_day_start(now) if self.today_only else now - timedelta(days=self.max_job_age_days)

    @property
    def work_countries(self) -> frozenset[str]:
        """Countries the user would work in on-site or hybrid (home always included)."""
        return self.countries | {self.home_country}

    @property
    def visa_free_countries(self) -> frozenset[str]:
        """Countries the user can work in without sponsorship (home always included)."""
        return self.authorized_countries | {self.home_country}


class Profile(BaseModel):
    """Everything matching needs about the user. Holds no name, email or phone number."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    preferences: Preferences
    skills: tuple[ShortText, ...] = Field(default=(), description="Skills listed on the resume.")
    resume_text: str = Field(default="", max_length=50_000, description="The master resume as plain text.")

    @property
    def version(self) -> str:
        """Short hash of the profile; matches are re-run when it changes."""
        # A field added later is left out while unset, so an upgrade alone does not re-run every match.
        left_out: set[str] = set() if self.preferences.languages else {"languages"}
        if self.preferences.max_job_age_days == DEFAULT_JOB_AGE_DAYS:
            left_out.add("max_job_age_days")
        if not self.preferences.recent_discovery:
            left_out.add("recent_discovery")
        # Form-only facts are always left out (2026-11-29): forms read them live, and a new notice period must
        # not re-run every match or re-make every tailored resume.
        left_out |= _FORM_ONLY
        return hashlib.sha256(self.model_dump_json(exclude={"preferences": left_out}).encode()).hexdigest()[
            :12
        ]


_FORM_ONLY = frozenset({"current_ctc", "notice_days", "notice_negotiable"})


LOGIC_VERSION = "21-experience-ceilings"


def match_version(profile: Profile) -> str:
    """The profile and matching logic used for a stored result."""
    return f"{profile.version}.{LOGIC_VERSION}"
