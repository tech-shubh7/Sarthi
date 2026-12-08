"""Layer 1 of the match funnel: hard yes/no rules, decided in code before any AI call.

Unknown facts never hide a job: they pass with a note ("visa sponsorship not mentioned"), so the user, or the
AI layer, can judge. Only facts the job states can rule it out.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from sarthi.jobs.eligibility import (
    citizenship_restrictions,
    language_requirements,
    level_name,
    spoken_languages,
)
from sarthi.jobs.geo import country_name, seniority_of
from sarthi.jobs.models import EmploymentType, JobPosting, RemoteType, Sponsorship
from sarthi.jobs.pay import comparable_pay, disclosed_pay
from sarthi.jobs.requirements import (
    EARLY_CAREER_YEARS,
    LEVEL_MIN_YEARS,
    SENIOR_DUTIES_NEEDED,
    min_years_in_title,
    min_years_required,
    senior_duties,
    years_tolerance,
)
from sarthi.jobs.scam import check as scam_check
from sarthi.jobs.stack import missing_stack
from sarthi.profile.models import Profile, RemotePreference

LOCATION_FIT_POINTS = 15
LOCATION_UNSURE_POINTS = 9


@dataclass(frozen=True, slots=True)
class RulesResult:
    """Whether the job can be for this user, location points, and notes for the message."""

    eligible: bool
    location_points: int = 0
    blockers: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    scam_risk: str = "low"
    experience_gap: bool = False
    salary_unverified: bool = False
    publication_unverified: bool = False

    @property
    def review_reason(self) -> str | None:
        """The first unresolved requirement that limits match confidence."""
        for reason, unresolved in (
            ("experience_gap", self.experience_gap),
            ("publication_unverified", self.publication_unverified),
        ):
            if unresolved:
                return reason
        return None


@dataclass
class _Verdict:
    experience_gap: bool = False
    salary_unverified: bool = False
    publication_unverified: bool = False
    blockers: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    location_points: int = 0


def _names(codes: frozenset[str] | set[str]) -> str:
    return ", ".join(sorted(country_name(c) for c in codes))


def _contains_word(text: str, word: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(word.lower())}(?![a-z0-9])", text) is not None


def _check_remote(job: JobPosting, profile: Profile, verdict: _Verdict) -> None:
    prefs = profile.preferences
    if prefs.remote is RemotePreference.NO:
        verdict.blockers.append("Remote only, and you want on-site or hybrid work")
        return
    if job.is_remote_anywhere:
        verdict.location_points = LOCATION_FIT_POINTS
        verdict.notes.append("Remote, open worldwide")
    elif prefs.home_country in job.remote_countries:
        verdict.location_points = LOCATION_FIT_POINTS
        verdict.notes.append(f"Remote, open to people in {country_name(prefs.home_country)}")
    elif not job.remote_countries:  # a restriction Sarthi cannot place: a time zone, an unknown city
        verdict.location_points = LOCATION_UNSURE_POINTS
        verdict.notes.append(f"Remote, but limited to “{job.location_text[:80]}”: check it includes you")
    else:
        verdict.blockers.append(f"Remote only for people in {_names(job.remote_countries)}")


def _check_on_site(job: JobPosting, profile: Profile, verdict: _Verdict) -> None:
    prefs = profile.preferences
    if prefs.remote is RemotePreference.ONLY and job.remote_type in (RemoteType.ONSITE, RemoteType.HYBRID):
        verdict.blockers.append(f"{job.remote_type.value.capitalize()} job, and you want remote only")
        return
    if not job.country_codes:
        verdict.location_points = LOCATION_UNSURE_POINTS
        verdict.notes.append("Location country not stated")
        return
    workable = job.country_codes & prefs.work_countries
    if not workable:
        verdict.blockers.append(f"Located in {_names(job.country_codes)}, outside your countries")
        return
    verdict.location_points = LOCATION_FIT_POINTS
    if workable & prefs.visa_free_countries:
        return
    if job.visa_sponsorship is Sponsorship.NO:
        verdict.blockers.append(f"No visa sponsorship, and you need one for {_names(workable)}")
    elif job.visa_sponsorship is Sponsorship.YES:
        verdict.notes.append("Offers visa sponsorship")
    else:
        verdict.notes.append(f"Visa sponsorship not mentioned (you need one for {_names(workable)})")


_INTERN_TITLE = re.compile(r"\bintern(?:ship)?s?\b|\bapprentice(?:ship)?s?\b", re.I)


def _employment_type(job: JobPosting) -> EmploymentType:
    """The kind of contract; an intern title wins over what the source said ("MERN Developer Intern")."""
    return EmploymentType.INTERNSHIP if _INTERN_TITLE.search(job.title) else job.employment_type


# Job families that are not engineering, read from the title. A target role naming the family ("Sales
# Engineer", "Support Engineer") keeps such jobs.
_OTHER_FAMILIES: dict[str, str] = {
    "sales": r"\bsales\b|\bbusiness development\b|\bpre-?sales\b",
    "marketing": r"\bmarketing\b|\bsocial media\b|\bseo\b|\bcontent writer\b",
    # "hr" alone, never a rate ("$50/hr", "per hr": an engineering gig, hidden as recruiting on 2026-11-28).
    "recruiting": r"\brecruit(?:er|ing|ment)\b|\btalent acquisition\b|(?<!/)(?<!per )\bhr\b"
    r"|\bhuman resources\b",
    "support": r"\b(?:production|application|desktop|technical|it|customer|l[123])\s+support\b"
    r"|\bhelp\s*desk\b|\bsupport (?:engineer|analyst|specialist|executive)\b",
    "teaching": r"\btrainer\b|\bteacher\b|\btutor\b|\bfaculty\b|\blecturer\b",
    "project management": r"\bscrum master\b|\bproject manager\b|\bprogram manager\b|\bdelivery manager\b",
    "operations": r"\bfield service\b|\btechnician\b|\bback office\b|\bdata entry\b|\bcall cent(?:er|re)\b",
    "testing": r"\bqa\b|\bquality (?:assurance|analyst|engineer(?:ing)?)\b|\bsdet\b|\btester\b|\bin test\b"
    r"|\b(?:software|automation|manual|performance)\s+test(?:ing)?\b|\btest(?:ing)?\s+(?:engineer|analyst|lead)\b",
    "embedded or hardware": r"\bembedded\b|\bfirmware\b|\bvlsi\b|\bfpga\b|\basic\b|\bhardware\b|\bpcb\b",
    # "Accounts Executive" (plural) is bookkeeping in Singapore, Malaysia and India, not sales ("Account
    # Executive"): seen live as instant alerts for a salesperson, 2026-11-27.
    "accounting": r"\baccounts\s+(?:executive|assistant|officer|clerk|payable|receivable|associate)\b"
    r"|\baccountant\b|\bbookkeep|\baccounting\s+(?:executive|assistant|officer|clerk|manager|specialist)\b",
}


_MANAGES = re.compile(r"\b(?:manager|head|director|lead|vp)\b", re.I)


def _check_family(job: JobPosting, profile: Profile, verdict: _Verdict) -> None:
    wanted = " | ".join(profile.preferences.roles).lower()
    for family, pattern in _OTHER_FAMILIES.items():
        if re.search(pattern, job.title, re.I) and not re.search(pattern, wanted, re.I):
            verdict.blockers.append(f"Looks like a {family} job, not one of your target roles")
            return


def _check_stack(job: JobPosting, profile: Profile, verdict: _Verdict) -> None:
    missing = missing_stack(job.title, (*profile.skills, *profile.preferences.keywords))
    if missing:
        verdict.blockers.append(f"Built around {', '.join(sorted(missing))}, which is not in your skills")


def _check_job_terms(job: JobPosting, profile: Profile, verdict: _Verdict, *, match_experience: bool) -> None:
    prefs = profile.preferences
    kind = _employment_type(job)
    if kind is not EmploymentType.UNKNOWN and kind not in prefs.employment_types:
        verdict.blockers.append(f"{kind.value.replace('_', '-').capitalize()} role")
    years = prefs.years_experience
    if not match_experience:
        return
    level = seniority_of(job.title)
    if level == "manager" and any(_MANAGES.search(role) for role in prefs.roles):
        level = None  # the user wants manager roles: "manager" names the job, not a level above them
    stated = (min_years_in_title(job.title), min_years_required(job.description))
    needed = max((minimum for minimum in stated if minimum is not None), default=None)
    level_years = LEVEL_MIN_YEARS.get(level or "")
    if years is None:
        if needed is not None or level_years is not None:
            verdict.experience_gap = True
            verdict.notes.append("Set your years of experience to verify this posting's requirements")
        return
    # "II" or "Intermediate" is a company's own grade: Google's "Software Engineer II" asks for 1 year.
    # When the posting states its years, they decide; a senior, lead or higher title still decides alone.
    if level == "mid" and needed is not None:
        level_years = None
    if level != "mid" and level_years is not None and level_years > years + years_tolerance(years):
        verdict.blockers.append(
            f"{level.capitalize() if level else ''} level role; you have {years:g} year(s)"
        )
        return
    if needed is not None:
        if needed > years:
            verdict.blockers.append(f"Asks for {needed:g}+ years of experience; you have {years:g}")
        return
    if level_years is not None and level_years > years:
        verdict.experience_gap = True
        verdict.notes.append(f"{(level or '').capitalize()} grade; verify its experience requirements")
    duties = senior_duties(f"{job.title}\n{job.description}")
    if years < EARLY_CAREER_YEARS and len(duties) >= SENIOR_DUTIES_NEEDED:
        # No level in the title and no years asked, but the duties are a senior's (roadmap, mentoring).
        verdict.blockers.append(
            f"Senior-level duties ({', '.join(duties[:2])}) for {years:g} year(s) of experience"
        )


def _check_pay(job: JobPosting, profile: Profile, verdict: _Verdict) -> None:
    """A published maximum below the user's floor rules out comparable offers."""
    floor = profile.preferences.min_salary
    if floor is None or floor.minimum is None:
        return
    offer = job.salary or disclosed_pay(job.description)
    upper = comparable_pay(offer.maximum, offer, floor) if offer and offer.maximum is not None else None
    lower = comparable_pay(offer.minimum, offer, floor) if offer and offer.minimum is not None else None
    if upper is not None and upper < floor.minimum:
        verdict.blockers.append(
            f"Pays up to {floor.currency} {upper:,.0f} per {floor.period.value}, "
            f"below your {floor.minimum:,.0f} minimum"
        )
    elif floor.maximum is not None and lower is not None and lower > floor.maximum:
        verdict.blockers.append(
            f"Starts at {floor.currency} {lower:,.0f} per {floor.period.value}, "
            f"above your {floor.maximum:,.0f} maximum"
        )
    else:
        floor_verified = upper is not None or (lower is not None and lower >= floor.minimum)
        ceiling_verified = (
            floor.maximum is None or lower is not None or (upper is not None and upper <= floor.maximum)
        )
        if not (floor_verified and ceiling_verified):
            verdict.salary_unverified = True
            verdict.notes.append(
                f"Pay is unverified against your {floor.currency} {floor.minimum:,.0f} minimum"
            )


