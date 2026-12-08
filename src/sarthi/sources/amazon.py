"""Search Amazon's public employer listings by role and country, newest first."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import httpx
from pydantic import ValidationError

from sarthi.clock import Clock, utcnow
from sarthi.jobs.countries import ALPHA3
from sarthi.jobs.models import JobPosting
from sarthi.queue.tasks import RetryableError
from sarthi.sources import web
from sarthi.sources.base import SearchQuery

ROOT = "https://www.amazon.jobs"
PAGE_SIZE = 100


def _posting(row: dict[str, Any], country: str) -> JobPosting | None:
    identity = str(row.get("id_icims") or "")
    path = row.get("job_path")
    if not identity.isdecimal() or not isinstance(path, str) or not path.startswith(f"/en/jobs/{identity}/"):
        return None
    if row.get("country_code") != ALPHA3[country]:
        return None
    try:
        day = datetime.strptime(row["posted_date"], "%B %d, %Y").date()  # noqa: DTZ007
        posted = web.publication_time(day)
        description = web.plain_text(row.get("description"))
        sections = [description]
        for key, label in (
            ("basic_qualifications", "Required qualifications"),
            ("preferred_qualifications", "Preferred qualifications"),
        ):
            if body := web.plain_text(row.get(key)):
                sections.append(f"{label}\n{body}")
        return JobPosting(
            source="amazon",
            source_job_id=identity,
            url=ROOT + path,
            title=row["title"],
            company="Amazon",
            location_text=row.get("location") or "",
            country_codes={country},
            description="\n\n".join(sections),
            description_complete=bool(description),
            posted_at=posted,
            employer_posted_at=posted,
        )
    except (KeyError, TypeError, ValueError, ValidationError):
        return None


class AmazonJobs:
    """Read the employer search API without credentials."""

    name = "search:amazon"

    def __init__(self, *, clock: Clock = utcnow, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """Use the shared HTTP client and an injectable clock."""
        self._clock = clock
        self._transport = transport

    async def fetch(self, query: SearchQuery) -> list[JobPosting]:
        """Return distinct listings within the active discovery window."""
        now = self._clock()
        since = query.published_since or now - timedelta(hours=query.hours_old or 36)
        found: dict[str, JobPosting] = {}
        async with web.client(self._transport) as client:
            for country in query.countries:
                if country not in ALPHA3:
                    continue
                for role in query.roles:
                    for offset in range(0, query.results_per_search, PAGE_SIZE):
                        limit = min(PAGE_SIZE, query.results_per_search - offset)
                        data = await web.fetch_json(
                            client,
                            self.name,
                            ROOT + "/en/search.json",
                            base_query=role,
                            country=ALPHA3[country],
                            sort="recent",
                            offset=str(offset),
                            result_limit=str(limit),
                        )
                        if (
                            not isinstance(data, dict)
                            or data.get("error")
                            or not isinstance(data.get("jobs"), list)
                        ):
                            raise RetryableError("Amazon Jobs returned an invalid results page")
                        rows = data["jobs"]
                        for row in rows:
                            job = _posting(row, country) if isinstance(row, dict) else None
                            if job and job.posted_at and since <= job.posted_at <= now:
                                found[str(job.url)] = job
                        if len(rows) < limit:
                            break
        return list(found.values())
