from datetime import UTC, datetime

import httpx

from sarthi.sources.amazon import AmazonJobs
from sarthi.sources.base import SearchQuery
from sarthi.sources.python_jobs import PythonJobs

NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)


async def test_amazon_filters_by_country_and_date_and_collapses_repeat_roles() -> None:
    def search(request: httpx.Request) -> httpx.Response:
        assert request.url.params["country"] == "IND"
        base = {
            "id_icims": "82",
            "job_path": "/en/jobs/82/test",
            "country_code": "IND",
            "title": "Engineer",
            "description": "Build services.",
            "basic_qualifications": "Python",
            "posted_date": "December  3, 2026",
        }
        return httpx.Response(
            200, json={"jobs": [base, dict(base, posted_date="May 1, 2026"), dict(base, country_code="USA")]}
        )

    reader = AmazonJobs(clock=lambda: NOW, transport=httpx.MockTransport(search))
    jobs = await reader.fetch(SearchQuery(roles=("Engineer", "Developer"), countries=("IN",), hours_old=36))
    assert len(jobs) == 1
    assert jobs[0].employer_posted_at == jobs[0].posted_at
    assert jobs[0].country_codes == {"IN"} and "Python" in jobs[0].description


async def test_python_jobs_uses_index_date_and_joins_description_by_url() -> None:
    def read(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/rss/"):
            return httpx.Response(
                200,
                text="<rss><item><link>https://www.python.org/jobs/82/</link>"
                "<description>Build services.</description></item></rss>",
            )
        return httpx.Response(
            200,
            text='<ol class="list-recent-jobs"><li><span class="listing-company-name">'
            '<a href="/jobs/82/">Engineer</a><br/>Example Co</span><span class="listing-posted">'
            '<time datetime="2026-12-02T12:00:00Z"></time></span></li></ol>',
        )

    reader = PythonJobs(clock=lambda: NOW, transport=httpx.MockTransport(read))
    jobs = await reader.fetch(SearchQuery(hours_old=36))
    assert [(j.title, j.company, j.description) for j in jobs] == [
        ("Engineer", "Example Co", "Build services.")
    ]
    assert await reader.fetch(SearchQuery(hours_old=1)) == []
