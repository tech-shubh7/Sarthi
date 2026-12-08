from datetime import UTC, datetime, timedelta

from sarthi.profile.hiring_posts import searches
from sarthi.sources.linkedin_posts import _analyse
from tests.matching.conftest import make_profile

NOW = datetime(2026, 12, 8, tzinfo=UTC)


def test_filters_recent_hiring_posts_and_extracts_experience() -> None:
    profile = make_profile(roles=["Backend Engineer"], years_experience=1)
    stamp = NOW - timedelta(days=2)
    activity = int(stamp.timestamp() * 1000) << 22
    link = f"https://in.linkedin.com/posts/recruiter_hiring-activity-{activity}-abc?utm_medium=social"
    post = _analyse(link, "Hiring a Backend Engineer", "Junior opening in Pune.", profile, NOW)
    assert post is not None and post.posted_at == stamp
    assert post.url == f"https://www.linkedin.com/posts/recruiter_hiring-activity-{activity}-abc"
    assert "Early-career wording" in post.signals
    assert _analyse(link, "Hiring an Accountant", "Apply for the finance role.", profile, NOW) is None
    assert (
        _analyse(link, "Hiring a Backend Engineer", "Apply today.", profile, NOW + timedelta(days=8)) is None
    )
    assert (
        _analyse(
            link.replace("linkedin.com", "linkedin.example"), "Hiring a Backend Engineer", "", profile, NOW
        )
        is None
    )


def test_searches_build_a_native_posts_link_from_profile_roles() -> None:
    (query,) = searches(make_profile(roles=["Backend Engineer"], years_experience=1))
    assert 'site:linkedin.com/posts "Backend Engineer"' in query.indexed
    assert "fresher OR junior" in query.indexed
    assert query.native.startswith("https://www.linkedin.com/search/results/content/?keywords=")
