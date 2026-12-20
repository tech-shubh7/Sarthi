"""When each job source is read (docs/ARCHITECTURE.md §2.1 "smart polling", §2.18 catch-up).

Design follows JobRadar's board watcher: a tick every minute queues a ``source_check`` for each source that is
due. Each check looks back to its last successful read, so time the computer was off is filled in
automatically. A failing source waits longer after each failure (up to 8x its interval) instead of hammering
the site, and recovers on its own.

Each wait is stretched or shortened by up to 15% (2026-11-29): reads on exact clockwork from a home IP look
like a bot, so polls drift. The wait is drawn once per check, so every tick until then agrees on when it is
due.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from ats_scrapers import resolve_careers_url

from sarthi.clock import Clock, from_iso, to_iso, utcnow
from sarthi.db.source_state import SourceState, SourceStateStore
from sarthi.db.tasks import TaskRecord
from sarthi.profile.models import Profile, RemotePreference
from sarthi.queue import names
from sarthi.queue.tasks import PermanentError, Priority, RetryableError, TaskQueue
from sarthi.sources.amazon import AmazonJobs
from sarthi.sources.ats import CompanyBoardSource
from sarthi.sources.base import SearchQuery, Source
from sarthi.sources.boards import LOCAL_BOARDS, JobBoardSource
from sarthi.sources.feeds import FEEDS, FeedSource
from sarthi.sources.freehire import FreehireSource
from sarthi.sources.hackernews import HackerNewsSource
from sarthi.sources.ingest import Ingestor, IngestReport
from sarthi.sources.jobgether import JobgetherSource
from sarthi.sources.python_jobs import PythonJobs
from sarthi.sources.shine import ShineSource
from sarthi.sources.turbohire import valid_tenant

log = logging.getLogger(__name__)

FIRST_LOOK_BACK_HOURS = {"boards": 24, "company": 72, "feed": 72}
MAX_LOOK_BACK_HOURS = 168
LOOK_BACK_MARGIN_HOURS = 1
MAX_BACKOFF_FACTOR = 8
JITTER = 0.15  # each wait is its interval (times any backoff) +-15%
EARLY_CHECK_INTERVAL = timedelta(minutes=20)
MIN_WAIT = timedelta(minutes=1)  # the tick's own step: never due again sooner


@dataclass(frozen=True, slots=True)
class Planned:
    """One source and how often to read it."""

    source: Source
    kind: str  # "boards" (needs the profile's roles), "company" or "feed" (list everything)
    every: timedelta


def plan_sources(  # noqa: PLR0913  (one argument per source group)
    job_boards: list[str],
    watch_companies: list[str],
    boards_every: timedelta,
    companies_every: timedelta,
    *,
    feeds: Sequence[str] = (),
    feeds_every: timedelta = timedelta(hours=1),
    freehire: bool = False,
    searches: Sequence[Source] = (),
    jobgether: bool = False,
    amazon_jobs: bool = False,
    shine: bool = False,
    freehire_sources: Sequence[str] = (),
) -> list[Planned]:
    """Plan searches, feeds and company boards. Bad company entries are skipped.

    ``searches`` are more role searches (Adzuna, Jooble), read on the boards' schedule.
    """
    planned: list[Planned] = []
    if job_boards:
        boards = dict.fromkeys(
            [*(board.strip().lower() for board in job_boards if board.strip()), *LOCAL_BOARDS]
        )
        planned.extend(
            Planned(JobBoardSource((board,), add_country_boards=False), "boards", boards_every)
            for board in boards
        )
    if amazon_jobs:
        planned.append(Planned(AmazonJobs(), "boards", boards_every))
    if shine:
        planned.append(Planned(ShineSource(), "boards", boards_every))
    if freehire:
        planned.append(Planned(FreehireSource(sources=freehire_sources), "boards", boards_every))
    if jobgether:
        planned.append(Planned(JobgetherSource(), "boards", boards_every))
    planned += [Planned(search, "boards", boards_every) for search in searches]
    for feed in dict.fromkeys(f.strip().lower() for f in feeds):
        if feed == "hackernews":
            planned.append(Planned(HackerNewsSource(), "feed", feeds_every))
        elif feed == "python-jobs":
            planned.append(Planned(PythonJobs(), "feed", feeds_every))
        elif feed in FEEDS:
            planned.append(Planned(FeedSource(feed), "feed", feeds_every))
        else:
            log.warning("feed %r skipped: known feeds are %s, hackernews", feed, ", ".join(FEEDS))
    companies: dict[str, CompanyBoardSource] = {}
    for entry in watch_companies:
        if (source := _company_board(entry)) is None:
            log.warning("company board skipped: use a supported careers URL or hiring system/company")
            continue
        companies.setdefault(source.name, source)
    planned.extend(Planned(company, "company", companies_every) for company in companies.values())
    return planned


def matched_company_boards(links: Sequence[str], limit: int) -> list[str]:
    """Pick distinct employer tenants from prior matches for bounded direct reads."""
    if limit <= 0:
        return []
    systems = {"greenhouse", "lever", "ashby", "smartrecruiters", "workday", "recruitee", "keka", "turbohire"}
    boards: dict[str, str] = {}
    for link in links:
        board = _company_board(link)
        if board is not None and board.system in systems:
            boards.setdefault(board.name, link)
        if len(boards) >= limit:
            break
    return list(boards.values())


def _company_board(entry: str) -> CompanyBoardSource | None:
    value = entry.strip()
    if value.casefold().startswith(("https://", "http://")):
        return _company_board_url(value)
    system, slash, slug = value.partition("/")
    system, slug = system.strip().lower(), slug.strip()
    if not slash or not slug or not system.replace("-", "").replace("_", "").isalnum():
        return None
    if system == "workday":
        board = _company_board_url(slug)
        return board if board is not None and board.system == system else None
    return CompanyBoardSource(system, slug)


def _company_board_url(value: str) -> CompanyBoardSource | None:
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.port not in (None, 443)
        ):
            return None
        host = parsed.hostname
        tenant, _, suffix = host.partition(".")
        if suffix == "turbohire.co" and valid_tenant(tenant):
            return CompanyBoardSource("turbohire", tenant)
        resolved = resolve_careers_url(value)
    except ValueError:
        return None
    if resolved is None:
        return None
    system = str(resolved.ats)
    slug = _workday_board_url(host, parsed.path) if system == "workday" else resolved.slug
    return CompanyBoardSource(system, slug) if slug else None


def _workday_board_url(host: str, path: str) -> str | None:
    """Return the career site URL the scraper expects, without the locale or posting path."""
    segments = path.strip("/").split("/")
    if re.fullmatch(r"[a-z]{2,3}-[a-z]{2}", segments[0], re.IGNORECASE):
        segments = segments[1:]
    if not segments or segments[0].casefold() in {"", "job", "wday"}:
        return None
    return f"https://{host}/{segments[0]}"


def look_back_hours(kind: str, state: SourceState | None, now: datetime) -> int:
    """Hours to search back: since the last successful read (plus a margin), or a first-run window."""
    if state is None or state.last_ok_at is None:
        return FIRST_LOOK_BACK_HOURS[kind]
    since = (now - from_iso(state.last_ok_at)).total_seconds() / 3600
    return max(1, min(MAX_LOOK_BACK_HOURS, math.ceil(since) + LOOK_BACK_MARGIN_HOURS))


def query_for(
    profile: Profile | None, kind: str, hours_old: int, now: datetime | None = None
) -> SearchQuery | None:
    """What to ask a source for; None when a board search has no profile (and so no roles) yet."""
    query = SearchQuery(hours_old=hours_old)
    if (
        profile is not None
        and (profile.preferences.today_only or profile.preferences.recent_discovery)
        and now is not None
    ):
        cutoff = profile.preferences.job_cutoff(now)
        window_hours = max(1, math.ceil((now - cutoff).total_seconds() / 3600))
        hours = min(hours_old, window_hours) if kind == "boards" else window_hours
        query = replace(
            query,
            hours_old=hours,
            published_since=cutoff,
            require_employer_date=profile.preferences.today_only,
        )
    if kind in {"feed", "company"} and profile is not None:
        prefs = profile.preferences
        countries = (
            (prefs.home_country,)
            if prefs.remote is RemotePreference.ONLY
            else tuple(sorted(prefs.work_countries))
        )
        return replace(query, countries=countries)
    if kind != "boards":
        return query
    if profile is None:
        return None
    prefs = profile.preferences
    # Remote-only still searches the home country ("remote jobs in India"): with no location the boards
    # default to the United States.
    only_remote = prefs.remote is RemotePreference.ONLY
    countries = (prefs.home_country,) if only_remote else tuple(sorted(prefs.work_countries))
    return replace(
        query,
        roles=prefs.roles,
        countries=countries,
        remote=only_remote,
        experience_years=prefs.years_experience,
    )


class SourceScheduler:
    """Queues source checks when they are due, and runs them."""

    def __init__(  # noqa: PLR0913  (explicit dependencies)
        self,
        planned: list[Planned],
        ingestor: Ingestor,
        states: SourceStateStore,
        queue: TaskQueue,
        load_profile: Callable[[], Profile | None],
        *,
        clock: Clock = utcnow,
        rng: random.Random | None = None,
    ) -> None:
        """Watch ``planned`` sources, storing jobs through ``ingestor``; ``rng`` draws each wait's jitter."""
        self.planned = {p.source.name: p for p in planned}
        self.ingestor = ingestor
        self.states = states
        self.queue = queue
        self._load_profile = load_profile
        self._clock = clock
        self._rng = rng or random.Random()  # noqa: S311  (timing drift, not security)
        self._read_locks = {name: asyncio.Lock() for name in self.planned}
        self._last_reads: dict[str, tuple[datetime, SearchQuery]] = {}
        self._jitter: dict[str, tuple[str, float]] = {}  # source -> (the check it is for, its factor)
        current = load_profile()
        self._profile_version = current.version if current else None  # a restart alone forces nothing

    def profile(self) -> Profile | None:
        """The user's current profile, or None before setup."""
        return self._load_profile()

    def _due(
        self, planned: Planned, state: SourceState | None, now: datetime, *, early: bool = False
    ) -> bool:
        if state is None or state.last_checked_at is None:
            return True
        factor: int = min(2**state.consecutive_failures, MAX_BACKOFF_FACTOR)
        interval = (
            min(planned.every, EARLY_CHECK_INTERVAL)
            if early and not state.consecutive_failures
            else planned.every
        )
        wait = max(MIN_WAIT, interval * factor * self._drift(state.name, state.last_checked_at))
        next_check: datetime = from_iso(state.last_checked_at) + wait
        return next_check <= now

    def _drift(self, name: str, checked_at: str) -> float:
        """This check's wait factor in [1 - JITTER, 1 + JITTER]: drawn once, then kept until the next check.

        A fresh draw on every tick would let an early draw win sooner or later, pulling every wait short.
        """
        kept = self._jitter.get(name)
        if kept is None or kept[0] != checked_at:
            kept = (checked_at, 1 + self._rng.uniform(-JITTER, JITTER))
            self._jitter[name] = kept
        return kept[1]

    def tick(self, *, early: bool = False, full_window: bool = False) -> int:
        """Queue checks that are due, using a shorter healthy-source interval on startup or request."""
        now = self._clock()
        profile = self._load_profile()
        changed = profile is not None and profile.version != self._profile_version
        self._profile_version = profile.version if profile else None
        queued = 0
        active = self.queue.store.active_keys(names.SOURCE_CHECK)
        for name, planned in self.planned.items():
            if (
                name in active
                or self._read_locks[name].locked()
                or (planned.kind == "boards" and profile is None)
            ):
                continue
            state = self.states.get(name)
            new_search = (
                planned.kind == "boards" and changed and (state is None or not state.consecutive_failures)
            )
            if new_search or self._due(planned, state, now, early=early):
                self.queue.enqueue(
                    names.SOURCE_CHECK,
                    name,
                    {"requested_at": to_iso(now), "full_window": full_window or new_search},
                    priority=Priority.SOURCE,
                )
                queued += 1
        return queued

    async def _read(
        self, planned: Planned, query: SearchQuery, requested_at: datetime | None
    ) -> IngestReport | None:
        name = planned.source.name
        async with self._read_locks[name]:
            state = self.states.get(name)
            if (
                requested_at is not None
                and state is not None
                and state.consecutive_failures
                and not self._due(planned, state, self._clock())
            ):
                return None
            previous = self._last_reads.get(name)
            if (
                requested_at is not None
                and previous is not None
                and previous[0] >= requested_at
                and _covers(previous[1], query)
            ):
                return None
            report = await self.ingestor.run(planned.source, query, alert=True)
            self._last_reads[name] = (self._clock(), query)
            return report

    async def handle_catchup(self, task: TaskRecord) -> None:
        """``catchup`` task: read every source over the requested window, then queue the report.

        New jobs are queued for matching as usual; the report task waits until matching is done.
        """
        hours = max(1, min(MAX_LOOK_BACK_HOURS, int(task.payload.get("hours") or 24)))
        profile = self._load_profile()
        requested_at = _requested_time(task, "started")
        new, failed, read = 0, [], 0
        for name, planned in self.planned.items():
            query = query_for(profile, planned.kind, hours, self._clock())
            if query is None:
                continue
            read += 1
            try:
                report = await self._read(planned, query, requested_at)
            except (RetryableError, PermanentError) as error:
                log.warning("catch-up: %s failed: %s", name, error)
                failed.append(name)
                continue
            new += report.new if report is not None else 0
        payload = {**task.payload, "hours": hours, "sources": read, "new": new, "failed": failed}
        self.queue.enqueue(names.CATCHUP_REPORT, task.key, payload, delay=5, priority=Priority.BACKGROUND)

    async def handle(self, task: TaskRecord) -> None:
        """``source_check`` task: read one source; its health decides when it runs again."""
        planned = self.planned.get(task.key)
        if planned is None:
            return  # no longer configured
        now = self._clock()
        hours = look_back_hours(planned.kind, self.states.get(task.key), now)
        profile = self._load_profile()
        if planned.kind == "boards" and profile and task.payload.get("full_window"):
            cutoff = profile.preferences.job_cutoff(now)
            hours = min(MAX_LOOK_BACK_HOURS, max(1, math.ceil((now - cutoff).total_seconds() / 3600)))
        query = query_for(profile, planned.kind, hours, now)
        if query is None:
            return
        requested_at = _requested_time(task, "requested_at")
        try:
            report = await self._read(planned, query, requested_at)
        except (RetryableError, PermanentError) as error:
            # Already recorded against the source's health; the next tick retries after a longer wait.
            log.warning("%s will be retried later: %s", task.key, error)
            return
        if report is not None:
            log.info("%s: %d new job(s) in the last %d h", task.key, report.new, query.hours_old)


def _requested_time(task: TaskRecord, key: str) -> datetime | None:
    try:
        return from_iso(str(task.payload.get(key, "")))
    except ValueError:
        return None


def _covers(previous: SearchQuery, current: SearchQuery) -> bool:
    """Whether a concurrent read already searched the current roles and its entire time window."""
    if previous.hours_old is not None and (
        current.hours_old is None or previous.hours_old < current.hours_old
    ):
        return False
    if previous.published_since is not None and (
        current.published_since is None or previous.published_since > current.published_since
    ):
        return False
    return replace(previous, hours_old=current.hours_old, published_since=current.published_since) == current
