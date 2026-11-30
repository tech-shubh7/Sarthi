"""Profile-based discovery through Jobgether's public job search API."""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx

from sarthi.clock import Clock, utcnow
from sarthi.jobs import countries
from sarthi.jobs.geo import COUNTRIES, location_codes
from sarthi.jobs.models import EmploymentType, JobPosting, RemoteType, Salary
from sarthi.jobs.pay import disclosed_pay
from sarthi.queue.tasks import RetryableError
from sarthi.sources import web
from sarthi.sources.base import SearchQuery

API = "https://jobgether.com/api/v1/jobs"
PAGE_SIZE = 25
MAX_PAGES = 2
MAX_ROLES = 6

_REMOTE = {
    "full remote": RemoteType.REMOTE,
    "remote first": RemoteType.REMOTE,
    "hybrid": RemoteType.HYBRID,
}
_CONTRACTS = {
    "full time": EmploymentType.FULL_TIME,
    "part time": EmploymentType.PART_TIME,
    "fixed term": EmploymentType.CONTRACT,
    "contract": EmploymentType.CONTRACT,
    "freelance": EmploymentType.FREELANCE,
    "internships": EmploymentType.INTERNSHIP,
    "internship": EmploymentType.INTERNSHIP,
}
_COUNTRY_ALIASES = {
    alias.casefold(): code for code, (name, aliases) in COUNTRIES.items() for alias in (name, *aliases)
} | {name.casefold(): code for code, name in countries.ALL.items()}
_ANNUAL_RANGE = re.compile(r"\d+(?:[.,]\d+)*(?:[-\u2013]\d+(?:[.,]\d+)*)?\s+[A-Z]{3}")


def _text(raw: Any, limit: int) -> str:
    return web.plain_text(raw, limit=limit) if isinstance(raw, str) else ""


def _country_slug(code: str) -> str:
    name = unicodedata.normalize("NFKD", countries.name(code)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")


def _salary(value: str) -> Salary | None:
    salary = f"Salary: {value}"
    if _ANNUAL_RANGE.fullmatch(value):
        # The API's currency and salary bounds are annual. Preserve explicit units when present.
        salary += " per year"
    return disclosed_pay(salary)


def _posting(row: dict[str, Any]) -> JobPosting | None:
    try:
        url = row.get("url")
        if not isinstance(url, str):
            return None
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc not in {"jobgether.com", "www.jobgether.com"}:
            return None
        if not parsed.path.startswith("/offer/"):
            return None
        location = _text(row.get("location"), 300)
        # Jobgether adds enclosing regions to country tags (for example, APAC alongside India).
        exact = {
            _COUNTRY_ALIASES[part]
            for raw in location.split(",")
            if (part := raw.strip().casefold()) in _COUNTRY_ALIASES
        }
        codes = exact or location_codes(location)
        remote = _REMOTE.get(_text(row.get("remote"), 40).lower().replace("-", " "), RemoteType.UNKNOWN)
        contract = _text(row.get("contractType"), 40).lower().replace("-", " ")
        experience = _text(row.get("experience"), 120)
        return JobPosting(
            source="jobgether",
            source_job_id=_text(row.get("id"), 200) or None,
            title=_text(row.get("title"), 300),
            company=_text(row.get("company"), 300),
            url=url,
            location_text=location or "Location not supplied",
            country_codes=frozenset(codes),
            remote_type=remote,
            remote_countries=frozenset(codes) if remote is RemoteType.REMOTE else frozenset(),
            employment_type=_CONTRACTS.get(contract, EmploymentType.UNKNOWN),
            salary=_salary(_text(row.get("salaryRange"), 120)),
            description=f"Experience required: {experience}" if experience else "",
            description_complete=False,
            posted_at=web.parse_time(row.get("postedAt")),
        )
    except ValueError:
        return None


class JobgetherSource:
    """Search a bounded number of public result pages for the user's roles."""

    name = "boards:jobgether"

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, clock: Clock = utcnow) -> None:
        """Allow an isolated HTTP transport and clock in tests."""
        self._transport = transport
        self._clock = clock

    async def fetch(self, query: SearchQuery) -> list[JobPosting]:
        """Read newest listings first, retaining an unknown date for the matching stage to assess."""
        since = None if query.hours_old is None else self._clock() - timedelta(hours=query.hours_old)
        locations = ",".join(_country_slug(code) for code in query.countries)
        roles = tuple(dict.fromkeys(role.strip() for role in query.roles if role.strip()))
        limit = min(PAGE_SIZE, query.results_per_search)
        if not roles or limit <= 0:
            return []
        pages = min(MAX_PAGES, math.ceil(query.results_per_search / limit))
        params = {"limit": str(limit), "sort": "date"}
        if locations:
            params["locations"] = locations
        if not query.remote:
            params["includeHybrid"] = "true"
        found: dict[str, JobPosting] = {}
        async with web.client(self._transport) as http:
            for role in roles[:MAX_ROLES]:
                for page in range(1, pages + 1):
                    body = await web.fetch_json(http, self.name, API, keyword=role, page=str(page), **params)
                    if not isinstance(body, dict) or not isinstance(body.get("jobs"), list):
                        raise RetryableError(f"{self.name}: answer in an unexpected shape")
                    for row in body["jobs"]:
                        posting = _posting(row) if isinstance(row, dict) else None
                        if posting is not None and (
                            since is None or posting.posted_at is None or posting.posted_at >= since
                        ):
                            found.setdefault(posting.source_job_id or str(posting.url), posting)
                    paging = body.get("pagination")
                    if not isinstance(paging, dict) or paging.get("hasMore") is not True:
                        break
        return list(found.values())
