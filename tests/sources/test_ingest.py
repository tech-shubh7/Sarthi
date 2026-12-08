from datetime import timedelta
from typing import Any

import pytest

from sarthi.db.jobs import JobStore
from sarthi.db.source_state import SourceStateStore
from sarthi.db.tasks import TaskStore
from sarthi.jobs.models import JobPosting
from sarthi.queue.tasks import PermanentError, Priority, RetryableError, TaskQueue
from sarthi.sources.base import SearchQuery
from sarthi.sources.ingest import MATCH_TASK, Ingestor
from tests.conftest import FakeClock


def posting(n: int, **overrides: Any) -> JobPosting:
    data: dict[str, Any] = {
        "source": "greenhouse",
        "url": f"https://boards.greenhouse.io/acme/jobs/{n}",
        "title": f"Engineer {n}",
        "company": "Acme",
        "location_text": "Bengaluru, India",
        "description": "word " * 400,
    }
    return JobPosting.model_validate(data | overrides)


class FakeSource:
    name = "greenhouse:acme"

    def __init__(self) -> None:
        self.jobs: list[JobPosting] = []
        self.error: Exception | None = None

    async def fetch(self, query: SearchQuery) -> list[JobPosting]:
        if self.error:
            raise self.error
        return self.jobs


@pytest.fixture
def states(conn: Any, clock: FakeClock) -> SourceStateStore:
    return SourceStateStore(conn, clock=clock)


@pytest.fixture
def ingestor(job_store: JobStore, queue: TaskQueue, states: SourceStateStore) -> Ingestor:
    return Ingestor(job_store, queue, states)


async def test_first_read_is_a_quiet_baseline_then_new_jobs_alert(
    ingestor: Ingestor, task_store: TaskStore, job_store: JobStore
) -> None:
    source = FakeSource()
    source.jobs = [posting(1), posting(2)]
    first = await ingestor.run(source, SearchQuery())
    assert (first.fetched, first.new, first.queued, first.baseline) == (2, 2, 0, True)

    source.jobs = [posting(1), posting(2), posting(3)]
    second = await ingestor.run(source, SearchQuery())
    assert (second.fetched, second.new, second.queued, second.baseline) == (3, 1, 1, False)

    task = ingestor.queue.claim()
    assert task is not None
    assert task.type == MATCH_TASK
    assert job_store.get(task.key) is not None


async def test_stored_jobs_are_completed_and_lean(ingestor: Ingestor, job_store: JobStore) -> None:
    source = FakeSource()
    source.jobs = [posting(1)]
    await ingestor.run(source, SearchQuery(), alert=True)
    task = ingestor.queue.claim()
    assert task is not None
    stored = job_store.get(task.key)
    assert stored is not None
    assert stored.country_codes == {"IN"}  # filled from "Bengaluru, India"
    assert stored.description_complete  # shortening the displayed copy does not change the source
    assert len(stored.description) <= 701


async def test_jobs_without_their_full_text_match_while_their_page_is_queued(
    job_store: JobStore, queue: TaskQueue, states: SourceStateStore
) -> None:
    filling = Ingestor(job_store, queue, states, fill_text=True)
    source = FakeSource()
    source.jobs = [posting(1, description="Snippet.", description_complete=False), posting(2)]
    report = await filling.run(source, SearchQuery(), alert=True)
    tasks = list(iter(queue.claim, None))
    assert report.queued == 2
    assert [t.type for t in tasks] == ["fill_text", MATCH_TASK, MATCH_TASK]
    assert tasks[0].key == tasks[1].key != tasks[2].key
    snippet_only = job_store.get(job_store.save(posting(1, description="Snippet.")).job_id)
    assert snippet_only is not None
    assert not snippet_only.description_complete  # a source's snippet stays marked a snippet


async def test_without_filling_every_job_is_matched_directly(ingestor: Ingestor) -> None:
    source = FakeSource()
    source.jobs = [posting(1, description="Snippet.", description_complete=False)]
    await ingestor.run(source, SearchQuery(), alert=True)
    task = ingestor.queue.claim()
    assert task is not None
    assert task.type == MATCH_TASK


async def test_catch_up_alerts_even_on_the_first_read(ingestor: Ingestor) -> None:
    source = FakeSource()
    source.jobs = [posting(1)]
    report = await ingestor.run(source, SearchQuery(hours_old=48), alert=True)
    assert (report.queued, report.baseline) == (1, False)
    claimed = ingestor.queue.claim()
    assert claimed is not None


async def test_alerts_outrank_background_work(ingestor: Ingestor) -> None:
    ingestor.queue.enqueue("tailor", "old", priority=Priority.BACKGROUND)
    source = FakeSource()
    source.jobs = [posting(1)]
    await ingestor.run(source, SearchQuery(), alert=True)
    first = ingestor.queue.claim()
    assert first is not None
    assert first.type == MATCH_TASK


async def test_failures_are_tracked_and_re_raised(ingestor: Ingestor, states: SourceStateStore) -> None:
    source = FakeSource()
    source.error = RetryableError("HTTP 503, token=abc123secret")
    for streak in (1, 2):
        with pytest.raises(RetryableError):
            await ingestor.run(source, SearchQuery())
        state = states.get(source.name)
        assert state is not None
        assert state.consecutive_failures == streak
        assert not state.baseline_done
        assert "abc123secret" not in (state.last_error or "")

    source.error = None
    await ingestor.run(source, SearchQuery())
    state = states.get(source.name)
    assert state is not None
    assert (state.consecutive_failures, state.last_error, state.baseline_done) == (0, None, True)