def _check_exclusions(job: JobPosting, profile: Profile, verdict: _Verdict) -> None:
    prefs = profile.preferences
    company = job.company.lower()
    for excluded in prefs.exclude_companies:
        if excluded.lower() in company:
            verdict.blockers.append(f"Excluded company: {excluded}")
            return
    text = f"{job.title}\n{job.description}".lower()
    for word in prefs.exclude_keywords:
        if _contains_word(text, word):
            verdict.blockers.append(f"Contains excluded keyword: {word}")
            return


def _check_eligibility(job: JobPosting, profile: Profile, verdict: _Verdict) -> None:
    """Citizenship, permanent residency or clearance the posting requires.

    A country the user needs no visa for counts as theirs: the profile does not record citizenship.
    """
    text = f"{job.title}\n{job.description}"
    own = profile.preferences.visa_free_countries
    for restriction in citizenship_restrictions(text):
        countries = (
            {restriction.country} if restriction.country else set(job.country_codes | job.remote_countries)
        )
        if not countries:
            verdict.notes.append(f"Asks for “{restriction.phrase}”: check that includes you")
        elif not countries & own:
            verdict.blockers.append(
                f"Only for citizens or residents of {_names(countries)} (“{restriction.phrase}”)"
            )
            return


def _check_languages(job: JobPosting, profile: Profile, verdict: _Verdict) -> None:
    """Languages the posting requires: one the user lacks is a blocker, a higher level than theirs a note."""
    spoken = spoken_languages(profile.preferences.languages)
    listed = bool(profile.preferences.languages)  # nothing listed yet: say so, never hide the job
    for ask in language_requirements(f"{job.title}\n{job.description}"):
        if ask.language not in spoken:
            if listed:
                verdict.blockers.append(
                    f"Requires {ask.language} (“{ask.phrase}”), not one of your languages"
                )
            else:
                verdict.notes.append(
                    f"Requires {ask.language} (“{ask.phrase}”): add the languages you speak in Settings"
                )
            return
        own = spoken[ask.language]
        if ask.level is not None and own is not None and ask.level > own:
            verdict.notes.append(
                f"Asks for {ask.language} at {level_name(ask.level)}; you listed {level_name(own)}"
            )


