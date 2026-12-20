"""The ``match`` task: run the funnel for one job, store the result, and queue an alert for strong matches."""

from __future__ import annotations

import logging
from collections.abc import Callable

from sarthi.ai.scoring import AiScorer
from sarthi.clock import Clock, utcnow
from sarthi.db.jobs import JobStore
from sarthi.db.matches import MatchRecord, MatchStore
from sarthi.db.tasks import TaskRecord
from sarthi.matching.decide import Decision, Thresholds
from sarthi.matching.funnel import evaluate
from sarthi.profile.models import LOGIC_VERSION, Profile, match_version
from sarthi.queue import names
from sarthi.queue.tasks import DeferError, PermanentError, Priority, RetryableError, TaskQueue

log = logging.getLogger(__name__)

ALERT_TASK = names.ALERT
WAIT_FOR_PROFILE_S = 3600
AI_TRIES = 4  # then the keyword score is kept, marked as not read by the AI (never an instant alert)
AI_WAIT_S = 1800  # 30 min, 1 h, 1.5 h: a free tier's minute and hourly limits reset in between
CHAT_FIRST_WAIT_S = 20  # the user's own messages use the (local) AI first
__all__ = [
    "AI_TRIES",
    "AI_WAIT_S",
    "ALERT_TASK",
    "LOGIC_VERSION",
    "WAIT_FOR_PROFILE_S",
    "Matcher",
    "match_version",
]


class Matcher:
    """Handles ``match`` tasks."""

    def __init__(  # noqa: PLR0913  (explicit dependencies; all keyword-only after the stores)
        self,
        jobs: JobStore,
        matches: MatchStore,
        queue: TaskQueue,
        load_profile: Callable[[], Profile | None],
        *,
        thresholds: Thresholds = Thresholds(),  # noqa: B008  (frozen dataclass, safe default)
        ai: AiScorer | None = None,
        ai_paused: Callable[[], bool] = lambda: False,
        learned: Callable[[], Thresholds] | None = None,
        clock: Clock = utcnow,
    ) -> None:
        """Read jobs from ``jobs``, write results to ``matches``, queue alerts on ``queue``.

        ``learned`` gives the thresholds as moved by the user's recent taps; without it, ``thresholds``.
        """
        self._learned = learned
        self.jobs = jobs
        self.matches = matches
        self.queue = queue
        self._load_profile = load_profile
        self.thresholds = thresholds
        self.ai = ai
        self._ai_paused = ai_paused
        self._clock = clock

    def _yield_to_chat(self) -> None:
        if self._ai_paused():
            raise DeferError(CHAT_FIRST_WAIT_S)

    async def handle(self, task: TaskRecord) -> None:
        """Match the job named by ``task.key``."""
        profile = self._load_profile()
        if profile is None:
            raise DeferError(WAIT_FOR_PROFILE_S)  # not set up yet: keep the job, try again later
        job = self.jobs.get(task.key)
        if job is None:
            raise PermanentError(f"job {task.key} no longer exists")
        if full_text := self.jobs.full_text(task.key):
            # model_copy skips validation; safe here because the value is a plain str.
            job = job.model_copy(update={"description": full_text})

        thresholds = self._learned() if self._learned is not None else self.thresholds
        first_seen = (
            self.jobs.first_seen_at(task.key)
            if job.posted_at is None or profile.preferences.recent_discovery
            else None
        )
        result = await evaluate(
            job,
            profile,
            self._clock(),
            thresholds,
            self.ai,
            first_seen_at=first_seen,
            before_ai=self._yield_to_chat,
        )
        current = self._load_profile()
        if current is None or current.version != profile.version:
            raise DeferError(WAIT_FOR_PROFILE_S if current is None else 0)
        if result.ai_missing and task.attempts < AI_TRIES:
            # The AI is busy or its daily limit is spent: wait for it rather than show a keyword-only score.
            raise RetryableError("the AI could not read the job yet", retry_after=AI_WAIT_S * task.attempts)
        self.matches.save(
            MatchRecord(
                job_id=task.key,
                profile_version=match_version(profile),
                score=result.score,
                decision=result.decision.value,
                rule=result.outcome.rule,
                hidden_because=result.outcome.hidden_because,
                reasons=result.reasons,
                notes=result.notes,
                ai_used=result.ai_used,
            )
        )
        if result.decision is Decision.ALERT:
            self.queue.enqueue(ALERT_TASK, task.key, priority=Priority.ALERT)
        log.debug("%s %s: %s (%d)", job.company, job.title, result.decision, result.score)
