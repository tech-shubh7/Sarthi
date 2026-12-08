"""Mistakes found by a manual audit of 557 real matches (2026-11-28), each pinned so it stays fixed."""

from datetime import timedelta

import pytest

from sarthi.ai.scoring import AiScore, MatchAnswers, MustHave, combine
from sarthi.apply.adapters import APPLIED_NOW
from sarthi.clock import local_day_start
from sarthi.jobs.geo import detect_terms
from sarthi.jobs.models import JobPosting
from sarthi.jobs.requirements import min_years_in_title, min_years_required, restore_ranges
from sarthi.matching.decide import Decision, Thresholds
from sarthi.matching.funnel import UNREAD_SCORE, evaluate
from sarthi.matching.rules import check_rules
from sarthi.profile.models import Profile
from tests.matching.conftest import NOW, make_job, make_profile


class SaysPerfect:
    """An AI that calls every job a perfect fit: what it said about empty postings."""

    available = True

    def __init__(self) -> None:
        self.calls = 0

    async def score(self, job: JobPosting, profile: Profile) -> AiScore | None:
        self.calls += 1
        return AiScore(100, 0.9, ("Strong match",))


@pytest.mark.parametrize("text", ["", "Apply now.", "Backend Engineer at a fintech in Bengaluru. " * 3])
async def test_a_relevant_title_is_shown_without_ai_even_when_the_description_is_missing(text: str) -> None:
    ai = SaysPerfect()
    result = await evaluate(
        make_job(description=text), make_profile(years_experience=1), NOW, Thresholds(hide_below=70), ai=ai
    )
    assert ai.calls == 0  # the AI would only be judging a title
    assert result.score == UNREAD_SCORE and result.decision is Decision.DIGEST
    assert result.outcome.rule == "unread"
    assert "could not read" in result.reasons[0]


async def test_identical_unread_jobs_get_the_same_place() -> None:
    """Empty "Backend Developer" postings were 70 at one company and hidden at 44 at another."""
    ai = SaysPerfect()
    profile = make_profile(years_experience=1)
    a = await evaluate(make_job(description="", company="Agent Alliance"), profile, NOW, ai=ai)
    b = await evaluate(
        make_job(description="", company="Apps For Bharath", country_codes=["IN"]), profile, NOW, ai=ai
    )
    assert (a.score, a.decision) == (b.score, b.decision) == (UNREAD_SCORE, Decision.DIGEST)


async def test_title_years_cannot_hide_the_stricter_body_requirement() -> None:
    ai = SaysPerfect()
    job = make_job(title="Backend Engineer (1-3y)", description="Requires 7.5 years of work experience.")
    result = await evaluate(job, make_profile(years_experience=3), NOW, ai=ai)
    assert (result.decision, ai.calls) == (Decision.HIDE, 0)
    assert "7.5+ years" in (result.outcome.hidden_because or "")


async def test_a_stated_experience_gap_is_hidden_before_ai_scoring() -> None:
    job = make_job(description="Minimum 3 years of professional experience. " + "Build Python APIs. " * 30)
    ai = SaysPerfect()
    result = await evaluate(job, make_profile(years_experience=2.5), NOW, ai=ai)
    assert (result.decision, result.outcome.rule, ai.calls) == (Decision.HIDE, "not_eligible", 0)


async def test_even_a_long_excerpt_is_unread() -> None:
    ai = SaysPerfect()
    job = make_job(description="Build and maintain Python web APIs. " * 30, description_complete=False)
    result = await evaluate(job, make_profile(), NOW, ai=ai)
    assert (result.decision, result.outcome.rule, ai.calls) == (Decision.DIGEST, "unread", 0)


async def test_a_job_kept_for_its_skills_not_its_title_is_never_near_perfect() -> None:
    job = make_job(
        title="MERN Stack Developer", description="Python, Go and AWS services, React screens. " * 8
    )
    result = await evaluate(job, make_profile(years_experience=1), NOW, ai=SaysPerfect())
    assert result.score <= 74


def _answers(**overrides: object) -> MatchAnswers:
    data: dict[str, object] = {
        "eligible": 1, "role_fit": 1, "skills_fit": 1, "seniority_fit": 1, "overall_fit": 1, "confidence": 1,
        "must_haves": [MustHave(need="Python", shown=True), MustHave(need="REST APIs", shown=True)],
    }  # fmt: skip
    return MatchAnswers.model_validate(data | overrides)


def test_the_most_important_must_have_missing_is_never_an_alert() -> None:
    shown = [MustHave(need=n, shown=True) for n in ("Python", "REST APIs", "PostgreSQL", "Docker", "Git")]
    top_missing = [MustHave(need="BigCommerce", shown=False), *shown]
    assert combine(_answers(must_haves=top_missing)) <= 70
    later_missing = [*shown, MustHave(need="Kafka", shown=False)]
    assert combine(_answers(must_haves=later_missing)) > 80


