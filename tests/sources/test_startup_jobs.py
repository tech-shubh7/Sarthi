from email.utils import format_datetime

import httpx

from sarthi.sources.base import SearchQuery
from sarthi.sources.startup_jobs import StartupJobs
from tests.conftest import FakeClock


async def test_role_feeds_filter_location_and_merge_tracking_urls(clock: FakeClock) -> None:
    date = format_datetime(clock())

    def serve(request: httpx.Request) -> httpx.Response:
        role = request.url.params["role"]
        assert role in {"backend-engineer", "software-engineer"}
        return httpx.Response(
            200,
            text=f"""<rss><channel>
              <item><title>Backend Engineer at Acme</title>
                <link>https://startup.jobs/backend-1?utm_campaign={role}</link>
                <description>Teaser

Bengaluru, India</description><pubDate>{date}</pubDate></item>
              <item><title>Backend Engineer at Elsewhere</title>
                <link>https://startup.jobs/backend-2</link>
                <description>Toronto, Canada</description><pubDate>{date}</pubDate></item>
            </channel></rss>""",
        )

    jobs = await StartupJobs(clock=clock, transport=httpx.MockTransport(serve)).fetch(
        SearchQuery(roles=("Backend Engineer", "Software Engineer"), countries=("IN",))
    )
    (job,) = jobs
    assert job.company == "Acme"
    assert job.country_codes == {"IN"}
    assert job.title_only
    assert str(job.url) == "https://startup.jobs/backend-1"
