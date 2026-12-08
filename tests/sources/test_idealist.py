import json
from datetime import UTC, datetime

import httpx

from sarthi.sources.base import SearchQuery
from sarthi.sources.idealist import IdealistSource


async def test_idealist_filters_titles_then_keeps_dated_jobs_with_real_descriptions() -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".xml"):
            urls = "".join(
                f"<url><loc>https://www.idealist.org/en/nonprofit-job/{str(i) * 32}-{role}</loc></url>"
                for i, role in enumerate(("software-engineer", "fundraiser"))
            )
            return httpx.Response(200, text=f"<urlset>{urls}</urlset>")
        assert request.url.path.endswith("-software-engineer")
        data = {
            "@type": "JobPosting",
            "title": "Software Engineer",
            "hiringOrganization": {"name": "Example nonprofit"},
            "jobLocation": {"address": {"addressCountry": "US"}},
            "datePosted": "2026-12-03T09:00:00Z",
            "description": "<p>Build accessible APIs.</p>",
        }
        return httpx.Response(200, text=f'<script type="application/ld+json">{json.dumps(data)}</script>')

    source = IdealistSource(
        transport=httpx.MockTransport(serve), clock=lambda: datetime(2026, 12, 3, 12, tzinfo=UTC)
    )
    query = SearchQuery(roles=("Software Engineer",), countries=("US",), hours_old=12)
    (job,) = await source.fetch(query)
    assert job.description == "Build accessible APIs."
    assert job.description_complete
    assert job.country_codes == {"US"}
