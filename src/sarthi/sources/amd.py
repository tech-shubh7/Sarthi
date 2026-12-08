"""Read AMD's official public India listings."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from pydantic import ValidationError

from sarthi.clock import Clock, utcnow
from sarthi.jobs.models import JobPosting
from sarthi.queue.tasks import RetryableError
from sarthi.sources import web
from sarthi.sources.base import SearchQuery

if TYPE_CHECKING:
    import httpx

ROOT = "https://careers.amd.com"


class AmdSource:
    """The most recent India postings with the employer's publication time and description."""

    name = "search:amd"

    def __init__(self, *, clock: Clock = utcnow, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """Allow a fixed clock and transport for tests."""
        self._clock = clock
        self._transport = transport

    async def fetch(self, query: SearchQuery) -> list[JobPosting]:
        """Read dated roles from the public India listing."""
        if "IN" not in query.countries:
            return []
        now = self._clock()
        since = query.published_since or now - timedelta(hours=query.hours_old or 36)
        jobs: dict[str, JobPosting] = {}
        async with web.client(self._transport) as http:
            for page in range(1, 4):
                data = await web.fetch_json(
                    http,
                    self.name,
                    ROOT + "/api/jobs",
                    location="India",
                    limit="30",
                    page=str(page),
                    sortBy="posted_date",
                    descending="true",
                )
                rows = data.get("jobs") if isinstance(data, dict) else None
                if not isinstance(rows, list):
                    raise RetryableError(f"{self.name}: expected a public jobs list")
                dates = []
                for raw in rows:
                    row = raw.get("data") if isinstance(raw, dict) else None
                    if not isinstance(row, dict):
                        continue
                    date = web.publication_time(row.get("posted_date"))
                    if date:
                        dates.append(date)
                    slug = str(row.get("slug", ""))
                    if not slug.isascii() or not slug.isdigit() or not date or not since <= date <= now:
                        continue
                    if row.get("country_code") != "IN" and row.get("country") != "India":
                        continue
                    text = "\n".join(
                        dict.fromkeys(
                            web.plain_text(row[k])
                            for k in ("description", "responsibilities", "qualifications")
                            if isinstance(row.get(k), str)
                        )
                    ).strip()
                    try:
                        jobs[slug] = JobPosting(
                            source="amd",
                            source_job_id=slug,
                            url=ROOT + "/careers-home/jobs/" + slug,
                            title=row.get("title"),
                            company="AMD",
                            country_codes={"IN"},
                            location_text=str(
                                row.get("full_location") or row.get("location_name") or "India"
                            )[:300],
                            posted_at=date,
                            employer_posted_at=date,
                            description=text,
                            description_complete=bool(text),
                        )
                    except ValidationError:
                        continue
                if not rows or (dates and max(dates) < since):
                    break
        return list(jobs.values())
