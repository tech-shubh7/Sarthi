import httpx
import pytest

from sarthi.jobs.models import EmploymentType, RemoteType, Salary, SalaryPeriod
from sarthi.queue.tasks import RetryableError
from sarthi.sources.base import SearchQuery
from sarthi.sources.jobgether import JobgetherSource
from tests.matching.conftest import NOW

POST = {
    "id": "fit",
    "title": "Backend Engineer",
    "company": "Example Labs",
    "url": "https://jobgether.com/offer/fit",
    "location": "Asia, South Asia, APAC, India",
    "remote": "Full Remote",
    "contractType": "Full time",
    "experience": "Mid-level (2-5 years)",
    "salaryRange": "60000-80000 EUR",
    "postedAt": "2026-11-19T10:00:00Z",
}


async def test_reads_profile_search_paginates_deduplicates_and_preserves_constraints() -> None:
    pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url.copy_with(query=None)) == "https://jobgether.com/api/v1/jobs"
        params = request.url.params
        assert params["keyword"] == "Backend Engineer"
        assert params["locations"] == "india,united-states"
        assert params["sort"] == "date"
        assert params["includeHybrid"] == "true"
        assert params["limit"] == "25"
        page = params["page"]
        pages.append(page)
        if page == "1":
            jobs = [
                POST,
                {**POST, "url": "https://jobgether.com.attacker.example/offer/untrusted", "id": "unsafe"},
                {**POST, "url": 123, "id": "invalid"},
                {**POST, "id": "old", "postedAt": "2026-11-01T10:00:00Z"},
            ]
        else:
            jobs = [
                POST,
                {**POST, "id": "unknown", "postedAt": None, "location": "", "salaryRange": ""},
            ]
        return httpx.Response(200, json={"jobs": jobs, "pagination": {"hasMore": True}})

    source = JobgetherSource(transport=httpx.MockTransport(handler), clock=lambda: NOW)
    found = await source.fetch(
        SearchQuery(roles=("Backend Engineer", "Backend Engineer"), countries=("IN", "US"), hours_old=48)
    )
    assert pages == ["1", "2"]
    assert [job.source_job_id for job in found] == ["fit", "unknown"]
    listing, unknown = found
    assert listing.country_codes == listing.remote_countries == {"IN"}
    assert listing.remote_type is RemoteType.REMOTE
    assert listing.employment_type is EmploymentType.FULL_TIME
    assert listing.salary == Salary(currency="EUR", period=SalaryPeriod.YEAR, minimum=60_000, maximum=80_000)
    assert listing.apply_url is None and not listing.description_complete
    assert "2-5 years" in listing.description
    assert unknown.posted_at is None and not unknown.is_remote_anywhere


async def test_invalid_response_and_rate_limit_are_reported() -> None:
    def limit(request: httpx.Request) -> httpx.Response:
        assert "includeHybrid" not in request.url.params
        return httpx.Response(429, headers={"retry-after": "180"})

    query = SearchQuery(roles=("Developer",), remote=True)
    source = JobgetherSource(transport=httpx.MockTransport(limit))
    with pytest.raises(RetryableError, match="HTTP 429") as caught:
        await source.fetch(query)
    assert caught.value.retry_after == 180
    broken = JobgetherSource(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"jobs": None}))
    )
    with pytest.raises(RetryableError, match="unexpected shape"):
        await broken.fetch(query)
