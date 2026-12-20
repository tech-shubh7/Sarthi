import random
import sqlite3
from datetime import timedelta
from typing import Any

import pytest

from sarthi.clock import to_iso
from sarthi.db.jobs import JobStore
from sarthi.db.source_state import SourceState, SourceStateStore
from sarthi.db.tasks import TaskRecord, TaskStatus, TaskStore
from sarthi.jobs.models import JobPosting
from sarthi.profile.models import Profile
from sarthi.queue.tasks import PermanentError, Priority, RetryableError, TaskQueue
from sarthi.sources.base import SearchQuery
from sarthi.sources.ingest import Ingestor
from sarthi.sources.schedule import (
    JITTER,
    MAX_LOOK_BACK_HOURS,
    MIN_WAIT,
    Planned,
    SourceScheduler,
    look_back_hours,
    matched_company_boards,
    plan_sources,
    query_for,
)
from tests.conftest import FakeClock
from tests.matching.conftest import NOW, make_job, make_profile

HOUR = timedelta(hours=1)


class FixedDrift(random.Random):
    """Every jitter draw is the same offset (0: exact intervals, as the older tests expect)."""

    def __init__(self, offset: float = 0.0) -> None:
        super().__init__(0)
        self.offset = offset
        self.draws = 0

    def uniform(self, a: float, b: float) -> float:
        assert (a, b) == (-JITTER, JITTER)
        self.draws += 1
        return self.offset


def state(last_ok: str | None, last_checked: str | None = None, failures: int = 0) -> SourceState:
    return SourceState("s", last_ok is not None, last_checked or last_ok, last_ok, failures, None)


def test_plan_sources_skips_bad_entries() -> None:
    planned = plan_sources(
        ["linkedin"], ["greenhouse/razorpay", "Lever/acme", "nonsense", "/x"], HOUR, HOUR / 2
    )
    assert [(p.source.name, p.kind) for p in planned[:1]] == [("boards:linkedin", "boards")]
    assert "boards:naukri" in {p.source.name for p in planned if p.kind == "boards"}
    assert [p.source.name for p in planned if p.kind == "company"] == ["greenhouse:razorpay", "lever:acme"]
    assert plan_sources([], [], HOUR, HOUR) == []


def test_plan_sources_accepts_public_company_urls_and_deduplicates_watches() -> None:
    workday = "https://acme.wd12.myworkdayjobs.com/External"
    planned = plan_sources(
        [],
        [
            "greenhouse/razorpay",
            "https://boards.greenhouse.io/razorpay/",
            "https://jobs.ashbyhq.com/Example",
            workday,
            "workday/https://acme.wd12.myworkdayjobs.com/en-US/External",
            f"{workday}/job/Anywhere/Engineer_R123?tracking=yes",
            "https://acme.wd12.myworkdayjobs.com/fr-CA/External/job/Canada/Engineer_R456",
            "https://acme.wd12.myworkdayjobs.com/en-US",
            "workday/https://boards.greenhouse.io/razorpay/",
            "https://not-a-known-board.example/jobs",
            "https://local-user@boards.greenhouse.io/razorpay",
            "https://boards.greenhouse.io:8080/razorpay",
            "http://boards.greenhouse.io/razorpay",
        ],
        HOUR,
        HOUR / 2,
        jobgether=True,
    )
    assert [item.source.name for item in planned] == [
        "boards:jobgether",
        "greenhouse:razorpay",
        "ashby:Example",
        f"workday:{workday}",
    ]
    assert planned[0].kind == "boards" and planned[0].every == HOUR


def test_plan_sources_adds_feeds_and_freehire() -> None:
    planned = plan_sources(
        [], [], HOUR, HOUR, feeds=["Remotive", "remotive", "hackernews", "myspace"], freehire=True
    )
    assert [p.source.name for p in planned] == ["search:freehire", "feed:remotive", "feed:hackernews"]
    assert [p.kind for p in planned] == ["boards", "feed", "feed"]
    assert query_for(None, "feed", 5) == SearchQuery(hours_old=5)  # feeds need no profile