def _check_job_date(
    job: JobPosting, profile: Profile, verdict: _Verdict, now: datetime, first_seen_at: datetime | None
) -> None:
    preferences = profile.preferences
    if preferences.today_only:
        verified = job.employer_posted_at
        if verified is None or not preferences.job_cutoff(now) <= verified <= now:
            verdict.blockers.append("The employer's publication date is unavailable or outside today")
        return
    if preferences.recent_discovery:
        _check_recent_discovery(job, verdict, preferences.job_cutoff(now), now, first_seen_at)
        return
    date = job.posted_at or first_seen_at
    if date is not None and date < preferences.job_cutoff(now):
        label = "Published" if job.posted_at is not None else "First seen"
        verdict.blockers.append(f"{label} more than {preferences.max_job_age_days} days ago")


def _check_recent_discovery(
    job: JobPosting, verdict: _Verdict, cutoff: datetime, now: datetime, first_seen_at: datetime | None
) -> None:
    date = job.employer_posted_at or job.posted_at
    if date is None or not cutoff <= date <= now or (first_seen_at is not None and first_seen_at < cutoff):
        verdict.blockers.append(
            "No recent publication date, or this listing was already known outside the window"
        )
        return
    if job.employer_posted_at is None:
        verdict.publication_unverified = True
        verdict.notes.append("Publication date reported by the source. Verify it on the employer's page.")