@pytest.mark.parametrize(
    ("text", "years"),
    [
        ("Hiring an IT Developer with 23 years of experience in React.js, Node.js", 23),
        ("Full Stack Engineer (24 Years Experience)", 24),
        ("Minimum 15 years of full time education. Minimum 7.5 years of experience in Python.", 7.5),
        ("Experience: 3-5 Years", 3),
        ("15+ years of experience leading platform teams", 15),  # a real senior ask stays
        ("12 years of experience in Java", 12),
    ],
)
def test_years_asked(text: str, years: float) -> None:
    assert min_years_required(text) == years


@pytest.mark.parametrize(
    ("text", "restored"),
    [
        ("Hiring with 37 years of experience", "Hiring with 3-7 years of experience"),
        ("(24 Years Experience)", "(24 Years Experience)"),
        ("15+ years of experience", "15+ years of experience"),
        ("2-3 years", "2-3 years"),
        ("a 23.5 years history", "a 23.5 years history"),
    ],
)
def test_the_ai_reads_a_lost_range_as_a_range(text: str, restored: str) -> None:
    assert restore_ranges(text) == restored


def test_a_title_preserves_intact_years_and_reads_bracketed_ranges() -> None:
    assert min_years_in_title("Full Stack Engineer (24 Years Experience)") == 24
    assert min_years_in_title("Backend Engineer (4-8y)") == 4


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("We build Contract Lifecycle Management software. Employment type: Full-time.", "full_time"),
        ("Write unit, integration and contract tests for our services.", None),
        ("Benefits: flexible schedule, health insurance.", None),
        ("This is a 6-month contract role with a possible extension.", "contract"),
        ("Job type: Part-time, 20 hours per week.", "part_time"),
        ("Job type: Full-time, Part-time", "full_time"),  # an Indeed list: full-time is offered
    ],
)
def test_the_kind_of_job_comes_from_its_terms_not_any_word(text: str, kind: str | None) -> None:
    assert detect_terms("Software Engineer", text).get("employment_type") == kind


@pytest.mark.parametrize("title", ["Software Engineer | $50 - $100/hr", "Gen AI Engineering | $50 per hr"])
def test_an_hourly_rate_is_not_an_hr_job(title: str) -> None:
    assert check_rules(make_job(title=title), make_profile(roles=["Software Engineer"])).eligible
    assert not check_rules(make_job(title="HR Executive"), make_profile(roles=["Software Engineer"])).eligible


@pytest.mark.parametrize(
    ("text", "sent"),
    [
        ("APPLICATION ENGINEER  ✓ Applied · just now  Share", True),  # Shine, in place on the job page
        ("Applied just now", True),
        ("You have successfully applied to this job", True),
        ("Apply now  Save job", False),
        ("Applied 3 weeks ago", False),  # an old mark: not this Submit
        ("Let's get you applied. Already on Example Jobs? Sign in to Apply", False),  # a sign-in wall
    ],
)
def test_a_boards_own_applied_mark_counts_as_sent(text: str, sent: bool) -> None:
    assert bool(APPLIED_NOW.search(text)) is sent


def test_a_title_still_names_the_kind() -> None:
    assert (
        detect_terms("Contract Python Developer", "Employment type: Full-time")["employment_type"]
        == "contract"
    )


def test_listing_preflight_does_not_dismiss_a_grade_the_full_posting_can_explain() -> None:
    candidate = make_profile(years_experience=1)
    listing = make_job(title="Backend Engineer II", description="")
    assert check_rules(listing, candidate).experience_gap
    assert check_rules(listing, candidate, match_experience=False).eligible
    assert check_rules(
        listing.model_copy(update={"description": "1 year of work experience"}), candidate
    ).eligible


@pytest.mark.parametrize(
    ("post", "decision", "why"),
    [
        ({"description": "Salary: 3 to 4 LPA"}, Decision.HIDE, "below your 500,000 minimum"),
        (
            {"salary": {"currency": "INR", "period": "month", "maximum": 40000}},
            Decision.HIDE,
            "below your 500,000 minimum",
        ),
        (
            {"description": "Salary: INR 25,000 - INR 35,000 per month"},
            Decision.HIDE,
            "below your 500,000 minimum",
        ),
        ({"salary": {"currency": "USD", "maximum": 65000}}, Decision.ALERT, "Pay is unverified"),
        ({"salary": None}, Decision.ALERT, "Pay is unverified"),
        ({"salary": {"currency": "INR", "period": "month", "maximum": 50000}}, Decision.ALERT, ""),
        ({"posted_at": NOW - timedelta(days=10), "fetched_at": NOW}, Decision.HIDE, "Published more than"),
    ],
)
async def test_salary_floor_and_publication_date_gate_strong_matches(post, decision, why) -> None:
    description = post.get("description", "")
    job = make_job(**(post | {"description": description + "\n" + "Build Python APIs at scale. " * 30}))
    profile = make_profile(min_salary={"currency": "INR", "minimum": 500000})
    result = await evaluate(job, profile, NOW, ai=SaysPerfect())
    assert result.decision is decision
    assert why in " ".join((result.outcome.hidden_because or "", *result.notes))


