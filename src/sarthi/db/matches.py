"""Storage for match results: one row per job, replaced when the job is matched again."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from sarthi.clock import Clock, to_iso, utcnow
from sarthi.db.connection import transaction
from sarthi.db.jobs import LISTING_OPEN_SQL


@dataclass(frozen=True, slots=True)
class MatchRecord:
    """A stored match result."""

    job_id: str
    profile_version: str
    score: int
    decision: str
    rule: str
    hidden_because: str | None
    reasons: tuple[str, ...]
    notes: tuple[str, ...]
    ai_used: bool
    matched_at: str = ""


class MatchStore:
    """SQL for the ``job_match`` table."""

    def __init__(self, conn: sqlite3.Connection, clock: Clock = utcnow) -> None:
        """Use ``conn`` for all queries; ``clock`` stamps match times."""
        self._conn = conn
        self._clock = clock

    def save(self, record: MatchRecord) -> None:
        """Insert or replace the match for ``record.job_id``."""
        with transaction(self._conn) as c:
            c.execute(
                "INSERT INTO job_match (job_id, profile_version, score, decision, rule, hidden_because,"
                " reasons, notes, ai_used, matched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (job_id) DO UPDATE SET profile_version = excluded.profile_version,"
                " score = excluded.score, decision = excluded.decision, rule = excluded.rule,"
                " hidden_because = excluded.hidden_because, reasons = excluded.reasons,"
                " notes = excluded.notes,"
                " ai_used = excluded.ai_used, matched_at = excluded.matched_at",
                (
                    record.job_id,
                    record.profile_version,
                    record.score,
                    record.decision,
                    record.rule,
                    record.hidden_because,
                    json.dumps(list(record.reasons)),
                    json.dumps(list(record.notes)),
                    int(record.ai_used),
                    to_iso(self._clock()),
                ),
            )

    def get(self, job_id: str) -> MatchRecord | None:
        """The stored match, or None."""
        row = self._conn.execute("SELECT * FROM job_match WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            return None
        return MatchRecord(
            job_id=row["job_id"],
            profile_version=row["profile_version"],
            score=row["score"],
            decision=row["decision"],
            rule=row["rule"],
            hidden_because=row["hidden_because"],
            reasons=tuple(json.loads(row["reasons"])),
            notes=tuple(json.loads(row["notes"])),
            ai_used=bool(row["ai_used"]),
            matched_at=row["matched_at"],
        )

    def upgrade_role_review(  # noqa: PLR0913 (targeted revision-specific replay flags)
        self,
        previous: str,
        current: str,
        since: datetime,
        *,
        role_review: bool = True,
        seniority_review: bool = True,
        experience_review: bool = False,
    ) -> list[str]:
        """Keep compatible scores and return recent listings affected by the role-review changes."""
        with transaction(self._conn) as c:
            rows = c.execute(
                "SELECT m.job_id FROM job_match m JOIN job j ON j.id = m.job_id"  # noqa: S608
                " WHERE m.profile_version IN (?, ?)"
                f" AND {LISTING_OPEN_SQL} AND coalesce(j.posted_at, j.first_seen_at) >= ?"
                " AND ((? AND ((m.rule = 'not_eligible' AND m.hidden_because LIKE 'Asks for % years%')"
                " OR (m.rule = 'weak' AND m.ai_used = 1)))"
                " OR (? AND m.rule = 'publication_unverified') OR (? AND m.ai_used = 0"
                " AND coalesce(json_extract(j.posting, '$.seniority'), 'unknown') = 'unknown'"
                " AND m.rule NOT IN ('unread', 'not_eligible', 'not_relevant'))"
                " OR (? AND m.decision = 'hide' AND (m.rule = 'not_relevant' OR (m.rule = 'not_eligible'"
                " AND m.hidden_because LIKE 'Mid level role; you have %'))))"
                " ORDER BY j.first_seen_at DESC, j.id",
                (
                    previous,
                    current,
                    to_iso(since),
                    experience_review,
                    not previous.endswith(".20-source-date-scoring"),
                    seniority_review,
                    role_review,
                ),
            ).fetchall()
            c.execute(
                "UPDATE job_match SET profile_version = ? WHERE profile_version = ?", (current, previous)
            )
        return [str(row[0]) for row in rows]

    def auto_apply_candidates(
        self, version: str, since: datetime, threshold: int, *, include_unverified_pay: bool = False
    ) -> list[str]:
        """Current strong matches that are neither in the apply pipeline nor waiting for input."""
        rows = self._conn.execute(
            "SELECT m.job_id FROM job_match m JOIN job j ON j.id = m.job_id"  # noqa: S608 (fixed SQL fragment and bound values)
            " LEFT JOIN job_user u ON u.job_id = m.job_id"
            " WHERE m.decision = 'alert' AND m.ai_used = 1 AND m.profile_version = ? AND m.score >= ?"
            " AND (? OR m.rule != 'salary_unverified')"
            f" AND {LISTING_OPEN_SQL}"
            " AND coalesce(j.posted_at, j.first_seen_at) >= ?"
            " AND (u.status IS NULL OR u.status IN ('alerted', 'digested', 'apply'))"
            " AND NOT EXISTS (SELECT 1 FROM application a WHERE a.job_id = m.job_id)"
            " AND NOT EXISTS (SELECT 1 FROM pending_question q WHERE q.job_id = m.job_id)"
            " AND NOT EXISTS (SELECT 1 FROM task t WHERE t.key = m.job_id"
            " AND t.status IN ('pending', 'running')"
            " AND t.type IN ('auto_apply','resume_preflight','documents','documents_ready',"
            " 'form_check','apply','submit'))"
            " ORDER BY m.score DESC, coalesce(j.posted_at, j.first_seen_at) DESC, m.job_id",
            (version, threshold, include_unverified_pay, to_iso(since)),
        )
        return [str(row[0]) for row in rows]

    def career_links(self, version: str, since: datetime) -> list[str]:
        """Recent good-fit matches as candidates for direct employer polling."""
        rows = self._conn.execute(
            "SELECT j.canonical_url, json_extract(j.posting, '$.apply_url')"  # noqa: S608
            " FROM job_match m JOIN job j ON j.id = m.job_id"
            f" WHERE {LISTING_OPEN_SQL} AND m.profile_version = ? AND m.score >= 70"
            " AND m.decision IN ('alert', 'digest') AND j.first_seen_at >= ?"
            " ORDER BY m.score DESC, j.first_seen_at DESC, j.id LIMIT 200",
            (version, to_iso(since)),
        )
        return list(dict.fromkeys(str(url) for row in rows for url in row if url))

    def counts(self) -> dict[str, int]:
        """How many jobs got each decision."""
        rows = self._conn.execute("SELECT decision, count(*) AS n FROM job_match GROUP BY decision")
        return {row["decision"]: row["n"] for row in rows}

    def recent_choices(self, limit: int) -> list[tuple[bool, int]]:
        """The user's last ``limit`` Apply / Skip taps: (applied, the job's score), newest first.

        "Later" is not a choice either way, and a job today's rules hide says nothing about the jobs that
        still qualify, so both are left out.
        """
        rows = self._conn.execute(
            "SELECT u.status, m.score FROM job_user u JOIN job_match m ON m.job_id = u.job_id"
            " WHERE u.status IN ('apply', 'applied', 'skipped') AND m.decision != 'hide'"
            " ORDER BY u.updated_at DESC LIMIT ?",
            (limit,),
        )
        return [(row["status"] != "skipped", int(row["score"])) for row in rows]