def test_look_back_covers_the_gap_since_the_last_success() -> None:
    assert look_back_hours("boards", None, NOW) == 24
    assert look_back_hours("company", None, NOW) == 72
    assert look_back_hours("boards", state("2026-11-20T08:30:00.000000Z"), NOW) == 2
    assert (
        look_back_hours("boards", state("2026-11-18T09:00:00.000000Z"), NOW) == 49
    )  # laptop off for two days
    assert look_back_hours("boards", state("2026-01-01T00:00:00.000000Z"), NOW) == MAX_LOOK_BACK_HOURS


def test_query_uses_the_profile() -> None:
    profile = make_profile(countries=["GB"])
    query = query_for(profile, "boards", 5)
    assert query == SearchQuery(
        roles=("Backend Engineer",), countries=("GB", "IN"), remote=False, hours_old=5, experience_years=3
    )
    remote_only = query_for(make_profile(remote="only"), "boards", 5)
    assert remote_only is not None
    assert (remote_only.countries, remote_only.remote) == (("IN",), True)  # never the boards' US default
    assert query_for(None, "boards", 5) is None
    assert query_for(None, "company", 72) == SearchQuery(hours_old=72)


class FakeSource:
    def __init__(self, name: str, result: list[JobPosting] | Exception) -> None:
        self.name = name
        self.result = result
        self.queries: list[SearchQuery] = []

    async def fetch(self, query: SearchQuery) -> list[JobPosting]:
        self.queries.append(query)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def make_scheduler(conn: sqlite3.Connection, job_store: JobStore, queue: TaskQueue, clock: FakeClock) -> Any:
    def build(
        sources: list[tuple[FakeSource, str]], profile: Profile | None, rng: random.Random | None = None
    ) -> SourceScheduler:
        states = SourceStateStore(conn, clock=clock)
        planned = [Planned(source, kind, HOUR) for source, kind in sources]  # type: ignore[arg-type]
        return SourceScheduler(
            planned,
            Ingestor(job_store, queue, states),
            states,
            queue,
            lambda: profile,
            clock=clock,
            rng=rng or FixedDrift(),
        )

    return build


def pending(store: TaskStore) -> int:
    return store.task_counts()[TaskStatus.PENDING]


async def test_tick_queues_due_sources_and_waits_for_a_profile(
    make_scheduler: Any, task_store: TaskStore
) -> None:
    boards, company = FakeSource("boards:linkedin", []), FakeSource("greenhouse:acme", [])
    without_profile = make_scheduler([(boards, "boards"), (company, "company")], None)
    assert without_profile.tick() == 1  # only the company board: searches need roles
    with_profile = make_scheduler([(boards, "boards"), (company, "company")], make_profile())
    assert with_profile.tick() == 1  # the company board is already waiting
    assert pending(task_store) == 2


async def test_board_backoff_is_independent(make_scheduler: Any, clock: FakeClock, queue: TaskQueue) -> None:
    linkedin = FakeSource("boards:linkedin", RetryableError("HTTP 429"))
    indeed = FakeSource("boards:indeed", [])
    scheduler = make_scheduler([(linkedin, "boards"), (indeed, "boards")], make_profile())
    for source in (linkedin, indeed):
        await scheduler.handle(TaskRecord(1, "source_check", source.name, {}, 1))
    clock.advance(5400)
    assert scheduler.tick() == 1
    task = queue.claim(["source_check"])
    assert task and task.key == indeed.name


