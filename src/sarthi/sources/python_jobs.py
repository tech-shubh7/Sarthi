"""Read descriptions from Python.org's RSS feed and publication times from its public jobs index."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup, Tag
from defusedxml import ElementTree

from sarthi.clock import Clock, utcnow
from sarthi.jobs.models import JobPosting
from sarthi.queue.tasks import RetryableError
from sarthi.sources import web
from sarthi.sources.base import SearchQuery

INDEX = "https://www.python.org/jobs/"


class PythonJobs:
    """Python Software Foundation community job board."""

    name = "feed:python-jobs"

    def __init__(self, *, clock: Clock = utcnow, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """Allow a fixed clock and local responses in tests."""
        self._clock = clock
        self._transport = transport

    async def fetch(self, query: SearchQuery) -> list[JobPosting]:
        """Join the feed to the index by posting URL, keeping the board's own dates."""
        async with web.client(self._transport) as http:
            index = await web.fetch(http, self.name, INDEX)
            feed = await web.fetch(http, self.name, INDEX + "feed/rss/")
        try:
            items = ElementTree.fromstring(feed.content)
        except ElementTree.ParseError as exc:
            raise RetryableError("Python.org returned invalid RSS") from exc
        descriptions = {
            item.findtext("link"): web.plain_text(item.findtext("description")) for item in items.iter("item")
        }
        board = BeautifulSoup(index.text, "html.parser").select_one("ol.list-recent-jobs")
        if board is None:
            raise RetryableError("Python.org job index is unavailable")
        now = self._clock()
        cutoff = query.published_since or now - timedelta(hours=query.hours_old or 72)
        jobs = []
        for card in board.select("li"):
            link = card.select_one(".listing-company-name a")
            date = card.select_one(".listing-posted time")
            line_break = card.select_one(".listing-company-name br")
            if not link or not date or not line_break:
                continue
            url = urljoin(INDEX, str(link.get("href") or ""))
            company = "".join(
                str(node) for node in line_break.next_siblings if not isinstance(node, Tag)
            ).strip()
            posted = web.parse_time(date.get("datetime"))
            if not url.startswith(INDEX) or not company or not posted or not cutoff <= posted <= now:
                continue
            location = card.select_one(".listing-location")
            jobs.append(
                JobPosting(
                    source="python-jobs",
                    url=url,
                    source_job_id=url.rstrip("/").split("/")[-1],
                    title=link.get_text(strip=True),
                    company=company,
                    posted_at=posted,
                    location_text=location.get_text(" ", strip=True) if location else "",
                    description=descriptions.get(url) or "",
                    description_complete=False,
                )
            )
        return jobs
