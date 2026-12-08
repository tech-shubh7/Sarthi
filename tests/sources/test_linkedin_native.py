from datetime import UTC, datetime

import pytest

from sarthi.profile.hiring_posts import reviewed_posts
from sarthi.sources.linkedin_native import PostResult, _experience_ok, _job_url, stored_rows


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("Experience: Freshers to 3 Years", True),
        ("Experience: 1–4 years", True),
        ("Minimum 3 years of experience", False),
        ("Experience: 0-0 years", False),
        ("Experience: Freshers only", False),
        ("Join our growing team", False),
    ],
)
def test_one_year_requires_explicit_eligibility(text: str, kept: bool) -> None:
    assert _experience_ok(text, 1) is kept


def test_job_links_must_identify_one_linkedin_requisition() -> None:
    assert _job_url(["https://www.linkedin.com/jobs/view/software-engineer-123?utm_source=example"]) == (
        "https://www.linkedin.com/jobs/view/123/"
    )
    assert _job_url(["https://other.example/jobs/view/123"]) is None


def test_native_results_exclude_an_already_reviewed_post() -> None:
    activity = int(datetime(2026, 12, 7, tzinfo=UTC).timestamp() * 1000) << 22
    url = f"https://www.linkedin.com/posts/company_hiring-share-{activity}-abcd"
    result = PostResult(url, "Hiring an engineer", "0–2 years", "Open")
    first_run = stored_rows(None, [result])
    assert len(reviewed_posts(first_run)) == 1
    assert stored_rows(first_run, [result]) == "[]"


def test_linkedin_closed_label_and_duplicate_requisition() -> None:
    from sarthi.sources.linkedin_native import _CLOSED, dedupe_native  # noqa: PLC0415

    assert _CLOSED.search("Not currently accepting applications")
    req = "https://www.linkedin.com/jobs/view/123/"
    a = PostResult(
        "https://www.linkedin.com/posts/a-share-7500000000000000001", "Role", "First post", "Open", req
    )
    b = PostResult(
        "https://www.linkedin.com/posts/b-share-7500000000000000002", "Role", "Repost", "Open", req
    )
    assert dedupe_native([a, b]) == [a]
