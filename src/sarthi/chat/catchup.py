"""Catch-up mode in the chat (docs/ARCHITECTURE.md §2.18): "show me what I missed in the last N days".

``/catchup`` offers 24 hours, 2 days, 5 days or 7 days. A ``catchup`` task (run by the source scheduler)
searches every source over that window and queues new jobs for matching; then a ``catchup_report`` task waits
until matching has finished and sends one batch: a summary, the best matches as cards with buttons, and every
match as a spreadsheet file. While a catch-up runs, single alerts are held so the results arrive together.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from html import escape

from sarthi.chat.export import Row, matches_csv
from sarthi.chat.telegram.api import Markup, TelegramApi, buttons
from sarthi.clock import Clock, from_iso, to_iso, utcnow
from sarthi.db.chat import ChatStore, JobStatus
from sarthi.db.jobs import JobStore
from sarthi.db.matches import MatchStore
from sarthi.db.tasks import TaskRecord
from sarthi.queue import names
from sarthi.queue.tasks import DeferError, Priority, TaskQueue

log = logging.getLogger(__name__)

ACTIVE_KEY = "catchup.active"  # when the running catch-up started (ISO time)
WINDOWS: dict[int, str] = {24: "24 hours", 48: "2 days", 120: "5 days", 168: "7 days"}
CARDS = 10
WAIT_FOR_MATCHING_S = 20
MAX_WAIT = timedelta(minutes=45)  # a slow local AI must not hold the results forever
STALE_AFTER = timedelta(hours=2)  # a catch-up that crashed stops holding alerts
_DONE_STATUSES = frozenset({JobStatus.SKIPPED, JobStatus.APPLY, JobStatus.APPLIED})

ASK = "🔎 <b>Catch-up</b>: I'll search every job source for what was posted in the window you pick."
BATCH_KEY = "catchup.batch"  # the best jobs of the last catch-up, for "apply to the best N"
BATCH_SIZES = (5, 10)
BATCH_GAP_S = 240  # applications are spread out: minutes apart, not seconds (and the AI keeps up)
BATCH_JITTER_S = 120
BATCH_ASK = "Want me to apply to the best of these for you? Every form still waits for your Submit."

SendJob = Callable[[int, str, JobStatus], Awaitable[bool]]


MAX_HOURS = 168


def window_label(hours: int) -> str:
    """A window for people: "2 days", "24 hours", "36 hours"."""
    if hours in WINDOWS:
        return WINDOWS[hours]
    days, rest = divmod(hours, 24)
    return f"{days} day{'s' if days != 1 else ''}" if days and not rest else f"{hours} hours"


def window_buttons() -> Markup:
    """One button per catch-up window."""
    labels = list(WINDOWS.items())
    return buttons(
        [(f"Last {label}", f"catchup:{hours}") for hours, label in labels[:2]],
        [(f"Last {label}", f"catchup:{hours}") for hours, label in labels[2:]],
    )


def parse_window(data: str) -> int | None:
    """Hours from a ``catchup:<hours>`` button, or None when it is not one Sarthi offers."""
    _, _, value = data.partition(":")
    return int(value) if value.isdigit() and int(value) in WINDOWS else None


class CatchUp:
    """Starts catch-up runs from the chat and sends their results."""

    def __init__(  # noqa: PLR0913  (explicit dependencies)
        self,
        api: TelegramApi,
        chats: ChatStore,
        jobs: JobStore,
        matches: MatchStore,
        queue: TaskQueue,
        *,
        send_job: SendJob,
        clock: Clock = utcnow,
        match_since: Callable[[], datetime | None] = lambda: None,
        profile_version: Callable[[], str | None] = lambda: None,
        rng: random.Random | None = None,
    ) -> None:
        """Send with ``api``; ``send_job`` sends a job card with buttons; ``rng`` spaces batch applies."""
        self._rng = rng or random.Random()  # noqa: S311  (spacing, not security)
        self.api = api
        self.chats = chats
        self.jobs = jobs
        self.matches = matches
        self.queue = queue
        self._send_job = send_job
        self._clock = clock
        self._match_since = match_since
        self._profile_version = profile_version

    def running(self) -> bool:
        """True while a catch-up is collecting results (single alerts wait for the batch)."""
        started = self.chats.get_state(ACTIVE_KEY)
        if not started:
            return False
        try:
            return self._clock() - from_iso(started) < STALE_AFTER
        except ValueError:
            return False

    def start(self, hours: int) -> bool:
        """Queue a catch-up over the last ``hours`` (1-168). False when one is already running."""
        hours = max(1, min(MAX_HOURS, hours))
        if self.running():
            return False
        now = self._clock()
        self.chats.set_state(ACTIVE_KEY, to_iso(now))
        self.queue.enqueue(
            names.CATCHUP, str(hours), {"hours": hours, "started": to_iso(now)}, priority=Priority.ALERT
        )
        return True

    async def on_button(self, chat_id: int, data: str) -> None:
        """A window button was tapped."""
        hours = parse_window(data)
        if hours is None:
            return
        if not self.start(hours):
            await self.api.send_message(chat_id, "A catch-up is already running; its results are coming.")
            return
        await self.api.send_message(
            chat_id,
            f"🔎 Searching every source for jobs from the last {window_label(hours)}. "
            "I'll send the results together in a few minutes.",
        )

    async def start_after_absence(self, chat_id: int, hours: int) -> bool:
        """Sarthi was off for ``hours``: collect what was missed into one batch instead of many alerts."""
        if not self.start(hours):
            return False
        await self.api.send_message(
            chat_id,
            f"👋 Welcome back. Sarthi was off for about {window_label(min(hours, MAX_HOURS))}; "
            "I'm checking every source for what you missed and will send it together.",
        )
        return True

    def _rows(self, since: datetime) -> list[Row]:
        rows: list[Row] = []
        cutoff, version = self._match_since(), self._profile_version()
        for job_id in self.jobs.ids_active_since(since):
            match = self.matches.get(job_id)
            if match is None or match.decision not in ("alert", "digest"):
                continue
            if version is not None and match.profile_version != version:
                continue
            if cutoff is not None and not self.jobs.is_recent(job_id, cutoff):
                continue
            if self.chats.job_status(job_id) in _DONE_STATUSES:
                continue
            job = self.jobs.get(job_id)
            if job is not None:
                rows.append(Row(job, match))
        rows.sort(key=lambda row: (row.match.score, row.match.decision == "alert"), reverse=True)
        return rows

    async def handle_report(self, task: TaskRecord, chat_id: int | None) -> str:
        """``catchup_report`` task: when matching is done, send the batch and stop holding alerts.

        ``chat_id`` None (no Telegram): nothing is sent; the matches are on the dashboard. Returns a summary.
        """
        started = from_iso(str(task.payload.get("started") or to_iso(self._clock())))
        # A job whose description is still being read is matched next: wait for both.
        waiting = self.queue.active(names.MATCH) + self.queue.active(names.FILL_TEXT)
        if waiting and self._clock() - started < MAX_WAIT:
            raise DeferError(WAIT_FOR_MATCHING_S)
        hours = int(task.payload.get("hours") or 24)
        rows = self._rows(started - timedelta(hours=hours))
        try:
            if chat_id is not None:
                await self._send(chat_id, hours, task, rows, unfinished=waiting)
        finally:
            self.chats.set_state(ACTIVE_KEY, None)
        strong = sum(1 for row in rows if row.match.decision == "alert")
        return f"Catch-up of the last {window_label(hours)}: {len(rows)} match(es), {strong} strong."

    async def _send(
        self, chat_id: int, hours: int, task: TaskRecord, rows: list[Row], unfinished: int
    ) -> None:
        label = window_label(hours)
        strong = sum(1 for row in rows if row.match.decision == "alert")
        lines = [f"<b>Catch-up: last {label}</b>"]
        sources, failed = int(task.payload.get("sources") or 0), list(task.payload.get("failed") or [])
        if sources:
            lines.append(f"Searched {sources} source(s), {int(task.payload.get('new') or 0)} new job(s).")
        if failed:
            lines.append(f"⚠️ Could not read: {escape(', '.join(str(f) for f in failed[:5]))}")
        if unfinished:
            lines.append(f"⏳ {unfinished} job(s) were still being checked; they'll come as normal alerts.")
        if not rows:
            lines.append("No jobs in that window match your profile.")
            await self.api.send_message(chat_id, "\n".join(lines))
            return
        lines.append(
            f"<b>{len(rows)}</b> match your profile ({strong} strong). Best {min(CARDS, len(rows))}:"
        )
        await self.api.send_message(chat_id, "\n".join(lines))
        for row in rows[:CARDS]:
            await self._send_job(chat_id, row.match.job_id, JobStatus.DIGESTED)
        name = f"sarthi-matches-last-{label.replace(' ', '-')}-{self._clock().date().isoformat()}.csv"
        await self.api.send_document(
            chat_id, name, matches_csv(rows), caption=f"All {len(rows)} matches as a spreadsheet."
        )
        best = [row.match.job_id for row in rows[:CARDS]]
        self.chats.set_state(BATCH_KEY, ",".join(best))
        await self.api.send_message(chat_id, BATCH_ASK, batch_buttons(len(best)))

    async def on_batch(self, chat_id: int, data: str) -> None:
        """A ``batch:<n>`` button: apply to the best ``n`` jobs of the last catch-up, spaced out.

        Each goes through the normal Apply flow (tailored documents, the form's questions, then the filled
        form with a Submit button), so nothing is sent without the user's tap. One tap per catch-up.
        """
        size = parse_batch(data)
        saved = self.chats.get_state(BATCH_KEY)
        self.chats.set_state(BATCH_KEY, None)
        if size is None or not saved:
            await self.api.send_message(chat_id, "That list has expired; run /catchup again.")
            return
        if size == 0:
            await self.api.send_message(chat_id, "OK, I won't apply. Tap Apply on any card when you like.")
            return
        queued = 0
        for job_id in saved.split(","):
            if queued >= size:
                break
            if self.chats.job_status(job_id) in _DONE_STATUSES or self.jobs.get(job_id) is None:
                continue
            self.chats.set_job_status(job_id, JobStatus.APPLY)
            delay = queued * BATCH_GAP_S + (self._rng.uniform(0, BATCH_JITTER_S) if queued else 0)
            self.queue.enqueue(
                names.DOCUMENTS, job_id, {"apply": True, "batch": True}, delay=delay, priority=Priority.NORMAL
            )
            queued += 1
        if not queued:
            await self.api.send_message(chat_id, "You've already answered all of those.")
            return
        minutes = (BATCH_GAP_S + BATCH_JITTER_S) // 60
        await self.api.send_message(
            chat_id,
            f"✅ Applying to {queued} job{'s' if queued != 1 else ''}, "
            f"one every few minutes (up to {minutes}). "
            "For each you get the tailored resume and letter, any questions the form asks, then the filled "
            "form with a Submit button. Nothing is sent until you tap Submit.",
        )


def batch_buttons(available: int) -> Markup:
    """Buttons: apply to the best 5 or 10 (sizes there are enough jobs for), and "No thanks"."""
    sizes = [n for n in BATCH_SIZES if n <= available] or [available]
    return buttons(
        [(f"✅ Apply to the best {n}", f"batch:{n}") for n in sizes],
        [("No thanks", "batch:0")],
    )


def parse_batch(data: str) -> int | None:
    """``n`` from a ``batch:<n>`` button (0 is "No thanks"); None when it is not a sensible size."""
    _, _, value = data.partition(":")
    return int(value) if value.isdigit() and int(value) <= CARDS else None
