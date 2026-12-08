import asyncio
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from typer.testing import CliRunner

from sarthi.app import ALIVE_KEY, build, next_digest_at
from sarthi.cli import app as cli
from sarthi.clock import to_iso
from sarthi.config import Settings, get_settings
from sarthi.db.matches import MatchRecord
from sarthi.db.tasks import TaskRecord, TaskStatus
from sarthi.profile.models import match_version
from sarthi.profile.store import profile_path, save_profile
from sarthi.queue import names
from sarthi.queue.tasks import Priority
from tests.conftest import FakeClock
from tests.matching.conftest import make_job, make_profile

IST = timezone(timedelta(hours=5, minutes=30))


@pytest.fixture
def india_clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The computer's own clock set to India's, whatever zone the test machine runs in (CI: UTC)."""
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.usefixtures("india_clock")
def test_next_digest_today_or_tomorrow() -> None:
    morning = datetime(2026, 11, 20, 9, 0, tzinfo=IST)
    evening = datetime(2026, 11, 20, 20, 0, tzinfo=IST)
    assert next_digest_at(morning, 19).astimezone(IST).hour == 19
    assert next_digest_at(morning, 19).astimezone(IST).date() == morning.date()
    assert next_digest_at(evening, 19).astimezone(IST).date() == morning.date() + timedelta(days=1)


async def test_build_without_any_bot_runs_with_the_dashboard_only(tmp_path: Path) -> None:
    sarthi = build(Settings(_env_file=None, data_dir=tmp_path, llm_fast_models=[], llm_quality_models=[]))
    try:
        assert sarthi.telegram is False
    finally:
        await sarthi.bot.api.aclose()
        for client in sarthi.ai_clients:
            await client.aclose()
        sarthi.conn.close()


async def test_build_wires_the_worker_and_schedules_one_digest(tmp_path: Path, clock: FakeClock) -> None:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        telegram_bot_token=SecretStr("1:x"),
        llm_fast_models=[],
        llm_quality_models=[],
        watch_companies=["greenhouse/razorpay", "not-valid"],
    )
    sarthi = build(settings, clock=clock)
    try:
        workers = (
            sarthi.worker(),
            sarthi.user_worker(),
            sarthi.document_worker(),
            sarthi.browser_worker(),
            sarthi.fetch_worker(),
            sarthi.match_worker(),
        )
        assert set().union(*(worker.handlers for worker in workers)) == {
            "source_check",
            "fill_text",
            "match",
            "alert",
            "auto_apply",
            "digest",
            "catchup",
            "catchup_report",
            "documents",
            "documents_ready",
            "resume_preflight",
            "form_check",
            "ask_questions",
            "apply",
            "submit",
            "apply_preview",
            "apply_result",
            "mail_check",
            "quiet_check",
            "reply_notice",
            "followup_notice",
            "source_notice",
        }
        assert sum(len(worker.handlers) for worker in workers) == len(sarthi.handlers())
        assert set(workers[2].handlers) == {"documents"}
        assert set(workers[3].handlers) == {"resume_preflight", "apply", "submit"}
        assert workers[3].concurrency == 1
        assert {"form_check", "documents_ready"} <= set(workers[1].handlers)
        assert sarthi.bot.setup is not None
        assert set(workers[4].handlers) == {"fill_text"}
        assert set(workers[5].handlers) == {"match"}
        assert set(sarthi.worker().handlers) == {
            "source_check",
            "catchup",
            "mail_check",
            "quiet_check",
        }  # never blocks the user
        planned = set(sarthi.sources.planned)
        assert {
            "boards:linkedin",
            "boards:indeed",
            "boards:shine",
            "catalog:ats-scrapers",  # on by default; Adzuna and Jooble only with keys
            "greenhouse:razorpay",
            "search:freehire",
            "feed:hackernews",
            "feed:india-remote",
            "feed:new-grad",
            "feed:ats-new",
        } <= planned
        assert len([name for name in planned if name.startswith("feed:")]) == len(settings.feeds)
        sarthi.schedule_digest()
        sarthi.schedule_digest()
        assert sarthi.queue.store.task_counts()[TaskStatus.PENDING] == 1
        assert not any(client.available for client in sarthi.ai_clients)

        sarthi.bot.jobs.save(make_job(description="Build payment APIs in Python. " * 12))
        sarthi.bot.jobs.save(
            make_job(url="https://example.com/jobs/2", title="Data Engineer", description="")
        )
        # Freehire's ~1,000-character cut, saved as "complete" before 2026-11-30: its page is read first too.
        sarthi.bot.jobs.save(
            make_job(
                url="https://example.com/jobs/3",
                source="freehire",
                title="Data Analyst",
                company="Delta",
                description="Build APIs. " * 80,
            )
        )
        sarthi.bot.jobs.save(
            make_job(url="https://example.com/jobs/4", title="Systems Analyst", description_complete=False),
            full_text="Long feed excerpt. " * 100,
        )
        assert sarthi.rematch_after_upgrade() == 4  # matching logic changed: recent jobs matched again
        assert sarthi.rematch_after_upgrade() == 0  # once
        assert sarthi.queue.active("match") == 1
        assert sarthi.queue.active("fill_text") == 3  # titles and excerpts need their own page
    finally:
        await sarthi.bot.api.aclose()
        for client in sarthi.ai_clients:
            await client.aclose()
        sarthi.conn.close()


async def test_ready_applications_progress_while_both_document_slots_are_busy(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sarthi = build(Settings(_env_file=None, data_dir=tmp_path), clock=clock)
    documents_busy, release_documents, filled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    documents_started = 0
    stages: list[str] = []

    async def prepare(task: TaskRecord) -> None:
        nonlocal documents_started
        documents_started += 1
        if documents_started == 2:
            documents_busy.set()
        await release_documents.wait()

    async def submit(task: TaskRecord) -> None:
        stages.append("submit")

    async def fill(task: TaskRecord) -> None:
        stages.append("fill")
        filled.set()

    async def handoff(task: TaskRecord) -> None:
        sarthi.queue.enqueue(names.APPLY, task.key, priority=Priority.APPLY)

    monkeypatch.setattr(sarthi, "prepare_documents", prepare)
    monkeypatch.setattr(sarthi.applier, "handle_submit", submit)
    monkeypatch.setattr(sarthi.applier, "handle_apply", fill)
    monkeypatch.setattr(sarthi.bot, "handle_documents_ready", handoff)
    sarthi.queue.enqueue(names.DOCUMENTS, "one", priority=Priority.ALERT)
    sarthi.queue.enqueue(names.DOCUMENTS, "two", priority=Priority.ALERT)
    document_worker = sarthi.document_worker()
    workers = (document_worker, sarthi.user_worker(), sarthi.browser_worker())
    tasks = [asyncio.create_task(document_worker.run())]
    try:
        await asyncio.wait_for(documents_busy.wait(), timeout=2)
        sarthi.queue.enqueue(names.DOCUMENTS_READY, "three", priority=Priority.ALERT)  # existing queue row
        sarthi.queue.enqueue(names.SUBMIT, "four", priority=Priority.SUBMIT)
        tasks.extend(asyncio.create_task(worker.run()) for worker in workers[1:])
        await asyncio.wait_for(filled.wait(), timeout=5)
        assert stages == ["submit", "fill"]
        assert not release_documents.is_set()
    finally:
        release_documents.set()
        await sarthi._shutdown(workers, tasks)


async def test_matching_on_a_local_model_when_the_user_turns_it_on(tmp_path: Path, clock: FakeClock) -> None:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        telegram_bot_token=SecretStr("1:x"),
        llm_fast_models=["ollama/qwen2.5:7b"],
        llm_quality_models=[],
        llm_local_matching=True,  # a computer with a GPU: matching fully offline
    )
    sarthi = build(settings, clock=clock)
    try:
        matching = sarthi.ai_clients[-1]
        assert [e.label for e in matching.endpoints] == ["ollama/qwen2.5:7b"]
        assert matching.available
    finally:
        await sarthi.bot.api.aclose()
        for client in sarthi.ai_clients:
            await client.aclose()
        sarthi.conn.close()


async def test_matching_never_uses_a_local_model(tmp_path: Path, clock: FakeClock) -> None:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        telegram_bot_token=SecretStr("1:x"),
        groq_api_key=SecretStr("k"),
        llm_fast_models=["groq/fast-model", "ollama/qwen2.5:3b"],
        llm_quality_models=[],
    )
    sarthi = build(settings, clock=clock)
    try:
        labels = [[e.label for e in client.endpoints] for client in sarthi.ai_clients]
        assert ["groq/fast-model", "ollama/qwen2.5:3b"] in labels  # reply tracking may still use it
        matching = sarthi.ai_clients[-1]
        assert [e.label for e in matching.endpoints] == ["groq/fast-model"]  # cloud models only
    finally:
        await sarthi.bot.api.aclose()
        for client in sarthi.ai_clients:
            await client.aclose()
        sarthi.conn.close()

    only_local = build(settings.model_copy(update={"llm_fast_models": ["ollama/qwen2.5:3b"]}), clock=clock)
    try:
        assert not only_local.ai_clients[-1].available  # nothing to call: matching uses the free score
    finally:
        await only_local.bot.api.aclose()
        for client in only_local.ai_clients:
            await client.aclose()
        only_local.conn.close()


def test_pair_command_prints_a_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SARTHI_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        result = CliRunner().invoke(cli, ["pair"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 0
    assert "/start " in result.stdout
    assert "expires in 15 minutes" in result.stdout


class SilentApi:
    """Stands in for Telegram in end-to-end app tests."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.files: list[str] = []

    async def send_message(self, chat_id: int, text: str, markup: Any = None) -> int:
        self.sent.append(text)
        return len(self.sent)

    async def send_document(
        self, chat_id: int, filename: str, content: bytes, caption: str = "", mime: str = ""
    ) -> int:
        self.files.append(filename)
        return 1

    async def aclose(self) -> None:
        return None


