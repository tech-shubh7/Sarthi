import json
from datetime import UTC, datetime, timedelta

import httpx

from sarthi.jobs.models import EmploymentType
from sarthi.sources.base import SearchQuery
from sarthi.sources.ericsson import EricssonSource

NOW = datetime(2026, 12, 7, 15, tzinfo=UTC)


async def test_ericsson_checks_employer_date_and_only_requests_local_details() -> None:
    requested: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/pcsx/search":
            jobs = [
                {"positionUrl": "/careers/job/1", "postedTs": NOW.timestamp(), "locations": ["Noida, India"]},
                {
                    "positionUrl": "/careers/job/2",
                    "postedTs": NOW.timestamp(),
                    "locations": ["Paris, France"],
                },
                {"positionUrl": "/careers/job/3", "postedTs": NOW.timestamp(), "locations": ["Noida, India"]},
            ]
            return httpx.Response(200, json={"data": {"positions": jobs}})
        requested.append(request.url.path)
        date = NOW if request.url.path.endswith("/1") else NOW - timedelta(days=4)
        posting = {
            "@type": "JobPosting",
            "title": "Graduate Engineer Trainee",
            "employmentType": "FULL_TIME",
            "datePosted": date.isoformat(),
            "description": "<p>Build test automation.</p>",
        }
        return httpx.Response(200, text=f'<script type="application/ld+json">{json.dumps(posting)}</script>')

    source = EricssonSource(clock=lambda: NOW, transport=httpx.MockTransport(serve))
    jobs = await source.fetch(SearchQuery(countries=("IN",), experience_years=1, hours_old=36))
    assert requested == ["/careers/job/1", "/careers/job/3"]
    assert [job.source_job_id for job in jobs] == ["1"]
    assert jobs[0].employer_posted_at == NOW
    assert jobs[0].description == "Build test automation."
    assert jobs[0].employment_type is EmploymentType.FULL_TIME
