"""The ``fill_text`` task: read a job's full description from its own page, then queue it for matching.

Jobs from the company-board snapshot, Adzuna and Jooble arrive with a title or a snippet only. Matching
on that misses what decides fit (years asked, must-have skills), so the job's own page is read first.
Whatever happens, the job is matched afterwards: a page that cannot be used (robots.txt, a login wall,
gone) leaves it with what it had, and a site that keeps failing is given up on after the last attempt.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from sarthi.db.jobs import JobStore
from sarthi.db.tasks import TaskRecord
from sarthi.jobs.models import JobPosting
from sarthi.queue import names
from sarthi.queue.tasks import MAX_ATTEMPTS, RetryableError, TaskQueue
from sarthi.sources.fulltext import MIN_TEXT, Fetcher, Page
from sarthi.sources.structured import description_text, is_employer_page
from sarthi.sources.web import closing_time, publication_time

log = logging.getLogger(__name__)


class TextFiller:
    """Handles ``fill_text`` tasks."""

    def __init__(
        self,
        jobs: JobStore,
        queue: TaskQueue,
        fetcher: Fetcher,
        *,
        should_fetch: Callable[[str, JobPosting], bool] = lambda job_id, job: True,
    ) -> None:
        """Read jobs from ``jobs``, pages with ``fetcher``; queue matching on ``queue``."""
        self.jobs = jobs
        self.queue = queue
        self.fetcher = fetcher
        self._should_fetch = should_fetch

    async def handle(self, task: TaskRecord) -> None:
        """Fill the job named by ``task.key``, then queue its match."""
        job = self.jobs.get(task.key)
        if job is None:
            return
        if not self._should_fetch(task.key, job):
            # The saved data already proves the job cannot fit. Keep the rejection reason via matching.
            self.queue.enqueue(names.MATCH, task.key, priority=task.priority)
            return
        try:
            page = await self._fetch(job)
        except RetryableError:
            if task.attempts < MAX_ATTEMPTS:
                raise
            page = None  # the site kept failing: match on what the job has
        if page is not None:
            self._keep(task.key, page, job.company)
        self.queue.enqueue(names.MATCH, task.key, priority=task.priority)

    async def _fetch(self, job: JobPosting) -> Page:
        original, direct = str(job.url), str(job.apply_url or job.url)
        page = await self.fetcher.fetch(direct)
        employer = is_employer_page(page.final_url, page.structured or {}, job.company)
        if direct != original and not (page.text or page.structured or (page.closed and employer)):
            return await self.fetcher.fetch(original)
        return page

    def _keep(self, job_id: str, page: Page, company: str) -> None:
        data = page.structured or {}
        employer = is_employer_page(page.final_url, data, company)
        deadline = closing_time(data.get("validThrough")) if employer else None
        self.jobs.record_availability(job_id, closed=page.closed, expires_at=deadline)
        if page.closed:
            return
        date = publication_time(data.get("datePosted"))
        text = page.text or ""
        useful = len(text) > len(self.jobs.full_text(job_id)) or len(description_text(data) or "") >= MIN_TEXT
        if date is not None or (useful and text):
            employer_date = date if employer else None
            self.jobs.set_full_text(
                job_id, text if useful else "", posted_at=date, employer_posted_at=employer_date
            )
        else:
            log.debug("%s: no new listing details (%s)", job_id, page.note or "same or shorter text")

    async def aclose(self) -> None:
        """Close the page fetcher."""
        await self.fetcher.aclose()