def quiet_app(tmp_path: Path, clock: Any = None, **settings: Any) -> Any:
    base = {
        "_env_file": None,
        "data_dir": tmp_path,
        "telegram_bot_token": SecretStr("1:x"),
        "llm_fast_models": [],
        "llm_quality_models": [],
        "job_boards": [],
        "feeds": [],
        "freehire": False,
        "shine": False,
        "amazon_jobs": False,
        "idealist": False,
        "india_career_boards": False,
        "jobgether": False,
        "catalog": False,  # no network in tests
    }
    sarthi = build(Settings(**(base | settings)), **({"clock": clock} if clock else {}))
    api = SilentApi()
    sarthi.bot.api = api  # type: ignore[assignment]
    sarthi.bot.catchup.api = api  # type: ignore[assignment]
    return sarthi, api


async def close(sarthi: Any) -> None:
    for client in sarthi.ai_clients:
        await client.aclose()
    sarthi.conn.close()


async def test_catchup_needs_pairing_and_a_profile(tmp_path: Path) -> None:
    sarthi, _ = quiet_app(tmp_path)
    try:
        assert "pair" in (sarthi.catchup_problem() or "")
        sarthi.bot.chats.set_state("telegram.owner_chat_id", "111")
        assert "/setup" in (sarthi.catchup_problem() or "")
        save_profile(profile_path(tmp_path), make_profile())
        assert sarthi.catchup_problem() is None
    finally:
        await close(sarthi)