def notices(queue: TaskQueue) -> list[dict[str, Any]]:
    found = []
    while (task := queue.claim(["source_notice"])) is not None:
        found.append(task.payload)
        queue.complete(task)
    return found


async def test_a_source_down_for_a_while_is_reported_once_then_its_recovery(ingestor: Ingestor) -> None:
    source = FakeSource()
    source.error = RetryableError("HTTP 503, token=abc123secret")
    for _ in range(2):
        with pytest.raises(RetryableError):
            await ingestor.run(source, SearchQuery())
    assert notices(ingestor.queue) == []  # a blip is not worth a message
    for _ in range(3):  # the third failure in a row is reported; the fourth and fifth are not
        with pytest.raises(RetryableError):
            await ingestor.run(source, SearchQuery())
    [down] = notices(ingestor.queue)
    assert (down["source"], down["status"], down["streak"], down["permanent"]) == (
        "greenhouse:acme",
        "down",
        3,
        False,
    )
    assert "abc123secret" not in down["error"]

    source.error = None
    await ingestor.run(source, SearchQuery())
    assert [n["status"] for n in notices(ingestor.queue)] == ["up"]
    await ingestor.run(source, SearchQuery())
    assert notices(ingestor.queue) == []  # working, and nothing to say

    source.error = RetryableError("HTTP 502")  # a second outage is reported again
    for _ in range(3):
        with pytest.raises(RetryableError):
            await ingestor.run(source, SearchQuery())
    assert [n["status"] for n in notices(ingestor.queue)] == ["down"]


async def test_a_short_outage_recovers_quietly(ingestor: Ingestor) -> None:
    source = FakeSource()
    source.error = RetryableError("timeout")
    with pytest.raises(RetryableError):
        await ingestor.run(source, SearchQuery())
    source.error = None
    await ingestor.run(source, SearchQuery())
    assert notices(ingestor.queue) == []


async def test_a_source_that_cannot_work_is_reported_at_once(ingestor: Ingestor) -> None:
    source = FakeSource()
    source.error = PermanentError("greenhouse:acme: company board not found")
    with pytest.raises(PermanentError):
        await ingestor.run(source, SearchQuery())
    [down] = notices(ingestor.queue)
    assert (down["status"], down["permanent"], down["streak"]) == ("down", True, 1)
    with pytest.raises(PermanentError):
        await ingestor.run(source, SearchQuery())
    assert notices(ingestor.queue) == []
    source.error = None  # e.g. the user fixed the slug
    await ingestor.run(source, SearchQuery())
    assert [n["status"] for n in notices(ingestor.queue)] == ["up"]


async def test_an_unusable_posting_does_not_drop_the_batch(ingestor: Ingestor) -> None:
    source = FakeSource()
    source.jobs = [posting(1, url="https://localhost/jobs/1"), posting(2)]
    report = await ingestor.run(source, SearchQuery(), alert=True)
    assert (report.fetched, report.new) == (2, 1)


def test_unknown_source_has_no_state(states: SourceStateStore) -> None:
    assert states.get("never-seen") is None


async def test_today_search_skips_old_postings_and_verifies_undated_candidates(
    job_store: JobStore, queue: TaskQueue, states: SourceStateStore, clock: FakeClock
) -> None:
    source = FakeSource()
    cutoff = clock()
    source.jobs = [
        posting(1, posted_at=cutoff - timedelta(seconds=1)),
        posting(2, posted_at=cutoff, employer_posted_at=cutoff),
        posting(3, posted_at=None, description=""),
        posting(4, posted_at=cutoff, description=""),
    ]
    ingestor = Ingestor(job_store, queue, states, fill_text=True)
    summary = await ingestor.run(
        source, SearchQuery(published_since=cutoff, require_employer_date=True), alert=True
    )
    assert (summary.fetched, summary.new, summary.queued) == (4, 3, 3)
    accepted = queue.claim([MATCH_TASK])
    verify = queue.claim(["fill_text"])
    assert accepted and verify
    dated = job_store.get(accepted.key)
    undated = job_store.get(verify.key)
    assert dated and dated.posted_at == cutoff
    assert undated and undated.posted_at is None
    board_dated = queue.claim(["fill_text"])
    assert board_dated and job_store.get(board_dated.key).posted_at == cutoff
    assert queue.claim([MATCH_TASK]) is None


async def test_existing_exact_posting_gains_full_description_once(
    ingestor: Ingestor, job_store: JobStore
) -> None:
    source = FakeSource()
    source.jobs = [posting(1, description="Just a preview", description_complete=False)]
    await ingestor.run(source, SearchQuery())
    source.jobs = [posting(1, description="Specific requirements and responsibilities. " * 80)]
    result = await ingestor.run(source, SearchQuery())
    assert (result.new, result.queued) == (0, 1)
    task = ingestor.queue.claim()
    assert task and task.type == MATCH_TASK
    assert job_store.get(task.key).description_complete
    assert len(job_store.full_text(task.key)) > 3000
    assert (await ingestor.run(source, SearchQuery())).queued == 0
