"""The match funnel, cheapest layer first (docs/ARCHITECTURE.md §2.7).

L1 hard rules -> L0 free score -> L2 AI score (only for jobs still in the running) -> decision.
A job that fails a rule or scores too low on the free layers never costs an AI call.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from sarthi.ai.scoring import AiScore, AiScorer
from sarthi.jobs.geo import seniority_of
from sarthi.jobs.models import JobPosting
from sarthi.matching.decide import Decision, Outcome, Thresholds, decide
from sarthi.matching.prefilter import PrefilterResult, prefilter, shares_role_noun
from sarthi.matching.rules import check_rules
from sarthi.profile.models import Profile

# A job is worth a look only if its title is one of the user's roles, or it asks for several of their skills.
# Without this, location and recency points alone lift unrelated jobs ("Java Developer") into the digest.
MIN_SKILLS_WITHOUT_TITLE = 4  # the AI's read of the full job counts more than keyword overlap
MIN_JUNIOR_REVIEW_SKILLS = 2
MAX_REASONS = 4
MIN_POSTING_CHARS = 300  # less is a title and a line: nothing about years, level or must-haves to judge
UNREAD_SCORE = 55  # shown at the bottom of the digest: above the hide line, far below an alert or auto-apply
UNREAD_LINE = "✗ Sarthi could not read this job's description: open it to check the years and skills it asks"
SKILLS_ONLY_CAP = 74  # not one of your job titles: shown as a fair match at most, never near-perfect


@dataclass(frozen=True, slots=True)
class MatchResult:
    """Everything the next steps need: score, decision, and the lines shown to the user."""

    score: int
    outcome: Outcome
    reasons: tuple[str, ...]
    notes: tuple[str, ...]
    ai_used: bool
    ai_missing: bool = False  # the AI should have read this job but could not answer (busy, limit reached)

    @property
    def decision(self) -> Decision:
        """Shortcut for ``outcome.decision``."""
        return self.outcome.decision


def _clamp(value: float) -> int:
    return max(0, min(100, round(value)))


def _match_generic_title(
    job: JobPosting, profile: Profile, free: PrefilterResult, score: int, notes: tuple[str, ...]
) -> MatchResult:
    if (
        free.skill_hits >= MIN_JUNIOR_REVIEW_SKILLS
        and not job.title_only
        and len(job.description.strip()) >= MIN_POSTING_CHARS
        and seniority_of(job.title) == "junior"
        and shares_role_noun(job, profile)
    ):
        note = "This junior title is broad. Check whether the duties match your target role."
        return MatchResult(
            score, Outcome(Decision.DIGEST, "role_review"), free.reasons, (*notes, note), False
        )
    why = "Not one of your target roles, and it asks for few of your skills"
    return MatchResult(0, Outcome(Decision.HIDE, "not_relevant", why), free.reasons, notes, False)


async def evaluate(  # noqa: PLR0913 (explicit scoring inputs)
    job: JobPosting,
    profile: Profile,
    now: datetime,
    thresholds: Thresholds = Thresholds(),  # noqa: B008  (frozen dataclass, safe default)
    ai: AiScorer | None = None,
    *,
    first_seen_at: datetime | None = None,
    before_ai: Callable[[], None] = lambda: None,
) -> MatchResult:
    """Run the funnel for one job."""
    rules = check_rules(job, profile, now=now, first_seen_at=first_seen_at)
    if not rules.eligible:
        outcome = decide(rules, 0, thresholds)
        return MatchResult(0, outcome, (), rules.notes, ai_used=False)

    free = prefilter(job, profile, now)
    free_score = _clamp(free.score + rules.location_points)
    details = len(job.description.strip())
    if free.title_share == 0 and free.skill_hits < MIN_SKILLS_WITHOUT_TITLE:
        return _match_generic_title(job, profile, free, free_score, rules.notes)
    reasons = free.reasons
    if job.title_only or (ai is not None and ai.available and details < MIN_POSTING_CHARS):
        if free.title_share == 0:
            why = "Title does not match your target roles"
            return MatchResult(0, Outcome(Decision.HIDE, "not_relevant", why), (), rules.notes, False)
        title_reasons = tuple(reason for reason in reasons if reason.startswith("Title"))
        return MatchResult(
            UNREAD_SCORE,
            Outcome(Decision.DIGEST, "unread"),
            (UNREAD_LINE, *title_reasons),
            rules.notes,
            False,
        )
    ai_verdict: AiScore | None = None
    # Pay can stay unknown while the model checks the role, skills and experience.
    ai_wanted = (
        not rules.experience_gap and ai is not None and ai.available and free_score >= thresholds.ai_from
    )
    if ai is not None and ai_wanted:
        before_ai()
        ai_verdict = await ai.score(job, profile)

    if ai_verdict is not None and ai_verdict.blocker is not None:
        outcome = Outcome(Decision.HIDE, "not_eligible", ai_verdict.blocker)
        return MatchResult(0, outcome, ai_verdict.reasons[:MAX_REASONS], rules.notes, ai_used=True)

    if ai_verdict is None:
        score, confidence = free_score, None
    else:
        # The shown match is the AI's evidence-based fit. Keyword, recency and location points only decided
        # whether the job was worth reading; adding them back would lift a wrong role into the 70s.
        score = ai_verdict.score
        confidence = ai_verdict.confidence
        reasons = ai_verdict.reasons + tuple(r for r in reasons if r.startswith("Title"))
        if free.title_share == 0:
            # Kept for its skills, not its title (a MERN or "Cloud Engineer" job): it was shown in the
            # digest at 92-96, as if a perfect fit for a backend role.
            score = min(score, SKILLS_ONLY_CAP)

    outcome = decide(rules, score, thresholds, confidence)
    if (
        outcome.rule == "weak"
        and ai_verdict is not None
        and not rules.experience_gap
        and free.title_share == 1.0
        and free.skill_hits >= MIN_SKILLS_WITHOUT_TITLE
        and free_score >= thresholds.alert_at
    ):
        outcome = Outcome(Decision.DIGEST, "skill_gap_review")
        score = min(free_score, SKILLS_ONLY_CAP)
        reasons = (
            f"Role and skills match locally. AI rated the job {ai_verdict.score}/100. Check the gaps below.",
            *ai_verdict.reasons,
        )
    if outcome.decision is Decision.ALERT and free.title_share == 0:
        outcome = Outcome(Decision.DIGEST, "skills_only")  # instant alerts are for the user's own roles
    elif outcome.decision is Decision.ALERT and ai_wanted and ai_verdict is None:
        # The AI is set up but could not read the full posting now (limit reached, provider down): years
        # asked, level and must-have skills are unchecked, so the job waits for the digest, not the phone.
        outcome = Outcome(Decision.DIGEST, "unchecked")
    return MatchResult(
        score,
        outcome,
        reasons[:MAX_REASONS],
        rules.notes,
        ai_used=ai_verdict is not None,
        ai_missing=ai_wanted and ai_verdict is None,
    )