async def test_one_shot_catchup_sends_the_batch_and_exits(tmp_path: Path) -> None:
    sarthi, api = quiet_app(tmp_path)
    sarthi.bot.chats.set_state("telegram.owner_chat_id", "111")
    save_profile(profile_path(tmp_path), make_profile())
    assert await sarthi.run_catchup(48, timeout=timedelta(seconds=30))
    assert any("Catch-up: last 2 days" in text for text in api.sent)


@pytest.mark.parametrize(
    ("away", "paired", "with_profile", "started"),
    [
        (timedelta(days=3), True, True, True),
        (timedelta(days=30), True, True, True),  # capped at 7 days
        (timedelta(hours=2), True, True, False),  # a short break: normal alerts
        (timedelta(days=3), False, True, False),
        (timedelta(days=3), True, False, False),
    ],
)
async def test_catchup_after_the_computer_was_off(
    tmp_path: Path, clock: FakeClock, away: timedelta, paired: bool, with_profile: bool, started: bool
) -> None:
    sarthi, api = quiet_app(tmp_path, clock)
    try:
        sarthi.bot.chats.set_state(ALIVE_KEY, to_iso(clock() - away))
        if paired:
            sarthi.bot.chats.set_state("telegram.owner_chat_id", "111")
        if with_profile:
            save_profile(profile_path(tmp_path), make_profile())
        assert await sarthi.catch_up_after_absence() is started
        assert sarthi.queue.active("catchup") == int(started)
        if started:
            assert "Welcome back" in api.sent[-1]
            assert ("7 days" in api.sent[-1]) is (away > timedelta(days=7))
    finally:
        await close(sarthi)


