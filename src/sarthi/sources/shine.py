"""Discover recent roles from Shine's public, server-rendered India search pages."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from pydantic import ValidationError

from sarthi.clock import Clock, utcnow
from sarthi.jobs.dedupe import shine_job_id
from sarthi.jobs.geo import location_codes
from sarthi.jobs.models import JobPosting
from sarthi.jobs.pay import disclosed_pay
from sarthi.queue.tasks import PermanentError, RetryableError
from sarthi.sources import web
from sarthi.sources.base import SearchQuery

ROOT = "https://www.shine.com"
INDIA = ZoneInfo("Asia/Kolkata")
MAX_PAGES = 3
FRESHER_FILTER = "1"
FIRST_YEARS_FILTER = "2"
DEFAULT_LOOK_BACK_HOURS = 36
_FLIGHT_CHUNK = re.compile(r"self\.__next_f\.push\((\[1,.*?\])\)</script>", re.S)
_LISTINGS = re.compile(r'"totalCount"\s*:\s*(\d+)\s*,\s*"jobs"\s*:\s*(\[)')
_SLUG_WORDS = re.compile(r"[\W_]+")


def _data(html: str) -> tuple[int, list[dict[str, Any]]]:
    """Read the listing data embedded in the same HTML that renders the public search cards."""
    chunks = "".join(
        payload[1]
        for chunk in _FLIGHT_CHUNK.finditer(html)
        if isinstance(payload := json.loads(chunk[1]), list)
        and len(payload) > 1
        and isinstance(payload[1], str)
    )
    match = _LISTINGS.search(chunks)
    if match is None:
        raise ValueError("Shine search page has no listings block")
    rows, _ = json.JSONDecoder().raw_decode(chunks, match.start(2))
    return int(match[1]), [item for item in rows if isinstance(item, dict)]


def _strings(items: object) -> Iterable[str]:
    return (
        (item for item in items if isinstance(item, str) and item.strip()) if isinstance(items, list) else ()
    )


def _parse_posted_at(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        date = datetime.fromisoformat(raw)
    except ValueError:
        return None
    # Shine renders these timestamps in India time when the search data omits the offset.
    return (date if date.tzinfo is not None else date.replace(tzinfo=INDIA)).astimezone(UTC)


def _posting(item: dict[str, Any]) -> JobPosting | None:
    detail = item.get("detailUrl")
    if not isinstance(detail, str) or not detail.startswith("/jobs/"):
        return None
    url = ROOT + detail.split("?", 1)[0].split("#", 1)[0]
    identity = shine_job_id(url)
    if identity is None or str(item.get("id") or "") != identity:
        return None
    date = _parse_posted_at(item.get("postedAt"))
    if date is None:
        return None
    locations = list(_strings(item.get("locations")))
    skills = ", ".join(_strings(item.get("skills")))
    experience = item.get("experienceLabel")
    salary_label = item.get("salaryLabel")
    pay = (
        disclosed_pay("Salary: " + salary_label.replace("Lakh/Yr", "LPA"))
        if isinstance(salary_label, str)
        else None
    )
    description = "\n".join(
        ([f"Experience: {experience}"] if isinstance(experience, str) and experience else [])
        + ([f"Skills: {skills}"] if skills else [])
    )
    try:
        return JobPosting.model_validate(
            {
                "source": "shine",
                "source_job_id": identity,
                "url": url,
                "title": item.get("title"),
                "company": item.get("companyName"),
                "location_text": "; ".join(locations)[:300],
                "country_codes": set().union(*(location_codes(place) for place in locations)),
                "description": web.plain_text(description),
                "description_complete": False,
                "salary": pay,
                "posted_at": date,
            }
        )
    except ValidationError:
        return None


class ShineSource:
    """Search public Shine result pages from newest to oldest for India-based roles."""

    name = "boards:shine"

    def __init__(self, *, clock: Clock = utcnow, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """Use the shared HTTP client and clock, with injection for tests."""
        self._clock = clock
        self._transport = transport

    async def fetch(self, query: SearchQuery) -> list[JobPosting]:
        """Return distinct recent listings for the requested roles."""
        if "IN" not in query.countries:
            return []
        slugs = tuple(
            dict.fromkeys(
                slug for role in query.roles if (slug := _SLUG_WORDS.sub("-", role.casefold()).strip("-"))
            )
        )
        targets: list[tuple[str, str | None]] = []
        if query.early_career:
            # Shine exposes a fresher bucket and a separate bucket that includes one-year roles.
            filters: tuple[str, ...] = (FRESHER_FILTER,)
            if query.experience_years is not None and query.experience_years >= 1:
                filters += (FIRST_YEARS_FILTER,)
            targets.extend((slug, level) for level in filters for slug in slugs)
        targets.extend((slug, None) for slug in slugs)
        now = self._clock()
        cutoff = query.published_since or now - timedelta(hours=query.hours_old or DEFAULT_LOOK_BACK_HOURS)
        found: dict[str, JobPosting] = {}
        async with web.client(self._transport) as http:
            http.follow_redirects = False
            for slug, experience_filter in targets:
                for posting in await self._search(
                    http, slug, query.results_per_search, cutoff, now, experience_filter=experience_filter
                ):
                    found.setdefault(str(posting.source_job_id), posting)
        return sorted(found.values(), key=lambda posting: posting.posted_at or cutoff, reverse=True)

    async def _search(  # noqa: PLR0913 (request and search bounds are independent)
        self,
        http: httpx.AsyncClient,
        slug: str,
        limit: int,
        cutoff: datetime,
        now: datetime,
        *,
        experience_filter: str | None,
    ) -> list[JobPosting]:
        found: dict[str, JobPosting] = {}
        first_page_size = 0
        base = f"{ROOT}/job-search/{quote(slug)}-jobs"
        params = {"sort": "1"}
        if experience_filter is not None:
            params["fexp"] = experience_filter
        for page in range(1, MAX_PAGES + 1):
            url = base if page == 1 else f"{base}-{page}"
            try:
                response = await web.fetch(http, self.name, url, **params)
            except PermanentError as error:
                if error.status == httpx.codes.NOT_FOUND:
                    break
                raise
            final = response.url
            if final.scheme != "https" or final.host not in {"www.shine.com", "shine.com"}:
                raise RetryableError(f"{self.name}: search redirected outside Shine")
            try:
                total, rows = _data(response.text)
            except ValueError as error:
                raise RetryableError(f"{self.name}: could not read public search results") from error
            dates = [date for item in rows if (date := _parse_posted_at(item.get("postedAt"))) is not None]
            if page == 1:
                first_page_size = len(rows)
            for item in rows:
                posting = _posting(item)
                if posting and posting.posted_at and cutoff <= posting.posted_at <= now:
                    found.setdefault(str(posting.source_job_id), posting)
            if not rows or total <= (page - 1) * first_page_size + len(rows) or len(found) >= limit:
                break
            if len(dates) == len(rows) and all(date < cutoff for date in dates):
                break
        return list(found.values())[:limit]
