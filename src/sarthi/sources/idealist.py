"""Discover nonprofit roles through Idealist's public sitemap and job schema."""

from __future__ import annotations

import re
from datetime import timedelta

import httpx
from defusedxml import ElementTree
from pydantic import ValidationError

from sarthi.clock import Clock, utcnow
from sarthi.jobs.models import JobPosting, RemoteType
from sarthi.queue.tasks import PermanentError, RetryableError
from sarthi.sources import web
from sarthi.sources.base import SearchQuery
from sarthi.sources.structured import description_text, find_job_posting

SITEMAP = "https://www.idealist.org/sitemap-jobs-en-1.xml"
JOB_URL = re.compile(r"https://www\.idealist\.org/en/[a-z-]+-job/([a-f0-9]{32})-([a-z0-9-]+)")
DETAIL_BUDGET = 20


def _terms(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.casefold()))


class IdealistSource:
    """Filter sitemap titles locally before downloading descriptions."""

    name = "search:idealist"

    def __init__(self, *, clock: Clock = utcnow, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """Allow fixed clocks and fixtures."""
        self._clock = clock
        self._transport = transport

    async def fetch(self, query: SearchQuery) -> list[JobPosting]:
        """Read a bounded set of likely matches using their actual publication dates."""
        roles = [words for role in query.roles if (words := _terms(role))]
        if not roles:
            return []
        now = self._clock()
        since = query.published_since or now - timedelta(hours=query.hours_old or 36)
        async with web.client(self._transport) as client:
            feed = await web.fetch(client, self.name, SITEMAP)
            try:
                root = ElementTree.fromstring(feed.content)
            except ElementTree.ParseError as error:
                raise RetryableError("Idealist returned an invalid sitemap") from error
            candidates = []
            for entry in root.findall("{*}url"):
                url = entry.findtext("{*}loc") or ""
                touched = web.parse_time(entry.findtext("{*}lastmod"))
                match = JOB_URL.fullmatch(url)
                if (
                    match
                    and (touched is None or touched >= since)
                    and any(role <= _terms(match[2]) for role in roles)
                ):
                    candidates.append((touched or now, url, match[1]))
            found: dict[str, JobPosting] = {}
            for _, url, identity in sorted(set(candidates), reverse=True)[:DETAIL_BUDGET]:
                try:
                    page = await web.fetch(client, self.name, url)
                except PermanentError as error:
                    if error.status in (404, 410):
                        continue
                    raise
                data = find_job_posting(page.text, url) or {}
                posted = web.publication_time(data.get("datePosted"))
                expires = web.closing_time(data.get("validThrough"))
                if posted is None or not since <= posted <= now or (expires and expires <= now):
                    continue
                place = data.get("jobLocation")
                locations = place if isinstance(place, list) else [place]
                addresses = [item.get("address") for item in locations if isinstance(item, dict)]
                countries = {
                    v.upper()
                    for a in addresses
                    if isinstance(a, dict)
                    and isinstance(v := a.get("addressCountry"), str)
                    and re.fullmatch("[a-zA-Z]{2}", v)
                }
                remote = data.get("jobLocationType") == "TELECOMMUTE"
                wrong_country = query.countries and countries.isdisjoint(query.countries)
                if (query.remote and not remote) or wrong_country:
                    continue
                org = data.get("hiringOrganization")
                text = description_text(data) or ""
                try:
                    found[identity] = JobPosting(
                        source="idealist",
                        source_job_id=identity,
                        url=url,
                        title=data.get("title"),
                        company=org.get("name") if isinstance(org, dict) else None,
                        posted_at=posted,
                        expires_at=expires,
                        country_codes=countries,
                        remote_type=RemoteType.REMOTE if remote else RemoteType.UNKNOWN,
                        description=text,
                        description_complete=bool(text),
                    )
                except ValidationError:
                    continue
                if len(found) >= query.results_per_search:
                    break
        return list(found.values())