@pytest.mark.parametrize(
    ("days", "years", "home", "currency", "salary", "expected"),
    [
        (3, 5, "US", "USD", "Salary: USD 75k per year", Decision.HIDE),
        (30, 5, "US", "USD", "Salary: USD 75k per year", Decision.ALERT),
        (30, 1, "DE", "EUR", "Gehalt: EUR 75.000 pro Jahr", Decision.HIDE),
        (30, 5, "DE", "EUR", "Gehalt: EUR 85.000 pro Jahr", Decision.HIDE),
        (30, 5, "CA", "CAD", "Salary: CA$ 75k per year", Decision.ALERT),
        (30, 5, "AU", "AUD", "Salary: AUD 75k per year", Decision.ALERT),
        (30, None, "GB", "GBP", "Pay: GBP 75k per year", Decision.DIGEST),
    ],
)
async def test_matching_uses_each_profiles_age_pay_range_and_experience(
    days: int, years: float | None, home: str, currency: str, salary: str, expected: Decision
) -> None:
    profile = make_profile(
        home_country=home,
        max_job_age_days=days,
        years_experience=years,
        min_salary={"currency": currency, "minimum": 60_000, "maximum": 80_000},
    )
    job = make_job(
        country_codes=[home],
        posted_at=NOW - timedelta(days=8),
        description=f"Requires 2 years of work experience.\n{salary}\n" + "Build APIs in Python. " * 30,
    )
    assert (await evaluate(job, profile, NOW, ai=SaysPerfect())).decision is expected


@pytest.mark.parametrize("age, expected", [(None, False), (-1, False), (0, True), (1, False)])
def test_today_requires_a_publication_date_inside_the_local_day(age: int | None, expected: bool) -> None:
    start = local_day_start(NOW)
    now = start + timedelta(hours=1)
    dates = {-1: start - timedelta(seconds=1), 0: start, 1: now + timedelta(seconds=1)}
    job = make_job(posted_at=start, employer_posted_at=dates.get(age) if age is not None else None)
    profile = make_profile(max_job_age_days=0)
    rules = check_rules(job, profile, now=now, first_seen_at=now)
    assert rules.eligible is expected


def test_a_board_repost_dated_today_cannot_override_an_old_employer_date() -> None:
    start = local_day_start(NOW)
    now = start + timedelta(hours=2)
    job = make_job(posted_at=now, employer_posted_at=start - timedelta(days=1))
    rules = check_rules(job, make_profile(max_job_age_days=0), now=now)
    assert not rules.eligible
    assert "employer's publication date" in rules.blockers[0]


async def test_recent_board_date_allows_full_description_to_be_scored() -> None:
    ai = SaysPerfect()
    profile = make_profile(recent_discovery=True)
    result = await evaluate(make_job(posted_at=NOW - timedelta(hours=30)), profile, NOW, ai=ai)
    assert result.decision is Decision.ALERT
    assert result.ai_used and ai.calls == 1
    local = await evaluate(make_job(posted_at=NOW), profile, NOW)
    assert local.outcome.rule == "publication_unverified"


@pytest.mark.parametrize(
    "overrides, first_seen",
    [
        ({"posted_at": None}, NOW),
        ({"employer_posted_at": NOW - timedelta(days=5)}, NOW),
        ({"closed": True}, NOW),
        ({"expires_at": NOW}, NOW),
        ({}, NOW - timedelta(days=4)),
    ],
)
def test_recent_mode_rejects_unknown_old_seen_earlier_and_closed_listings(overrides, first_seen) -> None:
    job = make_job(**({"posted_at": NOW} | overrides))
    profile = make_profile(recent_discovery=True)
    assert not check_rules(job, profile, now=NOW, first_seen_at=first_seen).eligible


async def test_low_ai_score_keeps_exact_role_with_four_matching_skills_for_review() -> None:
    class LowScore(SaysPerfect):
        async def score(self, job: JobPosting, profile: Profile) -> AiScore | None:
            return AiScore(20, 0.9, ("Missing one preferred framework",))

    profile = make_profile(keywords=["python", "go", "aws", "redis"])
    job = make_job(description="Build and maintain Python and Go services using AWS and Redis. " * 8)
    result = await evaluate(job, profile, NOW, ai=LowScore())
    assert result.decision is Decision.DIGEST
    assert result.outcome.rule == "skill_gap_review"
    assert result.score <= 74
