"""Read-only queries for the local dashboard: what Sarthi found, matched, sent and heard back."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from sarthi.clock import to_iso
from sarthi.db.jobs import LISTING_OPEN_SQL

MAX_ROWS = 200
MAX_QUERY_CHARS = 80
OPEN_RECENT_SQL = f"{LISTING_OPEN_SQL} AND coalesce(j.posted_at, j.first_seen_at) >= ?"
SOURCE_FILTER_SQL = (
    " AND (j.source = ? OR EXISTS (SELECT 1 FROM job_source s WHERE s.job_id = j.id AND s.source = ?))"
)
SOURCE_URL_SQL = (
    "(SELECT s.canonical_url FROM job_source s WHERE s.job_id = j.id AND s.source = ?"
    " ORDER BY s.first_seen_at, s.canonical_url LIMIT 1)"
)
# A match's answer (job_user.status), by the dashboard's answer filter. Fixed SQL: no user text goes in.
ANSWER_SQL = {
    "todo": "(u.status IS NULL OR u.status IN ('alerted', 'digested', 'later'))",
    "applied": "u.status IN ('apply', 'applied')",
    "later": "u.status = 'later'",
    "skipped": "u.status = 'skipped'",
}


@dataclass(frozen=True, slots=True)
class Overview:
    """Counts for the overview page."""

    jobs: int
    decisions: dict[str, int]  # alert / digest / hide
    shown: dict[str, int]  # job_user statuses: alerted, digested, apply, skipped, later, applied
    applications: dict[str, int]  # application statuses
    replies: dict[str, int]  # reply kinds
    tasks_waiting: dict[str, int]  # pending or running tasks by type
    ai_tokens_today: dict[str, int]  # provider -> tokens
    telegram_connected: bool = False
    pair_link: str | None = None  # the t.me link that connects Telegram, until it is used
    pair_step: str = "start"  # "create": make your own bot first; "start": tap Start in the bot


@dataclass(frozen=True, slots=True)
class DiscoveryActivity:
    """Recent intake, including listings that were filtered from Matches."""

    found: int
    last_ok_at: str | None
    active_checks: int


@dataclass(frozen=True, slots=True)
class MatchRow:
    """One match worth showing."""

    job_id: str
    title: str
    company: str
    url: str
    score: int
    decision: str
    status: str | None
    first_seen_at: str
    source: str
    posted_at: str | None = None
    ai_used: bool = True  # False: only keywords were compared (the AI has not read the job yet)
    reasons: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    employer_dated: bool = False
    pay_unverified: bool = False
    title_only: bool = False
    resume: bool = False
    letter: bool = False


@dataclass(frozen=True, slots=True)
class ListingRow:
    """One recent listing and its result for the current profile."""

    job_id: str
    title: str
    company: str
    url: str
    source: str
    posted_at: str | None
    first_seen_at: str
    decision: str | None
    hidden_because: str | None


@dataclass(frozen=True, slots=True)
class ApplicationRow:
    """One application and the latest reply about it."""

    job_id: str
    title: str
    company: str
    url: str
    status: str
    site: str
    updated_at: str
    submitted_at: str | None
    reply_kind: str | None
    detail: str = ""  # why it ended this way (e.g. why the user must apply on the site)
    resume: bool = False  # Sarthi made a tailored resume for this job (job_document.resume_file)
    letter: bool = False  # ... and a cover letter (job_document.letter_file)


@dataclass(frozen=True, slots=True)
class SourceRow:
    """One job source's health."""

    name: str
    last_ok_at: str | None
    last_checked_at: str | None
    failures: int
    last_error: str | None
    queued_at: str | None = None  # its next read is waiting in the queue since then
    running: bool = False  # being read right now


@dataclass(frozen=True, slots=True)
class SiteRow:
    """One site jobs were first found on (``job.source``): a job board, a feed or a hiring system."""

    site: str
    jobs: int
    jobs_since: int  # first found since the given time
    companies: int
    last_found_at: str


