"""Role-specific public RSS feeds from Startup Jobs."""

from __future__ import annotations

import re
from datetime import timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from defusedxml import ElementTree
from pydantic import ValidationError

from sarthi.clock import Clock, utcnow
from sarthi.jobs.geo import location_codes
from sarthi.jobs.models import JobPosting, RemoteType, says_anywhere
from sarthi.queue.tasks import RetryableError
from sarthi.sources import web
from sarthi.sources.base import SearchQuery

if TYPE_CHECKING:
    import httpx

_FEED = "https://startup.jobs/feeds/jobs"
# Public feed slugs, verified against the role pages. Never send free-form profile text.
_ROLES = (
    (re.compile(r"\b(?:software|sde|swe)\b"), "software-engineer"),
    (re.compile(r"\b(?:back[ -]?end|node(?:\.?js)?)\b"), "backend-engineer"),
    (re.compile(r"\b(?:ai|genai|artificial intelligence)\b"), "ai-engineer"),
    (re.compile(r"\b(?:ml|machine learning)\b"), "machine-learning-engineer"),
    (re.compile(r"\bfull[ -]?stack\b"), "full-stack-developer"),
    (re.compile(r"\bdata engineer(?:ing)?\b"), "data-engineer"),
)


class StartupJobs:
    """Find recent jobs on bounded role feeds, then let the matcher read the full posting."""

    name = "search:startup-jobs"

    def __init__(self, *, clock: Clock = utcnow, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """Allow deterministic time and responses in tests."""
        self._clock = clock
        self._transport = transport

    async def fetch(self, query: SearchQuery) -> list[JobPosting]:
        """Read each relevant role feed once and combine by the site's posting link."""
        roles = " | ".join(query.roles).casefold()
        slugs = [slug for pattern, slug in _ROLES if pattern.search(roles)]
        if not slugs:
            return []
        now = self._clock()
        since = query.published_since or now - timedelta(hours=query.hours_old or 36)
        jobs: dict[str, JobPosting] = {}
        async with web.client(self._transport) as http:
            for slug in slugs:
                params = {"role": slug}
                if query.remote:
                    params["workplace"] = "remote"
                response = await web.fetch(http, self.name, _FEED, **params)
                try:
                    root = ElementTree.fromstring(response.content)
                except (ElementTree.ParseError, ValueError) as error:
                    raise RetryableError(f"{self.name}: invalid RSS response") from error
                channel = root.find("channel")
                if channel is None:
                    raise RetryableError(f"{self.name}: missing RSS channel")
                for row in channel.findall("item"):
                    date = web.parse_time(row.findtext("pubDate"))
                    if not date or not since <= date <= now:
                        continue
                    title, _, company = (row.findtext("title") or "").rpartition(" at ")
                    address = (row.findtext("description") or "").strip().splitlines()
                    location = web.plain_text(address[-1].split(" · ", 1)[0]) if address else ""
                    countries = location_codes(location)
                    remote = bool(re.search(r"\bremote\b", location, re.I))
                    if (
                        query.countries
                        and countries.isdisjoint(query.countries)
                        and not (remote and says_anywhere(location))
                    ):
                        continue
                    try:
                        link = urlsplit(row.findtext("link") or "")
                    except ValueError:
                        continue
                    if link.scheme != "https" or link.hostname != "startup.jobs" or not link.path.strip("/"):
                        continue
                    url = "https://startup.jobs" + link.path.rstrip("/")
                    try:
                        jobs[url] = JobPosting(
                            source="startup-jobs",
                            url=url,
                            title=web.plain_text(title),
                            company=re.sub(r"^bei\s+", "", web.plain_text(company)),
                            location_text=location[:300],
                            country_codes=countries,
                            remote_type=RemoteType.REMOTE if remote else RemoteType.UNKNOWN,
                            posted_at=date,
                            description_complete=False,
                        )
                    except ValidationError:
                        continue
        return list(jobs.values())