def check_rules(
    job: JobPosting,
    profile: Profile,
    *,
    match_experience: bool = True,
    now: datetime | None = None,
    first_seen_at: datetime | None = None,
) -> RulesResult:
    """Apply every hard rule to ``job``."""
    verdict = _Verdict()
    if job.closed or (now is not None and job.expires_at is not None and job.expires_at <= now):
        verdict.blockers.append("This listing is closed or expired")
    if now is not None:
        _check_job_date(job, profile, verdict, now, first_seen_at)

    _check_exclusions(job, profile, verdict)
    _check_eligibility(job, profile, verdict)
    _check_languages(job, profile, verdict)
    if job.remote_type is RemoteType.REMOTE:
        _check_remote(job, profile, verdict)
    else:
        _check_on_site(job, profile, verdict)
    _check_job_terms(job, profile, verdict, match_experience=match_experience)
    _check_pay(job, profile, verdict)
    _check_stack(job, profile, verdict)
    _check_family(job, profile, verdict)
    scam = scam_check(job.description)
    if scam.risk == "high":
        verdict.blockers.append("Looks like a scam: " + "; ".join(scam.signals))
    elif scam.risk == "medium":
        verdict.notes.append("Possible scam signs: " + "; ".join(scam.signals))
    return RulesResult(
        eligible=not verdict.blockers,
        location_points=verdict.location_points if not verdict.blockers else 0,
        blockers=tuple(verdict.blockers),
        notes=tuple(verdict.notes),
        scam_risk=scam.risk,
        experience_gap=verdict.experience_gap,
        salary_unverified=verdict.salary_unverified,
        publication_unverified=verdict.publication_unverified,
    )