@dataclass(frozen=True, slots=True)
class CareerPageRow:
    """One company's career page on a hiring system (e.g. Greenhouse) and the jobs found on it."""

    company: str
    system: str
    jobs: int
    last_found_at: str


def _counts(conn: sqlite3.Connection, sql: str, params: tuple[object, ...] = ()) -> dict[str, int]:
    return {str(row[0]): int(row[1]) for row in conn.execute(sql, params)}


class DashboardQueries:
    """SQL for the dashboard. Every query only reads."""

    def __init__(self, conn: sqlite3.Connection, *, match_version: str | None = None) -> None:
        """Read through ``conn``."""
        self._conn = conn
        self._match_version = match_version

    def overview(self, today_start: datetime) -> Overview:
        """Totals for the overview page; AI use since ``today_start``."""
        c = self._conn
        return Overview(
            jobs=int(c.execute("SELECT count(*) FROM job").fetchone()[0]),
            decisions=_counts(c, "SELECT decision, count(*) FROM job_match GROUP BY decision"),
            shown=_counts(c, "SELECT status, count(*) FROM job_user GROUP BY status"),
            applications=_counts(c, "SELECT status, count(*) FROM application GROUP BY status"),
            replies=_counts(c, "SELECT kind, count(*) FROM reply WHERE job_id IS NOT NULL GROUP BY kind"),
            tasks_waiting=_counts(
                c, "SELECT type, count(*) FROM task WHERE status IN ('pending', 'running') GROUP BY type"
            ),
            ai_tokens_today=_counts(
                c,
                "SELECT provider, sum(prompt_tokens + completion_tokens) FROM llm_usage WHERE at >= ?"
                " GROUP BY provider",
                (to_iso(today_start),),
            ),
            telegram_connected=bool(self._state("telegram.owner_chat_id")),
            pair_link=self._pair_link(),
            pair_step=self._state("telegram.pair_step") or "start",
        )

    def _state(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row and row[0] else None

    def _pair_link(self) -> str | None:
        row = self._conn.execute("SELECT value FROM app_state WHERE key = 'telegram.pair_link'").fetchone()
        link = str(row[0]) if row and row[0] else ""
        return link if link.startswith("https://t.me/") else None  # only ever a Telegram link

    def discovery_activity(self, since: datetime) -> DiscoveryActivity:
        """How many distinct jobs arrived and when a source last completed successfully."""
        found = self._conn.execute(
            "SELECT count(*) FROM job WHERE first_seen_at >= ?", (to_iso(since),)
        ).fetchone()[0]
        last_ok = self._conn.execute("SELECT max(last_ok_at) FROM source_state").fetchone()[0]
        checks = self._conn.execute(
            "SELECT count(*) FROM task WHERE type = 'source_check' AND status IN ('pending', 'running')"
        ).fetchone()[0]
        return DiscoveryActivity(int(found), last_ok, int(checks))

    def matches_revision(self) -> str:
        """The latest visible match, discovery, and source progress."""
        row = self._conn.execute(
            "SELECT (SELECT max(matched_at) FROM job_match),"
            " (SELECT max(first_seen_at) FROM job), (SELECT max(last_checked_at) FROM source_state),"
            " (SELECT max(made_at) FROM job_document),"
            " (SELECT count(*) FROM task WHERE type='source_check' AND status IN ('pending','running'))"
        ).fetchone()
        return "|".join(str(value or "") for value in row)

    def _match_filter(  # noqa: PLR0913
        self,
        decisions: tuple[str, ...],
        since: datetime,
        query: str,
        answer: str = "any",
        source: str = "",
        *,
        date_filter: tuple[str, datetime] | None = None,
    ) -> tuple[str, list[object]]:
        marks = ", ".join("?" * len(decisions))  # only "?" marks go into the SQL: the values are parameters
        where = f"m.decision IN ({marks}) AND {OPEN_RECENT_SQL}"
        params: list[object] = [*decisions, to_iso(since)]
        if self._match_version is not None:
            where += " AND m.profile_version = ?"
            params.append(self._match_version)
        if answer in ANSWER_SQL:
            where += " AND " + ANSWER_SQL[answer]
        if source:
            where += SOURCE_FILTER_SQL
            params.extend([source[:MAX_QUERY_CHARS]] * 2)
        if date_filter:
            period, start = date_filter
            where += " AND j.first_seen_at >= ?" if period == "found" else " AND j.posted_at >= ?"
            params.append(to_iso(start))
        for word in dict.fromkeys(query[:MAX_QUERY_CHARS].split()):
            # Each word can match the role or employer. Escape LIKE operators in the user's input.
            like = "%" + word.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
            where += " AND (j.title LIKE ? ESCAPE '!' OR j.company LIKE ? ESCAPE '!')"
            params += [like, like]
        return where, params

    def matches(  # noqa: PLR0913 (pagination and independent filters)
        self,
        decisions: tuple[str, ...],
        since: datetime,
        limit: int = MAX_ROWS,
        *,
        offset: int = 0,
        query: str = "",
        sort: str = "score",
        answer: str = "any",
        source: str = "",
        date_filter: tuple[str, datetime] | None = None,
    ) -> list[MatchRow]:
        """Matches published or first seen since ``since``, best first (one page)."""
        where, params = self._match_filter(decisions, since, query, answer, source, date_filter=date_filter)
        sql = (
            "SELECT j.id, j.title, j.company, j.canonical_url, j.source,"  # noqa: S608
            f" {SOURCE_URL_SQL} AS source_url,"
            " j.first_seen_at, j.posted_at, m.score, m.decision, m.rule, m.ai_used, m.reasons, m.notes,"
            " u.status, d.resume_file, d.letter_file,"
            " json_extract(j.posting, '$.employer_posted_at') IS NOT NULL AS employer_dated"
            " FROM job_match m JOIN job j ON j.id = m.job_id"
            " LEFT JOIN job_user u ON u.job_id = j.id"
            " LEFT JOIN job_document d ON d.job_id = j.id"
            f" WHERE {where} ORDER BY"
            " CASE WHEN ? = 'found' THEN j.first_seen_at END DESC,"
            " CASE WHEN ? = 'newest' THEN coalesce(j.posted_at, j.first_seen_at) END DESC,"
            " CASE WHEN ? = 'company' THEN j.company END COLLATE NOCASE,"
            " m.score DESC, coalesce(j.posted_at, j.first_seen_at) DESC, j.id LIMIT ? OFFSET ?"
        )
        rows = self._conn.execute(
            sql, (source[:MAX_QUERY_CHARS], *params, sort, sort, sort, min(limit, MAX_ROWS), max(offset, 0))
        )
        return [
            MatchRow(
                r["id"],
                r["title"],
                r["company"],
                r["source_url"] or r["canonical_url"],
                int(r["score"]),
                r["decision"],
                r["status"],
                r["first_seen_at"],
                source if r["source_url"] else r["source"],
                r["posted_at"],
                bool(r["ai_used"]),
                tuple(json.loads(r["reasons"])),
                tuple(json.loads(r["notes"])),
                bool(r["employer_dated"]),
                r["rule"] == "salary_unverified",
                r["rule"] == "unread",
                bool(r["resume_file"]),
                bool(r["letter_file"]),
            )
            for r in rows
        ]

    def count_matches(  # noqa: PLR0913
        self,
        decisions: tuple[str, ...],
        since: datetime,
        query: str = "",
        answer: str = "any",
        source: str = "",
        *,
        date_filter: tuple[str, datetime] | None = None,
    ) -> int:
        """How many matches ``matches`` would page through."""
        where, params = self._match_filter(decisions, since, query, answer, source, date_filter=date_filter)
        sql = (
            "SELECT count(*) FROM job_match m JOIN job j ON j.id = m.job_id"  # noqa: S608
            f" LEFT JOIN job_user u ON u.job_id = j.id WHERE {where}"
        )
        return int(self._conn.execute(sql, params).fetchone()[0])

    def match_sources(self, since: datetime, *, include_filtered: bool = False) -> list[str]:
        """Sources of recent matches, or of all recent listings including filtered ones."""
        rows = self._conn.execute(
            "WITH recent AS (SELECT j.id, j.source FROM job j"  # noqa: S608
            f" WHERE {OPEN_RECENT_SQL}"
            " AND (? OR EXISTS (SELECT 1 FROM job_match m WHERE m.job_id = j.id"
            " AND m.decision IN ('alert', 'digest') AND (? IS NULL OR m.profile_version = ?))))"
            " SELECT source FROM recent UNION"
            " SELECT s.source FROM job_source s JOIN recent r ON r.id = s.job_id ORDER BY source",
            (to_iso(since), include_filtered, self._match_version, self._match_version),
        )
        return [str(r[0]) for r in rows if r[0]]

    def count_listings(self, since: datetime, source: str = "") -> int:
        """How many recent listings the source view can display."""
        where, params = self._listing_filter(since, source)
        sql = f"SELECT count(*) FROM job j WHERE {where}"  # noqa: S608
        return int(self._conn.execute(sql, params).fetchone()[0])

    def listings(
        self, since: datetime, source: str = "", limit: int = MAX_ROWS, *, offset: int = 0
    ) -> list[ListingRow]:
        """Recent listings, newest discoveries first, including jobs without a visible match."""
        where, params = self._listing_filter(since, source)
        sql = (
            "SELECT j.id, j.title, j.company, j.canonical_url, j.source,"  # noqa: S608
            f" {SOURCE_URL_SQL} AS source_url, j.posted_at, j.first_seen_at, m.decision, m.hidden_because"
            " FROM job j LEFT JOIN job_match m ON m.job_id = j.id"
            " AND (? IS NULL OR m.profile_version = ?)"
            f" WHERE {where} ORDER BY j.first_seen_at DESC, j.id LIMIT ? OFFSET ?"
        )
        rows = self._conn.execute(
            sql,
            (
                source[:MAX_QUERY_CHARS],
                self._match_version,
                self._match_version,
                *params,
                min(limit, MAX_ROWS),
                max(offset, 0),
            ),
        )
        return [
            ListingRow(
                r["id"], r["title"], r["company"], r["source_url"] or r["canonical_url"],
                source if r["source_url"] else r["source"], r["posted_at"], r["first_seen_at"],
                r["decision"], r["hidden_because"],
            )
            for r in rows
        ]  # fmt: skip

    @staticmethod
    def _listing_filter(since: datetime, source: str) -> tuple[str, list[str]]:
        params = [to_iso(since)]
        if source:
            key = source[:MAX_QUERY_CHARS]
            return OPEN_RECENT_SQL + SOURCE_FILTER_SQL, [*params, key, key]
        return OPEN_RECENT_SQL, params

    def applications(self, limit: int = MAX_ROWS, *, offset: int = 0) -> list[ApplicationRow]:
        """Applications, most recently changed first, each with the latest reply's kind (one page)."""
        rows = self._conn.execute(
            "SELECT a.job_id, j.title, j.company, j.canonical_url, a.status, a.site, a.updated_at, a.detail,"
            " a.submitted_at, (SELECT r.kind FROM reply r WHERE r.job_id = a.job_id"
            " ORDER BY r.received_at DESC LIMIT 1) AS kind, d.resume_file, d.letter_file"
            " FROM application a JOIN job j ON j.id = a.job_id"
            " LEFT JOIN job_document d ON d.job_id = a.job_id ORDER BY a.updated_at DESC LIMIT ? OFFSET ?",
            (min(limit, MAX_ROWS), max(offset, 0)),
        )
        return [
            ApplicationRow(
                r["job_id"],
                r["title"],
                r["company"],
                r["canonical_url"],
                r["status"],
                r["site"],
                r["updated_at"],
                r["submitted_at"],
                r["kind"],
                r["detail"] or "",
                bool(r["resume_file"]),
                bool(r["letter_file"]),
            )
            for r in rows
        ]

    def applications_for(self, job_ids: list[str]) -> list[ApplicationRow]:
        """These jobs' applications (the forms waiting for Submit, whatever page they fall on)."""
        if not job_ids:
            return []
        marks = ", ".join("?" * len(job_ids))
        rows = self._conn.execute(
            "SELECT a.job_id, j.title, j.company, j.canonical_url, a.status, a.site, a.updated_at,"  # noqa: S608
            " a.submitted_at, NULL AS kind, d.resume_file, d.letter_file FROM application a"
            " JOIN job j ON j.id = a.job_id LEFT JOIN job_document d ON d.job_id = a.job_id"
            f" WHERE a.job_id IN ({marks})",
            job_ids[:MAX_ROWS],
        )
        return [
            ApplicationRow(
                r["job_id"], r["title"], r["company"], r["canonical_url"], r["status"], r["site"],
                r["updated_at"], r["submitted_at"], None, "", bool(r["resume_file"]), bool(r["letter_file"]),
            )
            for r in rows
        ]  # fmt: skip

    def sources(self) -> list[SourceRow]:
        """Every source that was ever read or is queued to be read: failing ones first."""
        rows = self._conn.execute(
            "WITH checks AS (SELECT key, status, run_after FROM task WHERE type = 'source_check'"
            " AND status IN ('pending', 'running')),"
            " names AS (SELECT name FROM source_state UNION SELECT key FROM checks)"
            " SELECT n.name, s.last_ok_at, s.last_checked_at, s.last_error, c.status, c.run_after,"
            " coalesce(s.consecutive_failures, 0) AS failures FROM names n"
            " LEFT JOIN source_state s ON s.name = n.name LEFT JOIN checks c ON c.key = n.name"
            " ORDER BY failures DESC, n.name"
        )
        return [
            SourceRow(
                r["name"],
                r["last_ok_at"],
                r["last_checked_at"],
                int(r["failures"]),
                r["last_error"],
                r["run_after"] if r["status"] == "pending" else None,
                r["status"] == "running",
            )
            for r in rows
        ]

    def sites(self, since: datetime) -> list[SiteRow]:
        """Every site jobs were first found on, most jobs first, with how many were found since ``since``."""
        rows = self._conn.execute(
            "SELECT source, count(*) AS jobs, sum(first_seen_at >= ?) AS recent,"
            " count(DISTINCT lower(company)) AS companies, max(first_seen_at) AS last FROM job"
            " GROUP BY source ORDER BY jobs DESC, source",
            (to_iso(since),),
        )
        return [
            SiteRow(r["source"], int(r["jobs"]), int(r["recent"] or 0), int(r["companies"]), r["last"])
            for r in rows
        ]

    @staticmethod
    def _systems_filter(systems: list[str]) -> str:
        return "source IN (" + ", ".join("?" * len(systems)) + ")"  # only "?" marks: values are parameters

    def career_pages(
        self, systems: list[str], limit: int = MAX_ROWS, *, offset: int = 0
    ) -> list[CareerPageRow]:
        """Companies whose own career pages (on these hiring systems) had jobs, most jobs first (one page)."""
        if not systems:
            return []
        rows = self._conn.execute(
            "SELECT min(company) AS company, source, count(*) AS jobs, max(first_seen_at) AS last"  # noqa: S608
            f" FROM job WHERE {self._systems_filter(systems)} GROUP BY source, lower(company)"
            " ORDER BY jobs DESC, lower(company), source LIMIT ? OFFSET ?",
            (*systems, min(limit, MAX_ROWS), max(offset, 0)),
        )
        return [CareerPageRow(r["company"], r["source"], int(r["jobs"]), r["last"]) for r in rows]

    def count_career_pages(self, systems: list[str]) -> int:
        """How many company career pages ``career_pages`` would page through."""
        if not systems:
            return 0
        sql = (
            "SELECT count(*) FROM (SELECT 1 FROM job"  # noqa: S608
            f" WHERE {self._systems_filter(systems)} GROUP BY source, lower(company))"
        )
        return int(self._conn.execute(sql, systems).fetchone()[0])
