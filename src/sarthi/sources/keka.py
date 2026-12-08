"""Jobs served by Keka's current public careers pages."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from pydantic import ValidationError

from sarthi.jobs.geo import location_codes
from sarthi.jobs.models import JobPosting
from sarthi.queue.tasks import RetryableError
from sarthi.sources import web

if TYPE_CHECKING:
    import httpx

_HOST = re.compile(r"[a-z0-9-]+\.keka\.com")


async def fetch_board(
    slug: str, name: str, transport: httpx.AsyncBaseTransport | None = None
) -> list[JobPosting] | None:
    """Read the default careers portal, or leave custom portals to the existing adapter."""
    if "://" in slug:
        parsed = urlsplit(slug)
        if parsed.scheme != "https" or parsed.path.rstrip("/") != "/careers":
            return None
        host = parsed.hostname or ""
    else:
        host = f"{slug}.keka.com"
    if not _HOST.fullmatch(host):
        return None
    origin = f"https://{host}"
    async with web.client(transport) as http:
        rows = await web.fetch_json(http, name, origin + "/careers/api/jobs/default/active")
        if not isinstance(rows, list):
            raise RetryableError(f"{name}: expected a Keka jobs list")
        if not rows:
            return []
        info = await web.fetch_json(http, name, origin + "/careers/api/organization/default/careerportalinfo")
    company = info.get("name") if isinstance(info, dict) else None
    if not isinstance(company, str) or not company.strip():
        raise RetryableError(f"{name}: Keka careers portal omitted the employer name")
    jobs: dict[str, JobPosting] = {}
    for row in rows:
        if not isinstance(row, dict) or not str(row.get("id", "")).isdigit():
            continue
        key = str(row["id"])
        places = [p for p in (row.get("jobLocations") or []) if isinstance(p, dict)]
        labels = [
            ", ".join(str(p[k]) for k in ("city", "state", "countryName") if p.get(k))
            or str(p.get("name", ""))
            for p in places
        ]
        location = "; ".join(dict.fromkeys(filter(None, labels)))
        countries = location_codes(location) | {
            code
            for p in places
            if isinstance(code := p.get("countryCode"), str) and re.fullmatch("[A-Z]{2}", code)
        }
        date = web.publication_time(row.get("publishedOn"))
        text = web.plain_text(row.get("description") if isinstance(row.get("description"), str) else None)
        experience = row.get("experience")
        if isinstance(experience, str) and (
            years := re.fullmatch(
                r"\s*(\d+(?:\.\d+)?(?:\s*[-\u2013]\s*\d+(?:\.\d+)?)?\+?)\s*(?:years?)?\s*", experience, re.I
            )
        ):
            text = f"{text}\nRequired experience: {years[1]} years" if text else ""
        try:
            jobs[key] = JobPosting(
                source="keka",
                source_job_id=key,
                url=origin + "/careers/jobdetails/" + key,
                title=row.get("title"),
                company=company,
                location_text=location[:300],
                country_codes=countries,
                posted_at=date,
                employer_posted_at=date,
                description=text,
                description_complete=bool(text),
            )
        except ValidationError:
            continue
    return list(jobs.values())
