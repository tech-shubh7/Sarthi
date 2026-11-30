"""The documents task end to end with a fake AI, and their delivery on Telegram."""

import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from sarthi.ai.client import AiUnavailableError, BudgetExhaustedError
from sarthi.ai.documents import ClaimCheck, CoverAnswer, ResumeChange, ResumeChanges
from sarthi.chat.telegram.bot import TelegramBot
from sarthi.db.chat import ChatStore
from sarthi.db.documents import DocumentStore
from sarthi.db.jobs import JobStore
from sarthi.db.matches import MatchStore
from sarthi.db.tasks import TaskRecord
from sarthi.documents import handler
from sarthi.documents.handler import AI_WAIT_REASON_KEY, LAST_TRY, NO_AI, NO_RESUME, DocumentMaker
from sarthi.documents.html_resume import resume_pdf_html
from sarthi.documents.inplace import OwnDesign
from sarthi.documents.render import TypstUnavailableError, pdf_text, resume_pdf
from sarthi.profile.master import MasterResume
from sarthi.profile.models import Preferences, Profile
from sarthi.queue import names
from sarthi.queue.tasks import RetryableError, TaskQueue
from sarthi.queue.worker import Worker
from tests.chat.test_bot import OWNER, pair
from tests.chat.test_catchup import FileApi
from tests.conftest import FakeClock
from tests.documents.test_documents import RESUME_TEXT, master
from tests.matching.conftest import make_job


class FakeAi:
    """Answers each prompt by name; ``None`` means the provider is busy."""

    def __init__(self, answers: dict[str, BaseModel | None], available: bool = True) -> None:
        self.answers = answers
        self.available = available
        self.asked: list[str] = []

    async def structured(self, prompt: Any, schema: Any, **data: Any) -> Any:
        self.asked.append(prompt.name)
        answer = self.answers.get(prompt.name)
        if answer is None:
            raise AiUnavailableError("busy")
        return answer


def good_answers() -> dict[str, BaseModel | None]:
    return {
        "master_resume": master().model_copy(
            update={"contact": master().contact.model_copy(update={"email": ""})}
        ),
        "tailor_changes": ResumeChanges(
            changes=[
                ResumeChange(
                    path="experience[0].bullets",
                    action="reorder",
                    value=[
                        "Added a RAG search with LangChain and pgvector",
                        "Built 12 FastAPI services handling 5k requests per minute",
                        "Cut p95 latency by 40% with Redis caching",
                    ],
                ),
                ResumeChange(
                    path="experience[0].bullets[1]",
                    original="Cut p95 latency by 40% with Redis caching",
                    value="Cut p95 latency by 40% by caching in Redis",
                ),
            ]
        ),
        "cover_letter": CoverAnswer(
            paragraphs=[
                "I am applying for the Backend Engineer role.",
                "At Acme Labs I built 12 FastAPI services.",
            ]
        ),
        "check_claims": ClaimCheck(unsupported=[]),
    }


def profile(resume: str = RESUME_TEXT) -> Profile:
    prefs = Preferences(roles=("Backend Engineer",), home_country="IN", years_experience=1)
    return Profile(preferences=prefs, skills=("Python", "FastAPI"), resume_text=resume)


@pytest.fixture
def documents(conn: sqlite3.Connection, clock: FakeClock) -> DocumentStore:
    return DocumentStore(conn, clock=clock)


