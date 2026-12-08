"""Storage for jobs: save with cross-board dedupe, read back as ``JobPosting``.

A job is "already known" when its canonical link was seen before, or when the same company + role was seen
recently in an overlapping country (the same job on LinkedIn, Naukri and the company's own board). Unlike
JobRadar, which merges a role across all locations, Sarthi keeps one role in different countries apart:
"Backend Engineer, Bengaluru" and "Backend Engineer, London" are different opportunities for a user.
"""

from __future__ import annotations

import sqlite3
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta

from sarthi.clock import Clock, from_iso, to_iso, utcnow
from sarthi.db.connection import transaction
from sarthi.jobs.dedupe import (
    board_listing_identity,
    job_id_for_url,
    norm,
    normalise_url,
    requisition_identity,
    role_key,
)
from sarthi.jobs.models import MIN_DESCRIPTION_DETAILS, JobPosting
from sarthi.jobs.normalize import snippet

FULL_TEXT_MAX_CHARS = 12_000
"""Full descriptions kept for the AI, compressed; longer ones are cut (benefits and legal text come last)."""
LISTING_OPEN_SQL = (
    "coalesce(json_extract(j.posting, '$.closed'), 0) = 0"
    " AND (json_extract(j.posting, '$.expires_at') IS NULL"
    " OR julianday(json_extract(j.posting, '$.expires_at')) > julianday('now'))"
)
REPOST_WINDOW = timedelta(days=30)
"""How long a company + role stays "the same job" when seen again on another board."""


@dataclass(frozen=True, slots=True)
class SaveResult:
    """Outcome of saving one posting."""

    job_id: str
    is_new: bool
    description_updated: bool = False
    publication_updated: bool = False


def _countries_column(codes: frozenset[str]) -> str:
    """Space-delimited codes so ``LIKE '% IN %'`` matches whole codes only."""
    return f" {' '.join(sorted(codes))} " if codes else ""


def _same_board_or_recent(
    c: sqlite3.Connection, row: sqlite3.Row, board_id: str | None, since: str | None
) -> bool:
    if board_id is None:
        return True
    known = board_listing_identity(row["canonical_url"]) or board_listing_identity(row["apply_url"] or "")
    prefix = board_id.partition(":")[0] + ":"
    if known and known.startswith(prefix):
        return known == board_id
    if prefix not in {"linkedin:", "shine:"}:
        # An aggregator may own the canonical URL while an employer page is already linked.
        existing = c.execute(
            "SELECT identity FROM job_identity WHERE job_id = ? AND identity >= ? AND identity < ? LIMIT 1",
            (row["job_id"], prefix, prefix[:-1] + ";"),
        ).fetchone()
        if existing is not None:
            return str(existing["identity"]) == board_id
    return since is None or row["publication"] >= since


