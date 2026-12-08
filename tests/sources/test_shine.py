"""Shine can be searched without a browser or login, with exact dates and stable IDs."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from sarthi.jobs.models import JobPosting
from sarthi.queue.tasks import RetryableError
from sarthi.sources.base import SearchQuery
from sarthi.sources.shine import ShineSource

NOW = datetime(2026, 12, 1, 18, tzinfo=UTC)


def listing(job_id: str, posted_at: str, **updates: Any) -> dict[str, Any]:
    return {
        "id": job_id,
        "detailUrl": f"/jobs/backend-engineer/acme/{job_id}?jobtype=rs#results",
        "companyName": "Acme",
        "title": "Backend Engineer",
        "postedAt": posted_at,
        "experienceLabel": "1 to 3 Yrs",
        "salaryLabel": "5 - 8 Lakh/Yr",
        "locations": ["Bengaluru", "United Arab Emirates"],
        "skills": ["Python", "Go"],
        **updates,
    }


def rendered(rows: list[dict[str, Any]], total: int | None = None) -> httpx.Response:
    payload = json.dumps({"totalCount": len(rows) if total is None else total, "jobs": rows})
    return httpx.Response(200, text=f"<script>self.__next_f.push({json.dumps([1, payload])})</script>")


def source_with(handler: Any) -> ShineSource:
    return ShineSource(clock=lambda: NOW, transport=httpx.MockTransport(handler))


async def test_discovers_recent_jobs_using_indian_local_time_and_canonical_ids() -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.shine.com"
        assert request.url.path == "/job-search/backend-engineer-jobs"
        assert request.url.params["sort"] == "1"
        return rendered(
            [
                listing("410", "2026-12-01T20:00:00"),
                listing("411", "2026-11-29T20:00:00"),
                listing("412", "not a timestamp"),
                listing("413", "2026-12-02T16:00:00"),
                listing("414", "2026-12-01T20:00:00", detailUrl="https://other.example/job/414"),
            ]
        )

    rows = await source_with(serve).fetch(
        SearchQuery(roles=("Backend Engineer",), countries=("IN",), published_since=NOW - timedelta(hours=36))
    )
    assert len(rows) == 1
    job = rows[0]
    assert (job.source, job.source_job_id) == ("shine", "410")
    assert str(job.url) == "https://www.shine.com/jobs/backend-engineer/acme/410"
    assert job.posted_at == datetime(2026, 12, 1, 14, 30, tzinfo=UTC)
    assert job.employer_posted_at is None
    assert job.country_codes == {"IN", "AE"}
    assert job.salary and (job.salary.minimum, job.salary.maximum) == (500_000, 800_000)
    assert "Experience: 1 to 3 Yrs" in job.description
    assert not job.description_complete


async def test_searches_multiple_roles_and_deduplicates_across_pages() -> None:
    paths: list[str] = []
    items = [listing("630", "2026-12-01T20:00:00"), listing("631", "2026-12-01T18:00:00")]

    def serve(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("engineer-jobs"):
            return rendered(items[:1], total=3)
        if request.url.path.endswith("engineer-jobs-2"):
            return rendered(items, total=3)
        return httpx.Response(404)

    jobs = await source_with(serve).fetch(
        SearchQuery(roles=("Backend Engineer", "Other Role"), countries=("IN",), results_per_search=3)
    )
    assert [job.source_job_id for job in jobs] == ["630", "631"]
    assert paths == [
        "/job-search/backend-engineer-jobs",
        "/job-search/backend-engineer-jobs-2",
        "/job-search/other-role-jobs",
    ]


async def test_skips_search_for_profiles_outside_india() -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Should not request {request.url}")

    jobs: list[JobPosting] = await source_with(unexpected).fetch(
        SearchQuery(roles=("Backend Engineer",), countries=("GB",))
    )
    assert jobs == []


@pytest.mark.parametrize("status", [200, 429])
async def test_unavailable_search_is_reported_through_scheduler(status: int) -> None:
    query = SearchQuery(roles=("Backend Engineer",), countries=("IN",))
    with pytest.raises(RetryableError, match=r"could not read|HTTP 429"):
        await source_with(lambda request: httpx.Response(status, text="<html>Unavailable</html>")).fetch(
            query
        )


@pytest.mark.parametrize(("years", "filters"), [(0, ["1", None]), (1, ["1", "2", None]), (5, [None])])
async def test_shine_uses_native_experience_filters_with_the_original_role(
    years: float, filters: list[str | None]
) -> None:
    seen: list[str | None] = []

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/job-search/backend-engineer-jobs"
        level = request.url.params.get("fexp")
        seen.append(level)
        newest = listing("27" + (level or "0"), "2026-12-01T20:00:00")
        return rendered([newest])

    results = await source_with(serve).fetch(
        SearchQuery(roles=("Backend Engineer",), countries=("IN",), experience_years=years)
    )
    assert seen == filters
    assert {job.source_job_id for job in results} == {"27" + (level or "0") for level in filters}


async def test_repeated_cards_do_not_consume_the_limit_for_filtered_searches() -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("fexp") != "1":
            return rendered([])
        ids = ["10", "11"]
        if request.url.path.endswith("-3"):
            ids = ["12", "13"]
        return rendered([listing(i, "2026-12-01T20:00:00") for i in ids], total=6)

    jobs = await source_with(serve).fetch(
        SearchQuery(roles=("Backend Engineer",), countries=("IN",), experience_years=0, results_per_search=3)
    )
    assert [j.source_job_id for j in jobs] == ["10", "11", "12"]
