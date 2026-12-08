"""Read Ericsson's public early-career search and the posting's own structured details."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
from pydantic import ValidationError

from sarthi.clock import Clock, utcnow
from sarthi.jobs.geo import location_codes
from sarthi.jobs.models import EmploymentType, JobPosting
from sarthi.queue.tasks import PermanentError, RetryableError
from sarthi.sources import web
from sarthi.sources.base import SearchQuery
from sarthi.sources.structured import description_text, find_job_posting

ROOT = "https://jobs.ericsson.com"
TERMS = ("Graduate Engineer", "Junior Engineer")
DETAIL_BUDGET = 12
_EMPLOYMENT = {
    "FULL_TIME": EmploymentType.FULL_TIME,
    "PART_TIME": EmploymentType.PART_TIME,
    "CONTRACTOR": EmploymentType.CONTRACT,
    "TEMPORARY": EmploymentType.CONTRACT,
    "INTERN": EmploymentType.INTERNSHIP,
}


def _positions(body: Any) -> list[dict[str, Any]]:
    data = body.get("data") if isinstance(body, dict) else None
    positions = data.get("positions") if isinstance(data, dict) else None
    if not isinstance(positions, list):
        raise RetryableError("Ericsson returned an invalid results page")
    return [item for item in positions if isinstance(item, dict)]


@dataclass(frozen=True, slots=True)
class EightfoldBoard:
    """A career site and its public search settings."""

    source: str
    company: str
    root: str
    domain: str
    terms: tuple[str, ...] = TERMS
    location: str = ""


ERICSSON = EightfoldBoard("ericsson", "Ericsson", ROOT, "ericsson.com")
MICROSOFT = EightfoldBoard(
    "microsoft",
    "Microsoft",
    "https://apply.careers.microsoft.com",
    "microsoft.com",
    ("Software Engineer", "AI Engineer", "Graduate Engineer"),
    "India",
)
NVIDIA = EightfoldBoard(
    "nvidia",
    "NVIDIA",
    "https://nvidia.eightfold.ai",
    "nvidia.com",
    ("Software Engineer", "AI Engineer", "Graduate Engineer"),
    "India",
)


class EightfoldCareerSource:
    """A bounded search of a public Eightfold careers board."""

    def __init__(
        self,
        board: EightfoldBoard,
        *,
        clock: Clock = utcnow,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Configure an employer board with optional test inputs."""
        self._board = board
        self.name = f"search:{board.source}"
        self._clock = clock
        self._transport = transport

    async def fetch(self, query: SearchQuery) -> list[JobPosting]:
        """Read dated postings from the user's countries without sending profile details to the site."""
        if not query.early_career or not query.countries:
            return []
        now = self._clock()
        since = query.published_since or now - timedelta(hours=query.hours_old or 36)
        candidates: dict[str, tuple[str, frozenset[str]]] = {}
        async with web.client(self._transport) as http:
            for term in self._board.terms:
                for start in (0, 10) if self._board.location else (0,):
                    args = {"location": self._board.location} if self._board.location else {}
                    data = await web.fetch_json(
                        http,
                        self.name,
                        self._board.root + "/api/pcsx/search",
                        domain=self._board.domain,
                        query=term,
                        start=str(start),
                        sort_by="timestamp",
                        **args,
                    )
                    rows = _positions(data)
                    for item in rows:
                        path = item.get("positionUrl")
                        stamp = web.parse_time(item.get("postedTs"))
                        if not isinstance(path, str) or not re.fullmatch(r"/careers/job/[0-9]+", path):
                            continue
                        places = item.get("locations")
                        location = (
                            "; ".join(v for v in places if isinstance(v, str))
                            if isinstance(places, list)
                            else ""
                        )
                        countries = frozenset(location_codes(location))
                        if stamp and since <= stamp <= now and not countries.isdisjoint(query.countries):
                            candidates.setdefault(path, (location, countries))
                    dates = [stamp for item in rows if (stamp := web.parse_time(item.get("postedTs")))]
                    if not rows or (dates and max(dates) < since):
                        break
            jobs = []
            for path, (location, countries) in list(candidates.items())[
                : min(DETAIL_BUDGET, query.results_per_search)
            ]:
                url = self._board.root + path
                try:
                    response = await web.fetch(http, self.name, url, domain=self._board.domain)
                except PermanentError as error:
                    if error.status in (404, 410):
                        continue
                    raise
                detail = find_job_posting(response.text, str(response.url)) or {}
                date = web.publication_time(detail.get("datePosted"))
                deadline = web.closing_time(detail.get("validThrough"))
                if date is None or not since <= date <= now or (deadline is not None and deadline <= now):
                    continue
                text = description_text(detail) or ""
                try:
                    jobs.append(
                        JobPosting(
                            source=self._board.source,
                            source_job_id=path.rsplit("/", 1)[-1],
                            url=url + "?domain=" + self._board.domain,
                            title=detail.get("title"),
                            company=self._board.company,
                            location_text=location[:300],
                            country_codes=countries,
                            description=text,
                            description_complete=bool(text),
                            employment_type=_EMPLOYMENT.get(
                                str(detail.get("employmentType")), EmploymentType.UNKNOWN
                            ),
                            posted_at=date,
                            employer_posted_at=date,
                            expires_at=deadline,
                        )
                    )
                except ValidationError:
                    continue
        return jobs


class EricssonSource(EightfoldCareerSource):
    """Ericsson's public careers search."""

    def __init__(self, *, clock: Clock = utcnow, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """Use the Ericsson public careers site."""
        super().__init__(ERICSSON, clock=clock, transport=transport)
