"""Search and rank public LinkedIn hiring posts via a web index."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from sarthi.jobs.requirements import min_years_required
from sarthi.jobs.title import title_words
from sarthi.profile.hiring_posts import WINDOW_DAYS, HiringPost, PostSearch, post_identity
from sarthi.profile.models import Profile
from sarthi.queue.tasks import PermanentError, RetryableError
from sarthi.sources import web

BING = "https://www.bing.com/search"
MAX_RESULTS = 25
_HIRING = re.compile(r"\b(?:hiring|vacan\w+|job openings?|apply now|join our team|recruiting)\b", re.I)
_EARLY = re.compile(r"\b(?:freshers?|junior|entry[- ]level|new grads?|early career)\b", re.I)
_GENERIC = {"engineer", "analyst", "developer", "associate", "junior", "senior", "lead", "staff"}


def _analyse(url: str, title: str, excerpt: str, profile: Profile, now: datetime) -> HiringPost | None:
    identity = post_identity(url)
    if identity is None:
        return None
    key, canonical, stamp = identity
    if not now - timedelta(days=WINDOW_DAYS) <= stamp <= now:
        return None
    text = f"{title} {excerpt}"
    if not _HIRING.search(text):
        return None
    words = set(title_words(text))
    roles = profile.preferences.roles
    focuses = [r for r in roles if (terms := set(title_words(r)) - _GENERIC) and terms <= words]
    if not focuses:
        return None
    signals = [f"Mentions {focuses[0]}"]
    experience = min_years_required(text)
    years = profile.preferences.years_experience
    priority = 2
    if experience is not None:
        signals.append(f"Snippet mentions {experience:g}+ years")
        if years is not None and experience > years:
            priority -= 2
    elif _EARLY.search(text):
        priority += 1
        signals.append("Early-career wording")
    else:
        signals.append("Experience unclear from snippet")
    return HiringPost(key, canonical, title, excerpt, stamp, tuple(signals), priority)


async def search_posts(
    profile: Profile, now: datetime, options: list[PostSearch]
) -> tuple[list[HiringPost], int]:
    """Read at most four public RSS searches and deduplicate by LinkedIn's post ID."""
    async with web.client() as http:
        http.timeout = 8

        async def lookup(query: PostSearch) -> list[HiringPost] | None:
            try:
                response = await web.fetch(http, "LinkedIn hiring posts", BING, q=query.indexed, format="rss")
                channel = ElementTree.fromstring(response.content).find("channel")
            except (RetryableError, PermanentError, ElementTree.ParseError, DefusedXmlException):
                return None
            if channel is None:
                return None
            matches = []
            for item in channel.findall("item"):
                title = web.plain_text(item.findtext("title"), 240)
                excerpt = web.plain_text(item.findtext("description"), 500)
                post = _analyse(item.findtext("link") or "", title, excerpt, profile, now)
                if post is not None:
                    matches.append(post)
            return matches

        batches = await asyncio.gather(*(lookup(query) for query in options[:4]))
    posts: dict[str, HiringPost] = {}
    for batch in batches:
        for post in batch or ():
            earlier = posts.get(post.key)
            if earlier is None or (post.priority, len(post.excerpt)) > (
                earlier.priority,
                len(earlier.excerpt),
            ):
                posts[post.key] = post
    ordered = sorted(posts.values(), key=lambda post: (post.priority, post.posted_at), reverse=True)
    return ordered[:MAX_RESULTS], sum(batch is None for batch in batches)