@pytest.fixture(autouse=True)
def page_printer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tailored resume printed by Typst here, so these tests need no browser (Chromium is tested apart)."""

    async def typst_page(resume: MasterResume, page: Any, pages: int | None = 1) -> bytes:
        return resume_pdf(resume)

    monkeypatch.setattr(handler, "resume_pdf_html", typst_page)


def maker(
    job_store: JobStore,
    documents: DocumentStore,
    queue: TaskQueue,
    tmp_path: Path,
    ai: FakeAi,
    who: Profile | None,
) -> DocumentMaker:
    return DocumentMaker(
        job_store,
        documents,
        queue,
        lambda: who,
        ai=ai,  # type: ignore[arg-type]
        data_dir=tmp_path,
        tailor_resume=True,
    )


def saved(job_store: JobStore) -> str:
    posting = make_job(description="Python, FastAPI, Docker and Kubernetes. RAG a plus.", company="Gamma AI")
    return job_store.save(posting).job_id


def ready(queue: TaskQueue) -> TaskRecord:
    task = queue.claim([names.DOCUMENTS_READY])
    assert task is not None
    return task


async def test_documents_are_made_stored_and_announced(
    job_store: JobStore, documents: DocumentStore, queue: TaskQueue, tmp_path: Path
) -> None:
    ai = FakeAi(good_answers())
    job_id = saved(job_store)
    await maker(job_store, documents, queue, tmp_path, ai, profile()).handle(
        TaskRecord(1, names.DOCUMENTS, job_id, {"apply": True}, 1)
    )
    record = documents.get(job_id)
    assert record is not None
    assert (tmp_path / record.resume_file).read_bytes().startswith(b"%PDF")
    assert (tmp_path / record.letter_file).name == "Asha_Rao_Gamma_AI_Cover_Letter.pdf"
    assert (
        (tmp_path / "documents" / job_id / "cover_letter.txt")
        .read_text()
        .startswith("Dear Gamma AI hiring team,")
    )
    report = record.report
    assert report["tailored_by_ai"] and report["letter_by_ai"]
    assert {c["where"] for c in report["changes"]} == {"experience[0].bullets", "experience[0].bullets[1]"}
    assert report["design"]["kind"] == "html"
    assert ai.asked.count("tailor_changes") == 1  # every change passed: no second call
    assert report["ats"] == []
    assert report["keywords"]["missing"] == ["Kubernetes"]
    task = ready(queue)
    assert task.payload["apply"] is True
    assert task.payload["error"] is None
    saved_master = MasterResume.model_validate_json((tmp_path / "master_resume.json").read_text())
    assert saved_master.contact.email == "asha.rao@example.com"  # read locally, never from the AI


@pytest.mark.parametrize(
    ("skipped", "problems", "own_used"),
    [
        ([], [], True),  # every changed line fits the person's file: their design is sent
        (["b2"], [], False),  # a line did not fit: the page carries all the changes
        ([], ["LibreOffice is not installed here"], False),  # a Word file that cannot become a PDF here
    ],
)
async def test_the_tailored_resume_keeps_the_persons_own_design_when_every_change_fits(
    job_store: JobStore,
    documents: DocumentStore,
    queue: TaskQueue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skipped: list[str],
    problems: list[str],
    own_used: bool,
) -> None:
    made = maker(job_store, documents, queue, tmp_path, FakeAi(good_answers()), profile())
    own_pdf = b""

    def own(who: Profile, base: MasterResume, tailored: MasterResume, path: Path) -> OwnDesign:
        nonlocal own_pdf
        own_pdf = resume_pdf(tailored) + b"%own-design"  # the person's file with the lines written in
        pdf = None if problems else own_pdf
        return OwnDesign(pdf, kind="pdf", applied=["b1"], skipped=skipped, problems=list(problems))

    monkeypatch.setattr(made, "_own_design", own)
    job_id = saved(job_store)
    report = await made.make(job_id, profile())
    record = documents.get(job_id)
    assert record is not None
    sent = (tmp_path / record.resume_file).read_bytes()
    assert (sent == own_pdf) is own_used
    assert report["design"]["kind"] == ("pdf" if own_used else "html")
    assert report["changes"]  # either way the job gets the tailored lines
    if not own_used:
        assert report["design"]["problems"]  # and the report says why the person's design was not used


async def test_with_tailoring_off_the_resume_is_never_rewritten_only_the_letter_is_new(
    job_store: JobStore, documents: DocumentStore, queue: TaskQueue, tmp_path: Path
) -> None:
    ai = FakeAi(good_answers())
    job_id = saved(job_store)
    own = DocumentMaker(
        job_store,
        documents,
        queue,
        profile,
        ai=ai,  # type: ignore[arg-type]
        data_dir=tmp_path,
        tailor_resume=False,
    )
    await own.handle(TaskRecord(1, names.DOCUMENTS, job_id, {"apply": True}, 1))
    record = documents.get(job_id)
    assert record is not None
    assert record.report["tailored_by_ai"] is False and record.report["letter_by_ai"] is True
    assert not any("tailor" in name for name in ai.asked)  # the AI is never asked to rewrite the resume


async def test_documents_use_chromium_if_typst_cannot_load(
    monkeypatch: pytest.MonkeyPatch,
    job_store: JobStore,
    documents: DocumentStore,
    queue: TaskQueue,
    tmp_path: Path,
) -> None:
    def blocked(*args: Any, **kwargs: Any) -> bytes:
        raise TypstUnavailableError("blocked module")

    monkeypatch.setattr(handler, "resume_pdf", blocked)
    monkeypatch.setattr(handler, "letter_pdf", blocked)
    monkeypatch.setattr(handler, "resume_pdf_html", resume_pdf_html)
    job_id = saved(job_store)
    make = DocumentMaker(
        job_store,
        documents,
        queue,
        profile,
        ai=FakeAi(good_answers()),  # type: ignore[arg-type]
        data_dir=tmp_path,
        tailor_resume=False,
    )
    await make.handle(TaskRecord(1, names.DOCUMENTS, job_id, {}, 1))

    record = documents.get(job_id)
    assert record is not None
    text, pages = pdf_text((tmp_path / record.letter_file).read_bytes())
    assert pages == 1
    assert "Asha Rao" in text and "Gamma AI" in text
    resume, pages = pdf_text((tmp_path / record.resume_file).read_bytes())
    assert pages in {1, 2} and "asha.rao@example.com" in resume


async def test_a_change_that_adds_a_fact_goes_back_once_and_never_reaches_the_resume(
    job_store: JobStore, documents: DocumentStore, queue: TaskQueue, tmp_path: Path
) -> None:
    untrue = ResumeChange(
        path="experience[1].bullets[0]",
        original="Wrote Express.js APIs and Jest tests",
        value="Wrote Python and Express.js APIs and Jest tests",  # Python is on the resume, not in this line
    )
    ai = FakeAi(good_answers() | {"tailor_changes": ResumeChanges(changes=[untrue])})
    job_id = saved(job_store)
    report = await maker(job_store, documents, queue, tmp_path, ai, profile()).make(job_id, profile())
    assert ai.asked.count("tailor_changes") == 2  # the thrown-away change went back once
    assert report["changes"] == []
    assert any("Python" in line for line in report["kept_original"])


async def test_master_is_read_once_per_uploaded_resume(
    job_store: JobStore, documents: DocumentStore, queue: TaskQueue, tmp_path: Path
) -> None:
    ai = FakeAi(good_answers())
    job_id = saved(job_store)
    first = maker(job_store, documents, queue, tmp_path, ai, profile())
    await first.make(job_id, profile())
    await first.make(job_id, profile())
    assert ai.asked.count("master_resume") == 1
    await first.make(job_id, profile(RESUME_TEXT + "\nAwards\n- Hackathon winner"))
    assert ai.asked.count("master_resume") == 2


@pytest.mark.parametrize("prompt_name", ["master_resume", "tailor_changes", "cover_letter", "check_claims"])
async def test_documents_wait_for_paid_budget_without_using_an_attempt(
    job_store: JobStore,
    documents: DocumentStore,
    queue: TaskQueue,
    tmp_path: Path,
    clock: FakeClock,
    prompt_name: str,
) -> None:
    class CappedAi(FakeAi):
        async def structured(self, prompt: Any, schema: Any, **data: Any) -> Any:
            if prompt.name == prompt_name:
                raise BudgetExhaustedError(timedelta(hours=3).total_seconds())
            return await super().structured(prompt, schema, **data)

    job_id = saved(job_store)
    make = maker(job_store, documents, queue, tmp_path, CappedAi(good_answers()), profile())
    queue.enqueue(names.DOCUMENTS, job_id, {"apply": True})
    task = queue.claim()
    assert task and task.attempts == 1
    await Worker(queue, {names.DOCUMENTS: make.handle})._run_one(task)
    assert queue.claim() is None
    assert documents.get(job_id) is None

    clock.advance(timedelta(hours=3).total_seconds())
    retried = queue.claim()
    assert retried and retried.key == job_id and retried.attempts == 1
    assert retried.payload == {"apply": True, AI_WAIT_REASON_KEY: "budget"}


async def test_a_busy_ai_is_waited_for_until_the_last_try(
    job_store: JobStore, documents: DocumentStore, queue: TaskQueue, tmp_path: Path
) -> None:
    answers = good_answers() | {"cover_letter": None}
    job_id = saved(job_store)
    make = maker(job_store, documents, queue, tmp_path, FakeAi(answers), profile())
    waits = []
    for attempt in range(1, LAST_TRY):
        with pytest.raises(RetryableError) as caught:
            await make.handle(TaskRecord(1, names.DOCUMENTS, job_id, {}, attempt))
        waits.append(caught.value.retry_after)
    # Longer each time (a free tier's minute, then its day, resets): not five tries in a few minutes.
    assert waits == [90.0, 360.0, 1440.0, 5760.0]
    await make.handle(TaskRecord(1, names.DOCUMENTS, job_id, {}, LAST_TRY))
    record = documents.get(job_id)
    assert record is not None
    assert record.report["letter_by_ai"] is False  # the plain letter, built from the resume alone


@pytest.mark.parametrize(
    ("who", "ai", "message"),
    [
        (profile(""), FakeAi(good_answers()), NO_RESUME),
        (profile(), FakeAi({}, available=False), NO_AI),
    ],
)
async def test_problems_are_told_to_the_user(
    job_store: JobStore,
    documents: DocumentStore,
    queue: TaskQueue,
    tmp_path: Path,
    who: Profile,
    ai: FakeAi,
    message: str,
) -> None:
    job_id = saved(job_store)
    await maker(job_store, documents, queue, tmp_path, ai, who).handle(
        TaskRecord(1, names.DOCUMENTS, job_id, {}, 1)
    )
    assert ready(queue).payload["error"] == message
    assert documents.get(job_id) is None


async def test_a_deleted_job_is_told_not_retried(
    job_store: JobStore, documents: DocumentStore, queue: TaskQueue, tmp_path: Path
) -> None:
    await maker(job_store, documents, queue, tmp_path, FakeAi(good_answers()), profile()).handle(
        TaskRecord(1, names.DOCUMENTS, "gone", {}, 1)
    )
    assert ready(queue).payload["error"] == "That job is no longer stored."


# ---- delivery on Telegram -------------------------------------------------------------------------------


@pytest.fixture
def bot(
    chats: ChatStore,
    job_store: JobStore,
    conn: sqlite3.Connection,
    queue: TaskQueue,
    documents: DocumentStore,
    tmp_path: Path,
    clock: FakeClock,
) -> TelegramBot:
    return TelegramBot(
        FileApi(),  # type: ignore[arg-type]
        chats,
        job_store,
        MatchStore(conn, clock=clock),
        queue,
        documents=documents,
        data_dir=tmp_path,
        clock=clock,
    )


@pytest.fixture
def chats(conn: sqlite3.Connection, clock: FakeClock) -> ChatStore:
    return ChatStore(conn, clock=clock)


async def test_ready_documents_are_sent_then_the_application_is_queued(
    bot: TelegramBot,
    chats: ChatStore,
    clock: FakeClock,
    job_store: JobStore,
    documents: DocumentStore,
    queue: TaskQueue,
    tmp_path: Path,
) -> None:
    pair(bot, chats, clock)
    job_id = saved(job_store)
    await maker(job_store, documents, queue, tmp_path, FakeAi(good_answers()), profile()).make(
        job_id, profile()
    )
    await bot.handle_documents_ready(
        TaskRecord(1, names.DOCUMENTS_READY, job_id, {"apply": True, "error": None}, 1)
    )
    api: Any = bot.api
    assert [name for name, _, _ in api.files] == [
        "Asha_Rao_Gamma_AI_Resume.pdf",
        "Asha_Rao_Gamma_AI_Cover_Letter.pdf",
    ]
    assert "Tailored for" in api.texts()[-1]
    assert queue.active(names.FORM_CHECK) == 1


async def test_apply_after_tailored_resume_reuses_the_documents_without_sending_them_twice(
    bot: TelegramBot,
    chats: ChatStore,
    clock: FakeClock,
    job_store: JobStore,
    documents: DocumentStore,
    queue: TaskQueue,
    tmp_path: Path,
) -> None:
    # Seen live: "Tailored resume", then "Apply", sent the same two PDFs again.
    pair(bot, chats, clock)
    job_id = saved(job_store)
    ai = FakeAi(good_answers())
    make = maker(job_store, documents, queue, tmp_path, ai, profile())
    await make.make(job_id, profile())
    asked = len(ai.asked)
    await make.handle(TaskRecord(2, names.DOCUMENTS, job_id, {"apply": True}, 1))
    assert len(ai.asked) == asked  # nothing made again
    await bot.handle_documents_ready(ready(queue))
    api: Any = bot.api
    assert api.files == []
    assert "tailored resume and cover letter I sent" in api.texts()[-1]
    assert queue.active(names.FORM_CHECK) == 1
    # A changed profile makes them again; so do files that are gone.
    assert make._made_already(job_id, profile())
    assert not make._made_already(job_id, profile(RESUME_TEXT + "\nAwards\n- Prize"))
    record = documents.get(job_id)
    assert record is not None
    (tmp_path / record.letter_file).unlink()
    assert not make._made_already(job_id, profile())


async def test_errors_and_missing_files_are_explained(
    bot: TelegramBot,
    chats: ChatStore,
    clock: FakeClock,
    job_store: JobStore,
    documents: DocumentStore,
    queue: TaskQueue,
    tmp_path: Path,
) -> None:
    pair(bot, chats, clock)
    api: Any = bot.api
    await bot.handle_documents_ready(
        TaskRecord(1, names.DOCUMENTS_READY, "x", {"error": "<b>no</b> resume"}, 1)
    )
    assert api.texts()[-1] == "📄 &lt;b&gt;no&lt;/b&gt; resume"
    job_id = saved(job_store)
    await maker(job_store, documents, queue, tmp_path, FakeAi(good_answers()), profile()).make(
        job_id, profile()
    )
    record = documents.get(job_id)
    assert record is not None
    (tmp_path / record.resume_file).unlink()
    await bot.handle_documents_ready(
        TaskRecord(1, names.DOCUMENTS_READY, job_id, {"apply": True, "error": None}, 1)
    )
    assert "missing" in api.texts()[-1]
    assert queue.active(names.FORM_CHECK) == 0


async def test_docs_button_makes_documents_without_applying(
    bot: TelegramBot, chats: ChatStore, clock: FakeClock, job_store: JobStore, queue: TaskQueue
) -> None:
    pair(bot, chats, clock)
    job_id = saved(job_store)
    await bot.handle_update(
        {
            "callback_query": {
                "id": "c",
                "data": f"docs:{job_id}",
                "message": {"chat": {"id": OWNER}, "message_id": 5},
            }
        }
    )
    task = queue.claim([names.DOCUMENTS])
    assert task is not None
    assert task.payload == {"apply": False}
    assert chats.job_status(job_id) is None  # not an answer to the job


async def test_a_letter_with_unsupported_claims_is_not_used(
    job_store: JobStore, documents: DocumentStore, queue: TaskQueue, tmp_path: Path
) -> None:
    answers = good_answers() | {
        "check_claims": ClaimCheck(unsupported=["Node.js microservices for a fintech product"])
    }
    ai = FakeAi(answers)
    job_id = saved(job_store)
    report = await maker(job_store, documents, queue, tmp_path, ai, profile()).make(job_id, profile())
    assert report["letter_by_ai"] is False  # two tries, both with a merged claim: the plain letter
    assert ai.asked.count("cover_letter") == 2
    stored = documents.get(job_id)
    assert stored is not None
    text = (tmp_path / "documents" / job_id / "cover_letter.txt").read_text()
    assert (
        "I am applying for the Python Backend Engineer role at Gamma AI." in text
        or "role at Gamma AI" in text
    )


class ReviewerInSequence(FakeAi):
    """The claim reviewer answers differently on each call (``reviews`` in order)."""

    def __init__(self, answers: dict[str, BaseModel | None], reviews: list[list[str]]) -> None:
        super().__init__(answers)
        self.reviews = reviews

    async def structured(self, prompt: Any, schema: Any, **data: Any) -> Any:
        if prompt.name == "check_claims":
            self.asked.append(prompt.name)
            return ClaimCheck(unsupported=self.reviews.pop(0))
        return await super().structured(prompt, schema, **data)


async def test_a_true_first_letter_is_kept_when_the_second_try_fails(
    job_store: JobStore, documents: DocumentStore, queue: TaskQueue, tmp_path: Path
) -> None:
    # first try: true but too short (asked again); second try: the reviewer objects to something it cannot
    # point at in the letter. The true first letter is sent, not the plain one.
    ai = ReviewerInSequence(good_answers(), [[], ["a wider scope - not in the resume"]])
    job_id = saved(job_store)
    report = await maker(job_store, documents, queue, tmp_path, ai, profile()).make(job_id, profile())
    assert ai.asked.count("cover_letter") == 2
    assert report["letter_by_ai"] is True
    text = (tmp_path / "documents" / job_id / "cover_letter.txt").read_text()
    assert "At Acme Labs I built 12 FastAPI services." in text


async def test_a_letter_cut_short_by_the_reviewer_gives_way_to_the_true_first_one(
    job_store: JobStore, documents: DocumentStore, queue: TaskQueue, tmp_path: Path
) -> None:
    paragraphs = [
        "I am applying for the Backend Engineer role.",
        "At Acme Labs I built 12 FastAPI services.",
        "I would like to talk about the role.",
    ]
    answers = good_answers() | {"cover_letter": CoverAnswer(paragraphs=paragraphs)}
    ai = ReviewerInSequence(answers, [[], ["I would like to talk - a wish, flagged by a strict reviewer"]])
    job_id = saved(job_store)
    await maker(job_store, documents, queue, tmp_path, ai, profile()).make(job_id, profile())
    text = (tmp_path / "documents" / job_id / "cover_letter.txt").read_text()
    assert all(p in text for p in paragraphs)


async def test_all_caps_names_are_shown_normally(
    job_store: JobStore, documents: DocumentStore, queue: TaskQueue, tmp_path: Path
) -> None:
    answers = good_answers() | {"master_resume": master().model_copy(update={"name": "ASHA RAO"})}
    made = await maker(job_store, documents, queue, tmp_path, FakeAi(answers), profile()).master(profile())
    assert made.name == "Asha Rao"


async def test_an_application_waits_a_day_for_a_busy_ai_before_an_untailored_resume(
    job_store: JobStore, documents: DocumentStore, queue: TaskQueue, tmp_path: Path, clock: FakeClock
) -> None:
    """2026-11-30: with free AI quotas used up, auto-apply settled for an untailored resume after ~2 h and
    then held the job for the user's Submit; free quotas reset daily, so an application now waits for them."""
    from sarthi.documents.handler import AI_DOWN_RECHECK_S, AI_WAIT_KEY  # noqa: PLC0415
    from sarthi.queue.tasks import DeferError  # noqa: PLC0415

    job_id = saved(job_store)
    busy = good_answers() | {"tailor_changes": None, "cover_letter": None}
    make = DocumentMaker(
        job_store, documents, queue, profile, ai=FakeAi(busy), data_dir=tmp_path,  # type: ignore[arg-type]
        tailor_resume=True, clock=clock,
    )  # fmt: skip
    with pytest.raises(DeferError) as waiting:
        await make.handle(TaskRecord(1, names.DOCUMENTS, job_id, {"apply": True}, LAST_TRY))
    assert waiting.value.seconds == AI_DOWN_RECHECK_S
    note = waiting.value.payload
    assert note is not None and note["apply"] is True and note[AI_WAIT_KEY]
    assert note[AI_WAIT_REASON_KEY] == "provider"
    assert documents.get(job_id) is None  # nothing untailored made yet

    clock.advance(10 * 3600)  # still busy later the same day: the first note is kept
    with pytest.raises(DeferError) as again:
        await make.handle(TaskRecord(1, names.DOCUMENTS, job_id, note, LAST_TRY))
    assert again.value.payload == note

    clock.advance(17 * 3600)  # a whole day without the AI: the untailored resume, for the user's check
    await make.handle(TaskRecord(1, names.DOCUMENTS, job_id, note, LAST_TRY))
    record = documents.get(job_id)
    assert record is not None and record.report["tailored_by_ai"] is False

    # Not an application ("Tailored resume" on its own): no waiting, as before.
    other = job_store.save(
        make_job(url="https://jobs.example/other", description="Python and FastAPI.")
    ).job_id
    await make.handle(TaskRecord(2, names.DOCUMENTS, other, {}, LAST_TRY))
    assert documents.get(other) is not None


def test_a_deferred_task_keeps_its_note(queue: TaskQueue) -> None:
    queue.enqueue(names.DOCUMENTS, "j1", {"apply": True})
    task = queue.claim()
    assert task is not None
    queue.defer(task, 0, {"apply": True, "note": "x"})
    again = queue.claim()
    assert again is not None and again.payload == {"apply": True, "note": "x"}
    queue.defer(again, 0)  # no new payload: kept
    assert (queue.claim() or again).payload == {"apply": True, "note": "x"}
