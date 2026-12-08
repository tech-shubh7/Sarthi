"""Profile-based LinkedIn post searches and local review records."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlencode, urlsplit

from sarthi.jobs import countries
from sarthi.profile.models import Profile

LINKEDIN = "https://www.linkedin.com/search/results/content/"
WINDOW_DAYS = 7
REVIEWED_POSTS_KEY = "linkedin.reviewed_posts"
_POST = re.compile(r"^/posts/[^/]+-(?:activity|share)-(\d{18,20})(?:-[\w-]+)?/?$")
_FEED_POST = re.compile(r"^/feed/update/urn:li:(?:activity|share):(\d{18,20})/?$")
NATIVE_POSTS_KEY = "linkedin.native_posts"


@dataclass(frozen=True, slots=True)
class PostSearch:
    """A bounded job-title search in the public index and on LinkedIn."""

    role: str
    indexed: str
    native: str


@dataclass(frozen=True, slots=True)
class HiringPost:
    """An indexed post and the signals found in its visible snippet."""

    key: str
    url: str
    title: str
    excerpt: str
    posted_at: datetime
    signals: tuple[str, ...]
    priority: int


def searches(profile: Profile | None) -> list[PostSearch]:
    """Use only role titles, broad countries and a generic experience phrase."""
    if profile is None:
        return []
    prefs = profile.preferences
    locations = " OR ".join(f'"{countries.name(code)}"' for code in sorted(prefs.work_countries)[:2])
    early = prefs.years_experience is not None and prefs.years_experience <= 2  # noqa: PLR2004
    experience = ' (fresher OR junior OR "0-2 years" OR "new grad")' if early else ""
    place = f" ({locations})" if locations else ""
    result: list[PostSearch] = []
    for raw in prefs.roles[:5]:
        role = " ".join(re.findall(r"[\w.+#-]+", raw[:80]))
        if not role or any(search.role.casefold() == role.casefold() for search in result):
            continue
        terms = f'"{role}" (hiring OR "join our team" OR "job opening"){experience}{place}'
        native = LINKEDIN + "?" + urlencode({"keywords": terms, "datePosted": '["past-week"]'})
        result.append(PostSearch(role, f"site:linkedin.com/posts {terms}", native))
    return result


def post_identity(url: str) -> tuple[str, str, datetime] | None:
    """Return a canonical LinkedIn post link, ID and publication time."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.scheme != "https" or not (host == "linkedin.com" or host.endswith(".linkedin.com")):
            return None
        match = _POST.fullmatch(parts.path) or _FEED_POST.fullmatch(parts.path)
        if match:
            stamp = datetime.fromtimestamp((int(match[1]) >> 22) / 1000, tz=UTC)
            return match[1], "https://www.linkedin.com" + parts.path.rstrip("/"), stamp
    except (ValueError, OverflowError, OSError):
        return None
    return None


def reviewed_posts(value: str | None) -> list[HiringPost]:
    """Read locally reviewed links without relying on the public index."""
    try:
        rows = json.loads(value or "[]")
    except ValueError:
        return []
    if not isinstance(rows, list):
        return []
    posts: dict[str, HiringPost] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        url, title, excerpt, status = (row.get(k) for k in ("url", "title", "excerpt", "status"))
        if not isinstance(url, str) or not isinstance(title, str) or not isinstance(excerpt, str):
            continue
        if (identity := post_identity(url)) is not None:
            key, canonical, posted_at = identity
            signals = (status,) if isinstance(status, str) and status else ()
            posts[key] = HiringPost(key, canonical, title, excerpt, posted_at, signals, 0)
    return sorted(posts.values(), key=lambda post: post.posted_at, reverse=True)