async def test_a_due_source_is_read_before_an_older_backlog(
    make_scheduler: Any, queue: TaskQueue, task_store: TaskStore, clock: FakeClock
) -> None:
    for n in range(50):  # e.g. pages to read again after an upgrade, queued earlier
        queue.enqueue("fill_text", f"job-{n}", priority=Priority.NORMAL)
    clock.advance(1)
    scheduler = make_scheduler([(FakeSource("feed:remotive", []), "feed")], None)
    assert scheduler.tick() == 1
    claimed = task_store.claim(["fill_text", "source_check"])
    assert claimed is not None
    assert (claimed.type, claimed.key) == ("source_check", "feed:remotive")
    queue.enqueue("match", "new-job", priority=Priority.ALERT)
    first = task_store.claim(["match", "fill_text"])
    assert first is not None
    assert first.type == "match"  # a new job's match still goes before everything


async def test_a_checked_source_waits_its_interval(
    make_scheduler: Any, clock: FakeClock, task_store: TaskStore
) -> None:
    source = FakeSource("greenhouse:acme", [make_job()])
    scheduler = make_scheduler([(source, "company")], make_profile())
    await scheduler.handle(TaskRecord(1, "source_check", source.name, {}, 1))
    assert source.queries[0].hours_old == 72
    assert pending(task_store) == 1  # the new job's match task
    assert scheduler.tick() == 0
    clock.advance(3600)
    assert scheduler.tick() == 1


async def test_failures_back_off_and_never_raise(make_scheduler: Any, clock: FakeClock) -> None:
    source = FakeSource("greenhouse:acme", RetryableError("HTTP 503"))
    scheduler = make_scheduler([(source, "company")], None)
    for _ in range(3):
        await scheduler.handle(TaskRecord(1, "source_check", source.name, {}, 1))  # recorded, not raised
    clock.advance(4 * 3600)
    assert scheduler.tick() == 0  # third failure: waits 8x the interval
    clock.advance(4 * 3600 + 1)
    assert scheduler.tick() == 1
    source.result = PermanentError("company board not found")
    await scheduler.handle(TaskRecord(1, "source_check", source.name, {}, 1))


async def test_board_check_without_profile_or_unknown_source_does_nothing(make_scheduler: Any) -> None:
    boards = FakeSource("boards:linkedin", [])
    scheduler = make_scheduler([(boards, "boards")], None)
    await scheduler.handle(TaskRecord(1, "source_check", boards.name, {}, 1))
    await scheduler.handle(TaskRecord(1, "source_check", "removed:source", {}, 1))
    assert boards.queries == []


async def test_a_new_profile_searches_the_boards_right_away(
    conn: sqlite3.Connection, job_store: JobStore, queue: TaskQueue, clock: FakeClock, task_store: TaskStore
) -> None:
    states = SourceStateStore(conn, clock=clock)
    boards = FakeSource("boards:linkedin", [])
    current: dict[str, Profile] = {"p": make_profile()}
    scheduler = SourceScheduler(
        [Planned(boards, "boards", HOUR)],
        Ingestor(job_store, queue, states),
        states,
        queue,
        lambda: current["p"],
        clock=clock,  # type: ignore[list-item]
    )
    await scheduler.handle(TaskRecord(1, "source_check", boards.name, {}, 1))
    assert scheduler.tick() == 0  # checked just now, same profile: waits for its hour
    current["p"] = make_profile(roles=["Data Engineer"])
    assert scheduler.tick() == 1  # roles changed: search now
    assert scheduler.tick() == 0  # the change was handled once; now it waits for its hour again
    assert pending(task_store) == 1


async def test_catchup_reads_every_source_over_the_window_then_queues_the_report(
    make_scheduler: Any, queue: TaskQueue
) -> None:
    good = FakeSource("greenhouse:acme", [make_job()])
    feed = FakeSource("feed:remotive", [])
    broken = FakeSource("boards:linkedin", RetryableError("HTTP 503"))
    malformed = FakeSource("feed:broken", ValueError("invalid source response"))
    scheduler = make_scheduler(
        [(malformed, "feed"), (good, "company"), (feed, "feed"), (broken, "boards")], make_profile()
    )
    await scheduler.handle_catchup(TaskRecord(1, "catchup", "48", {"hours": 48, "started": "x"}, 1))
    assert [s.queries[0].hours_old for s in (malformed, good, feed, broken)] == [48] * 4
    assert scheduler.states.get(malformed.name).consecutive_failures == 1
    assert queue.active("match") == 1  # the new job, even on a first read
    assert queue.active("catchup_report") == 1