@pytest.mark.parametrize("value", [None, "garbage"])
async def test_no_catchup_without_a_valid_last_run(tmp_path: Path, value: str | None) -> None:
    sarthi, _ = quiet_app(tmp_path)
    try:
        sarthi.bot.chats.set_state("telegram.owner_chat_id", "111")
        save_profile(profile_path(tmp_path), make_profile())
        sarthi.bot.chats.set_state(ALIVE_KEY, value)
        assert not await sarthi.catch_up_after_absence()
    finally:
        await close(sarthi)


def test_catchup_command_explains_what_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SARTHI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SARTHI_TELEGRAM_BOT_TOKEN", "1:x")
    get_settings.cache_clear()
    try:
        result = CliRunner().invoke(cli, ["catchup", "--days", "2"])
        too_far = CliRunner().invoke(cli, ["catchup", "--days", "30"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 1
    assert "pair" in result.output
    assert too_far.exit_code != 0


async def test_the_dashboards_actions_do_what_the_telegram_buttons_do(
    tmp_path: Path, clock: FakeClock
) -> None:
    from sarthi.app import WebActions  # noqa: PLC0415
    from sarthi.chat.applying import PENDING  # noqa: PLC0415
    from sarthi.db.chat import JobStatus  # noqa: PLC0415
    from sarthi.queue import names  # noqa: PLC0415

    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        telegram_bot_token=SecretStr("1:x"),
        llm_fast_models=[],
        llm_quality_models=[],
    )
    sarthi = build(settings, clock=clock)
    try:
        web = WebActions(sarthi)
        assert web.profile() is None
        sarthi.bot.jobs.save(make_job())
        assert web.save_profile(make_profile()) == 1  # the recent job is matched again
        assert web.profile() == make_profile()
        job_id = sarthi.bot.jobs.save(
            make_job(url="https://jobs.lever.co/acme/9", title="AI Engineer")
        ).job_id
        assert web.choose(job_id, "apply")
        assert sarthi.bot.chats.job_status(job_id) is JobStatus.APPLY
        assert sarthi.queue.claim([names.DOCUMENTS]) is not None
        assert not web.choose("missing", "apply")
        web.set_paused(True)
        assert web.controls().paused
        assert web.set_auto_line("60") is not None
        assert web.set_auto_line("90") is None
        assert web.controls().auto_line == 90
        sarthi.bot.chats.set_state(PENDING + job_id, '{"code": "ABC234", "screenshot": "screenshots/x.png"}')
        assert web.pending() == {}  # its page is not open (e.g. after a restart): no Submit that cannot work
        sarthi.bot.chats.set_state(PENDING + job_id, '{"code": "ABC234", "screenshot": "screenshots/x.png"}')
        sarthi.applier.engine.can_submit = lambda job, code: code == "ABC234"  # type: ignore[method-assign]
        assert web.pending()[job_id].screenshot == "screenshots/x.png"
        assert web.submit(job_id)
        submit = sarthi.queue.claim([names.SUBMIT])
        assert submit is not None and submit.payload == {"code": "ABC234"}
        assert not web.submit(job_id)  # only once
        with pytest.raises(ValueError, match="almost no text"):
            web.resume_text(b"  ")
    finally:
        await sarthi.bot.api.aclose()
        for client in sarthi.ai_clients:
            await client.aclose()
        sarthi.conn.close()


async def test_current_titles_match_before_pending_description_fetches_finish(
    tmp_path: Path, clock: FakeClock
) -> None:
    sarthi = build(Settings(_env_file=None, data_dir=tmp_path), clock=clock)
    profile = make_profile(recent_discovery=True)
    save_profile(profile_path(tmp_path), profile)
    jobs = sarthi.bot.jobs
    dated = jobs.save(make_job(description="", posted_at=clock())).job_id
    undated = jobs.save(
        make_job(
            url="https://example.com/jobs/2",
            title="Backend Platform Engineer",
            description="",
            posted_at=None,
        )
    ).job_id
    for job_id in (dated, undated):
        sarthi.queue.enqueue(names.FILL_TEXT, job_id, delay=600)
    try:
        sarthi.queue_pending_title_matches(profile)
        first = sarthi.queue.claim([names.MATCH])
        assert first is not None and first.key == dated
        assert sarthi.queue.claim([names.MATCH]) is None
        await sarthi.matcher.handle(first)
        sarthi.queue.complete(first)
        preview = sarthi.bot.matches.get(dated)
        assert preview is not None and (preview.decision, preview.rule) == ("digest", "unread")
        assert sarthi.queue.active(names.FILL_TEXT) == 2

        jobs.set_full_text(dated, "Requires 9+ years of backend experience.")
        sarthi.queue.enqueue(names.MATCH, dated)
        updated = sarthi.queue.claim([names.MATCH])
        assert updated is not None
        await sarthi.matcher.handle(updated)
        updated_match = sarthi.bot.matches.get(dated)
        assert updated_match is not None and updated_match.decision == "hide"
    finally:
        await sarthi.filler.aclose()
        await sarthi.bot.api.aclose()
        for client in sarthi.ai_clients:
            await client.aclose()
        sarthi.conn.close()


async def test_matching_advances_while_listing_fetch_slots_are_busy(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sarthi = build(Settings(_env_file=None, data_dir=tmp_path), clock=clock)
    fetching = asyncio.Event()
    release_fetches = asyncio.Event()
    matched = asyncio.Event()

    async def fetch(task: TaskRecord) -> None:
        fetching.set()
        await release_fetches.wait()

    async def match(task: TaskRecord) -> None:
        matched.set()

    monkeypatch.setattr(sarthi.filler, "handle", fetch)
    monkeypatch.setattr(sarthi.matcher, "handle", match)
    fetch_worker, matcher = sarthi.fetch_worker(), sarthi.match_worker()
    for i in range(fetch_worker.concurrency + 1):
        sarthi.queue.enqueue(names.FILL_TEXT, f"backfill-{i}", priority=Priority.FRESH_JOB)
    workers = [asyncio.create_task(worker.run()) for worker in (fetch_worker, matcher)]
    try:
        await asyncio.wait_for(fetching.wait(), timeout=2)
        assert sarthi.queue.active(names.FILL_TEXT) == fetch_worker.concurrency + 1
        sarthi.queue.enqueue(names.MATCH, "ready-to-score")
        matcher.wake()
        await asyncio.wait_for(matched.wait(), timeout=2)
        assert not release_fetches.is_set()
    finally:
        fetch_worker.stop()
        matcher.stop()
        release_fetches.set()
        await asyncio.gather(*workers)
        await sarthi.filler.aclose()
        await sarthi.bot.api.aclose()
        for client in sarthi.ai_clients:
            await client.aclose()
        sarthi.conn.close()


async def test_upgrade_preserves_visible_matches_and_only_rescores_affected_hides(
    tmp_path: Path, clock: FakeClock
) -> None:
    sarthi = build(Settings(_env_file=None, data_dir=tmp_path), clock=clock)
    profile = make_profile(recent_discovery=True)
    save_profile(profile_path(tmp_path), profile)
    previous = f"{profile.version}.17-explicit-zero-experience"
    sarthi.bot.chats.set_state("matching.logic", "17-explicit-zero-experience")
    entries = (
        ("Backend Engineer", "digest", "unread", None),
        ("Associate Engineer", "hide", "not_relevant", "Too few overlapping skills"),
        ("Software Engineer II", "hide", "not_eligible", "Mid level role; you have 1 year(s)"),
        ("Senior Engineer", "hide", "not_eligible", "Senior level role; you have 1 year(s)"),
    )
    jobs = sarthi.bot.jobs
    matches = sarthi.bot.matches
    ids = []
    try:
        for idx, (title, decision, rule, why) in enumerate(entries):
            job_id = jobs.save(
                make_job(title=title, posted_at=clock(), url=f"https://example.com/jobs/{idx}")
            ).job_id
            ids.append(job_id)
            matches.save(MatchRecord(job_id, previous, 55, decision, rule, why, (), (), False))

        assert sarthi.rematch_after_upgrade() == 2
        assert sarthi.rematch_after_upgrade() == 0
        current = matches.get(ids[0])
        assert current and current.profile_version == match_version(profile) and current.decision == "digest"
        assert sarthi.queue.store.active_keys(names.MATCH) == set(ids[1:3])
        assert sarthi.queue.active(names.FILL_TEXT) == 0
    finally:
        await sarthi.filler.aclose()
        await sarthi.bot.api.aclose()
        for client in sarthi.ai_clients:
            await client.aclose()
        sarthi.conn.close()