class JobStore:
    """SQL for the ``job`` and ``job_source`` tables."""

    def __init__(self, conn: sqlite3.Connection, clock: Clock = utcnow) -> None:
        """Use ``conn`` for all reads and writes; ``clock`` sets first/last-seen times."""
        self._conn = conn
        self._clock = clock

    def save(
        self, posting: JobPosting, full_text: str = "", *, published_since: datetime | None = None
    ) -> SaveResult:
        """Store a posting, or attach it to the job it duplicates. ``is_new`` is True only for a new job.

        ``full_text`` is the complete description when ``posting`` holds only a snippet.
        """
        canonical = normalise_url(str(posting.url))
        if canonical is None:
            raise ValueError(f"job URL is not a usable http(s) link: {posting.url}")
        now = to_iso(self._clock())
        key = role_key(posting.company, posting.title)
        board_id = board_listing_identity(canonical) or board_listing_identity(str(posting.apply_url or ""))
        fresh_since = (
            to_iso(published_since)
            if board_id and published_since and posting.posted_at and posting.posted_at >= published_since
            else None
        )
        identities = tuple(
            dict.fromkeys(
                identity
                for url in (canonical, str(posting.apply_url or ""))
                if (identity := requisition_identity(url)) is not None
            )
        )

        with transaction(self._conn) as c:
            seen = c.execute(
                "SELECT s.job_id, s.first_seen_at, j.canonical_url,"
                " json_extract(j.posting, '$.apply_url') AS apply_url,"
                " coalesce(j.posted_at, j.first_seen_at) AS publication"
                " FROM job_source s JOIN job j ON j.id = s.job_id WHERE s.canonical_url = ?",
                (canonical,),
            ).fetchone()
            if seen is not None and (
                _same_board_or_recent(c, seen, board_id, fresh_since)
                or c.execute(
                    "SELECT 1 FROM application WHERE job_id = ? UNION ALL"
                    " SELECT 1 FROM job_user WHERE job_id = ?"
                    " AND status IN ('apply','applied','skipped','later')",
                    (seen["job_id"], seen["job_id"]),
                ).fetchone()
            ):
                self._touch(c, seen["job_id"], canonical, now)
                self._remember_identities(c, identities, seen["job_id"])
                return self._refresh_posting(
                    c, seen["job_id"], posting, full_text, same_url=seen["canonical_url"] == canonical
                )

            repost_of = self._find_identity(c, identities, posting)
            stale_identity = None
            if repost_of is not None and fresh_since is not None:
                owner = c.execute(
                    "SELECT id AS job_id, canonical_url, json_extract(posting, '$.apply_url') AS apply_url,"
                    " coalesce(posted_at, first_seen_at) AS publication FROM job WHERE id = ?",
                    (repost_of,),
                ).fetchone()
                exact_employer = owner is not None and any(
                    identity in identities and identity != board_id
                    for url in (owner["canonical_url"], owner["apply_url"] or "")
                    if (identity := requisition_identity(url))
                )
                if (
                    owner is not None
                    and not exact_employer
                    and not _same_board_or_recent(c, owner, board_id, fresh_since)
                ):
                    stale_identity, repost_of = repost_of, None
            if repost_of is None and key:
                repost_of = self._find_repost(
                    c, key, posting.country_codes, board_id=board_id, since=fresh_since
                )
            first_seen = str(seen["first_seen_at"]) if seen is not None else now
            if repost_of is not None:
                self._link_source(c, repost_of, posting.source, canonical, first_seen=first_seen, now=now)
                c.execute("UPDATE job SET last_seen_at = ? WHERE id = ?", (now, repost_of))
                self._repair_board_identity(c, board_id, stale_identity, repost_of)
                self._remember_identities(c, identities, repost_of)
                return self._refresh_posting(c, repost_of, posting, full_text)

            job_id = job_id_for_url(canonical)
            c.execute(
                "INSERT INTO job (id, role_key, canonical_url, source, title, company, country_codes,"
                " remote_type, posting, posted_at, first_seen_at, last_seen_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    key,
                    canonical,
                    posting.source,
                    posting.title,
                    posting.company,
                    _countries_column(posting.country_codes),
                    posting.remote_type.value,
                    posting.model_dump_json(),
                    to_iso(posting.posted_at) if posting.posted_at else None,
                    first_seen,
                    now,
                ),
            )
            self._link_source(c, job_id, posting.source, canonical, first_seen=first_seen, now=now)
            self._repair_board_identity(c, board_id, stale_identity, job_id)
            text = (full_text or posting.description)[:FULL_TEXT_MAX_CHARS]
            if text:
                c.execute(
                    "INSERT INTO job_text (job_id, text_zlib) VALUES (?, ?)",
                    (job_id, zlib.compress(text.encode("utf-8"))),
                )
            self._remember_identities(c, identities, job_id)
            return SaveResult(job_id, is_new=True)

    def _refresh_posting(
        self,
        c: sqlite3.Connection,
        job_id: str,
        posting: JobPosting,
        full_text: str,
        *,
        same_url: bool = False,
    ) -> SaveResult:
        published = posting.employer_posted_at
        identity = requisition_identity(str(posting.url)) if published is not None else None
        if not same_url and identity is None:
            return SaveResult(job_id, is_new=False)
        existing = self.get(job_id)
        if existing is None:
            return SaveResult(job_id, is_new=False)
        exact = same_url or (
            identity is not None
            and identity
            in {
                requisition_identity(str(existing.url)),
                requisition_identity(str(existing.apply_url or "")),
            }
        )
        syndicated = (
            published is not None
            and existing.posted_at is not None
            and abs(existing.posted_at - published) < timedelta(seconds=1)
            and role_key(existing.company, existing.title) == role_key(posting.company, posting.title)
        )
        if not (exact or syndicated):
            return SaveResult(job_id, is_new=False)
        description_updated = posting.description_complete and self._upgrade_description(
            c, job_id, full_text or posting.description
        )
        publication_updated = published is not None and published != existing.employer_posted_at
        if publication_updated and published is not None:
            stamp = to_iso(published)
            c.execute(
                "UPDATE job SET posted_at = ?, posting = json_set(posting, '$.posted_at', ?,"
                " '$.employer_posted_at', ?) WHERE id = ?",
                (stamp, stamp, stamp, job_id),
            )
        return SaveResult(
            job_id,
            is_new=False,
            description_updated=description_updated,
            publication_updated=publication_updated,
        )

    def _upgrade_description(self, c: sqlite3.Connection, job_id: str, text: str) -> bool:
        """Replace a preview on a confirmed repeat of the identical posting."""
        cut = text.strip()[:FULL_TEXT_MAX_CHARS]
        if len(cut) < MIN_DESCRIPTION_DETAILS:
            return False
        existing = self.get(job_id)
        if existing is None or (existing.description_complete and not existing.title_only):
            return False
        if len(cut) < len(self.full_text(job_id)):
            return False
        self._write_description(c, job_id, cut)
        return True

    @staticmethod
    def _write_description(c: sqlite3.Connection, job_id: str, text: str) -> None:
        c.execute(
            "UPDATE job SET posting = json_set(posting, '$.description_complete', json('true'),"
            " '$.description', ?) WHERE id = ?",
            (snippet(text)[0], job_id),
        )
        c.execute(
            "INSERT INTO job_text (job_id, text_zlib) VALUES (?, ?) "
            "ON CONFLICT (job_id) DO UPDATE SET text_zlib = excluded.text_zlib",
            (job_id, zlib.compress(text.encode("utf-8"))),
        )

    def get(self, job_id: str) -> JobPosting | None:
        """The stored posting, or None."""
        row = self._conn.execute("SELECT posting FROM job WHERE id = ?", (job_id,)).fetchone()
        return JobPosting.model_validate_json(row["posting"]) if row else None

    def ids_active_since(self, since: datetime) -> list[str]:
        """Ids of jobs seen (first time or again) at or after ``since``, most recently seen first."""
        rows = self._conn.execute(
            "SELECT j.id FROM job j LEFT JOIN job_match m ON m.job_id = j.id WHERE j.last_seen_at >= ?"
            " ORDER BY (m.decision IS 'alert') DESC, j.last_seen_at DESC, j.id",
            (to_iso(since),),
        )
        return [str(row["id"]) for row in rows]

    def ids_recent_since(self, since: datetime) -> list[str]:
        """Ids within the freshness window, putting previously strong matches and newer listings first."""
        rows = self._conn.execute(
            "SELECT j.id FROM job j LEFT JOIN job_match m ON m.job_id = j.id"  # noqa: S608 (fixed SQL fragment and bound values)
            f" WHERE {LISTING_OPEN_SQL} AND coalesce(j.posted_at, j.first_seen_at) >= ?"
            " ORDER BY (m.decision IS 'alert') DESC, (m.decision IS 'digest') DESC,"
            " coalesce(j.posted_at, j.first_seen_at) DESC, j.id",
            (to_iso(since),),
        )
        return [str(row["id"]) for row in rows]

    def unmatched_description_fetches(self, since: datetime, version: str) -> list[tuple[str, JobPosting]]:
        """Recent jobs whose descriptions are still queued and lack a match for this profile."""
        rows = self._conn.execute(
            "SELECT j.id, j.posting FROM task t JOIN job j ON j.id = t.key"  # noqa: S608
            " LEFT JOIN job_match m ON m.job_id = j.id"
            " WHERE t.type = 'fill_text' AND t.status IN ('pending', 'running')"
            " AND (m.profile_version IS NULL OR m.profile_version != ?)"
            f" AND {LISTING_OPEN_SQL} AND coalesce(j.posted_at, j.first_seen_at) >= ?"
            " ORDER BY j.first_seen_at DESC, j.id",
            (version, to_iso(since)),
        )
        return [(r["id"], JobPosting.model_validate_json(r["posting"])) for r in rows]

    def first_seen_at(self, job_id: str) -> datetime | None:
        """The saved discovery time of a listing whose publication date is unknown."""
        row = self._conn.execute("SELECT first_seen_at FROM job WHERE id = ?", (job_id,)).fetchone()
        return from_iso(row["first_seen_at"]) if row else None

    def is_recent(self, job_id: str, since: datetime) -> bool:
        """Whether the publication time, or discovery time if missing, is within the window."""
        return (
            self._conn.execute(
                f"SELECT 1 FROM job j WHERE id = ? AND {LISTING_OPEN_SQL}"  # noqa: S608
                " AND coalesce(posted_at, first_seen_at) >= ?",
                (job_id, to_iso(since)),
            ).fetchone()
            is not None
        )

    def role_key_of(self, job_id: str) -> str | None:
        """The job's company+role key (the same role posted twice shares it), or None."""
        row = self._conn.execute("SELECT role_key FROM job WHERE id = ?", (job_id,)).fetchone()
        return str(row["role_key"]) if row and row["role_key"] else None

    def full_text(self, job_id: str) -> str:
        """The complete description saved with the job ("" when none was saved)."""
        row = self._conn.execute("SELECT text_zlib FROM job_text WHERE job_id = ?", (job_id,)).fetchone()
        return zlib.decompress(row["text_zlib"]).decode("utf-8") if row else ""

    def set_apply_url(self, job_id: str, url: str) -> None:
        """Keep ``url`` as where the job is applied for (a redirect link resolved to the employer's page)."""
        if normalise_url(url) is None:  # a redirect to localhost or a private address is never followed
            raise ValueError(f"apply URL is not a usable http(s) link: {url}")
        posting = self.get(job_id)
        if posting is None:
            return
        # Validated again (not model_copy): the new link goes through the posting's own checks.
        updated = JobPosting.model_validate(posting.model_dump() | {"apply_url": url})
        with transaction(self._conn) as c:
            c.execute("UPDATE job SET posting = ? WHERE id = ?", (updated.model_dump_json(), job_id))

    def set_full_text(
        self,
        job_id: str,
        text: str,
        *,
        posted_at: datetime | None = None,
        employer_posted_at: datetime | None = None,
    ) -> None:
        """Save listing text and publication evidence, preferring the earliest confirmed employer date."""
        cut = text[:FULL_TEXT_MAX_CHARS]
        if not (cut or posted_at is not None or employer_posted_at is not None):
            return
        with transaction(self._conn) as c:
            if employer_posted_at is not None:
                stamp = to_iso(employer_posted_at)
                c.execute(
                    "UPDATE job SET posted_at = ?, posting = json_set(posting, '$.posted_at', ?, "
                    "'$.employer_posted_at', ?) WHERE id = ? AND "
                    "(json_extract(posting, '$.employer_posted_at') IS NULL OR "
                    "json_extract(posting, '$.employer_posted_at') > ?)",
                    (stamp, stamp, stamp, job_id, stamp),
                )
            elif posted_at is not None:
                stamp = to_iso(posted_at)
                c.execute(
                    "UPDATE job SET posted_at = ?, posting = json_set(posting, '$.posted_at', ?)"
                    " WHERE id = ? AND json_extract(posting, '$.employer_posted_at') IS NULL"
                    " AND (posted_at IS NULL OR posted_at > ?)",
                    (stamp, stamp, job_id, stamp),
                )
            if cut:
                self._write_description(c, job_id, cut)

    def record_availability(
        self, job_id: str, *, closed: bool = False, expires_at: datetime | None = None
    ) -> None:
        """Keep evidence that the application is closed or has an employer deadline."""
        if not closed and expires_at is None:
            return
        stamp = to_iso(expires_at) if expires_at is not None else None
        with transaction(self._conn) as c:
            c.execute(
                "UPDATE job SET posting = json_set(posting,"
                " '$.closed', json(CASE WHEN ? OR json_extract(posting, '$.closed')"
                " THEN 'true' ELSE 'false' END),"
                " '$.expires_at', coalesce(?, json_extract(posting, '$.expires_at'))) WHERE id = ?",
                (closed, stamp, job_id),
            )

    def sources(self, job_id: str) -> list[str]:
        """Canonical links this job was seen at, first sighting first."""
        rows = self._conn.execute(
            "SELECT canonical_url FROM job_source WHERE job_id = ? ORDER BY first_seen_at, canonical_url",
            (job_id,),
        )
        return [row["canonical_url"] for row in rows]

    def count(self) -> int:
        """Number of distinct jobs stored."""
        return int(self._conn.execute("SELECT count(*) FROM job").fetchone()[0])

    @staticmethod
    def _link_source(  # noqa: PLR0913 (preserves separate discovery and last-seen times)
        c: sqlite3.Connection, job_id: str, source: str, canonical: str, *, first_seen: str, now: str
    ) -> None:
        c.execute(
            "INSERT INTO job_source (job_id, source, canonical_url, first_seen_at, last_seen_at)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT(canonical_url) DO UPDATE SET"
            " job_id = excluded.job_id, last_seen_at = excluded.last_seen_at",
            (job_id, source, canonical, first_seen, now),
        )

    @staticmethod
    def _repair_board_identity(
        c: sqlite3.Connection, board_id: str | None, stale_job: str | None, current_job: str
    ) -> None:
        if board_id is not None and stale_job is not None:
            c.execute(
                "UPDATE job_identity SET job_id = ? WHERE identity = ? AND job_id = ?",
                (current_job, board_id, stale_job),
            )

    def _touch(self, c: sqlite3.Connection, job_id: str, canonical: str, now: str) -> None:
        c.execute("UPDATE job_source SET last_seen_at = ? WHERE canonical_url = ?", (now, canonical))
        c.execute("UPDATE job SET last_seen_at = ? WHERE id = ?", (now, job_id))

    @staticmethod
    def _remember_identities(c: sqlite3.Connection, identities: tuple[str, ...], job_id: str) -> None:
        c.executemany(
            "INSERT OR IGNORE INTO job_identity(identity, job_id) VALUES (?, ?)",
            ((identity, job_id) for identity in identities),
        )

    @staticmethod
    def _find_identity(c: sqlite3.Connection, identities: tuple[str, ...], posting: JobPosting) -> str | None:
        for identity in identities:
            row = c.execute("SELECT job_id FROM job_identity WHERE identity = ?", (identity,)).fetchone()
            if row is not None:
                return str(row["job_id"])
        if posting.source_job_id is None:
            return None
        matches = c.execute(
            "SELECT id, company FROM job WHERE source = ? AND json_extract(posting, '$.source_job_id') = ?"
            " ORDER BY first_seen_at, id",
            (posting.source, posting.source_job_id),
        )
        company = norm(posting.company)
        return next((str(row["id"]) for row in matches if company and norm(row["company"]) == company), None)

    def _find_repost(
        self,
        c: sqlite3.Connection,
        key: str,
        countries: frozenset[str],
        *,
        board_id: str | None,
        since: str | None,
    ) -> str | None:
        """Find a recent repost with overlapping countries and no conflicting board identity."""
        window = to_iso(self._clock() - REPOST_WINDOW)
        rows = c.execute(
            "SELECT id AS job_id, country_codes, canonical_url,"
            " json_extract(posting, '$.apply_url') AS apply_url,"
            " coalesce(posted_at, first_seen_at) AS publication"
            " FROM job WHERE role_key = ? AND first_seen_at >= ? ORDER BY first_seen_at",
            (key, window),
        )
        for row in rows:
            if not _same_board_or_recent(c, row, board_id, since):
                continue
            stored = frozenset(row["country_codes"].split())
            if not stored or not countries or stored & countries:
                return str(row["job_id"])
        return None