@pytest.mark.parametrize(("asked", "used"), [(10_000, 168), (0, 24), (-5, 1)])
async def test_catchup_window_is_clamped(make_scheduler: Any, asked: int, used: int) -> None:
    source = FakeSource("greenhouse:acme", [])
    scheduler = make_scheduler([(source, "company")], None)
    await scheduler.handle_catchup(TaskRecord(1, "catchup", "x", {"hours": asked}, 1))
    assert source.queries[0].hours_old == used


# ---- jitter (2026-11-29): polls drift instead of running on exact clockwork ----


@pytest.mark.parametrize(("offset", "due_after"), [(JITTER, 1.15 * 3600), (-JITTER, 0.85 * 3600)])
async def test_a_wait_drifts_within_its_bound(
    make_scheduler: Any, clock: FakeClock, offset: float, due_after: float
) -> None:
    source = FakeSource("greenhouse:acme", [])
    scheduler = make_scheduler([(source, "company")], None, FixedDrift(offset))
    await scheduler.handle(TaskRecord(1, "source_check", source.name, {}, 1))
    clock.advance(due_after - 1)
    assert scheduler.tick() == 0
    clock.advance(1)
    assert scheduler.tick() == 1


async def test_the_drift_is_drawn_once_per_check(make_scheduler: Any, clock: FakeClock) -> None:
    source = FakeSource("greenhouse:acme", [])
    drift = FixedDrift(0.1)
    scheduler = make_scheduler([(source, "company")], None, drift)
    await scheduler.handle(TaskRecord(1, "source_check", source.name, {}, 1))
    for _ in range(30):  # many ticks before it is due: one draw, so no tick gets a luckier early time
        clock.advance(60)
        scheduler.tick()
    assert drift.draws == 1
    clock.advance(3600)
    await scheduler.handle(TaskRecord(1, "source_check", source.name, {}, 1))  # a new check: a new draw
    scheduler.tick()
    assert drift.draws == 2


async def test_drift_never_goes_below_the_floor(
    conn: sqlite3.Connection, job_store: JobStore, queue: TaskQueue, clock: FakeClock
) -> None:
    states = SourceStateStore(conn, clock=clock)
    source = FakeSource("feed:fast", [])
    tiny = Planned(source, "feed", timedelta(seconds=10))  # type: ignore[arg-type]
    scheduler = SourceScheduler(
        [tiny], Ingestor(job_store, queue, states), states, queue, lambda: None, clock=clock,
        rng=FixedDrift(-JITTER),
    )  # fmt: skip
    await scheduler.handle(TaskRecord(1, "source_check", source.name, {}, 1))
    clock.advance(MIN_WAIT.total_seconds() - 1)
    assert scheduler.tick() == 0
    clock.advance(1)
    assert scheduler.tick() == 1


def test_a_real_random_drift_stays_in_bounds_and_repeats_with_a_seed(
    make_scheduler: Any, clock: FakeClock
) -> None:
    sources = [(FakeSource(f"greenhouse:c{n}", []), "company") for n in range(20)]
    checked = clock.now.isoformat()

    def due_after_minutes(seed: int) -> list[int]:
        scheduler = make_scheduler(sources, None, random.Random(seed))
        found = []
        for source, _ in sources:
            state = SourceState(source.name, True, checked, checked, 0, None)
            planned = scheduler.planned[source.name]
            minutes = next(m for m in range(200) if scheduler._due(planned, state, clock.now + m * MIN_WAIT))
            found.append(minutes)
        return found

    first = due_after_minutes(7)
    assert first == due_after_minutes(7)  # the same seed, the same drift
    assert all(51 <= m <= 69 for m in first)  # 60 min +-15%, rounded up to the minute
    assert len(set(first)) > 1  # and it does drift


def test_recent_board_polls_keep_shorter_incremental_windows(clock: FakeClock) -> None:
    profile = make_profile(recent_discovery=True)
    query = query_for(profile, "boards", 2, clock())
    assert query and query.hours_old == 2
    assert query.published_since == clock() - timedelta(hours=36)


async def test_repeated_ticks_do_not_restart_an_active_check(
    make_scheduler: Any, clock: FakeClock, queue: TaskQueue
) -> None:
    source = FakeSource("boards:linkedin", [])
    scheduler = make_scheduler([(source, "boards")], make_profile())
    assert scheduler.tick(early=True) == 1
    task = queue.claim(["source_check"])
    assert task is not None
    clock.advance(60)
    assert scheduler.tick(early=True) == 0
    await scheduler.handle(task)
    queue.complete(task)
    assert queue.active("source_check") == 0
    assert len(source.queries) == 1


async def test_catchup_and_an_already_requested_poll_share_a_covering_read(
    make_scheduler: Any, clock: FakeClock, queue: TaskQueue
) -> None:
    source = FakeSource("boards:linkedin", [])
    scheduler = make_scheduler([(source, "boards")], make_profile())
    assert scheduler.tick() == 1
    await scheduler.handle_catchup(
        TaskRecord(2, "catchup", "24", {"hours": 24, "started": to_iso(clock())}, 1)
    )
    task = queue.claim(["source_check"])
    assert task is not None
    await scheduler.handle(task)
    assert len(source.queries) == 1


async def test_early_check_runs_healthy_sources_only_when_due(
    make_scheduler: Any, clock: FakeClock, queue: TaskQueue
) -> None:
    healthy = FakeSource("boards:indeed", [])
    limited = FakeSource("boards:linkedin", RetryableError("HTTP 429"))
    scheduler = make_scheduler([(healthy, "boards"), (limited, "boards")], make_profile())
    for source in (healthy, limited):
        await scheduler.handle(TaskRecord(1, "source_check", source.name, {}, 1))
    assert scheduler.tick(early=True) == 0
    clock.advance(25 * 60)
    assert scheduler.tick() == 0
    assert scheduler.tick(early=True) == 1
    item = queue.claim(["source_check"])
    assert item and item.key == healthy.name


async def test_manual_board_check_searches_profile_window(make_scheduler: Any, clock: FakeClock) -> None:
    source = FakeSource("boards:linkedin", [])
    scheduler = make_scheduler([(source, "boards")], make_profile(recent_discovery=True))
    await scheduler.handle(TaskRecord(1, "source_check", source.name, {}, 1))
    clock.advance(3600)
    await scheduler.handle(TaskRecord(2, "source_check", source.name, {"full_window": True}, 1))
    assert source.queries[-1].hours_old == 36


def test_direct_watch_selection_deduplicates_tenants_and_respects_limit() -> None:
    links = [
        "https://linkedin.com/jobs/view/123",
        "https://boards.greenhouse.io/acme/jobs/111",
        "https://boards.greenhouse.io/acme/jobs/222",
        "https://jobs.lever.co/another-company/abc",
    ]
    assert matched_company_boards(links, 2) == [links[1], links[3]]
    assert matched_company_boards(links, 1) == [links[1]]
    assert matched_company_boards(links, 0) == []


def test_matched_workday_postings_count_as_one_watch_per_career_board() -> None:
    base = "https://acme.wd12.myworkdayjobs.com"
    links = [
        f"{base}/en-US/External/job/Canada/Engineer_R123",
        f"{base}/External/job/India/Engineer_R456",
        f"{base}/EarlyCareers/job/India/Engineer_R789",
    ]
    assert matched_company_boards(links, 2) == [links[0], links[2]]
