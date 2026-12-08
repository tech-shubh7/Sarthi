"""Read LinkedIn's normal signed-in Posts interface without using its internal APIs."""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.async_api import Error as BrowserError

from sarthi.jobs import countries as country_names
from sarthi.jobs.geo import location_codes
from sarthi.jobs.models import says_anywhere
from sarthi.jobs.pay import comparable_pay, disclosed_pay
from sarthi.jobs.requirements import min_years_required
from sarthi.profile.hiring_posts import LINKEDIN, post_identity, reviewed_posts, searches
from sarthi.sources.linkedin_posts import _analyse

if TYPE_CHECKING:
    from playwright.async_api import Locator, Page

    from sarthi.profile.models import Profile

_MENU = re.compile(r"^Open control menu for post by ", re.I)
_MORE = re.compile(r"^(?:more|see more|see more of this post)$", re.I)
_JOB = re.compile(r"^/jobs/view/(?:[^/]+-)?(\d+)/?$")
_CLOSED = re.compile(
    r"\b(?:no longer accepting applications|not currently accepting applications|"
    r"applications (?:are )?closed|position (?:has been |is )?filled"
    r"|(?:role|position|job) (?:is )?(?:now )?closed)\b",
    re.I,
)
_ACCOUNT_WALL = re.compile(r"/(?:checkpoint|authwall|login|uas/login)(?:/|$)", re.I)
_HIRING = re.compile(
    r"\b(?:we.{0,5}hiring|we are hiring|is hiring|opening for|looking to hire|apply now)\b", re.I
)
_JOB_SEEKER = re.compile(r"\b(?:i am|i['\u2019]m) (?:actively )?(?:looking for|seeking|open to)\b", re.I)
_EARLY_RANGE = re.compile(
    r"\b(?:experience\s*[:\u2013-]\s*)?(\d{1,2})\s*(?:[\u2013\u2014-]|to)\s*(\d{1,2})\s*(?:years?|yrs?)\b",
    re.I,
)
_FRESHER_RANGE = re.compile(r"\bfreshers?\s*(?:to|[-\u2013\u2014])\s*(\d{1,2})\s*(?:years?|yrs?)\b", re.I)
_PROGRAM = re.compile(r"\b(?:internship|intern\b|apprentice)\b", re.I)
_APPLY = re.compile(r"^(?:easy apply|apply|apply now)\b", re.I)
_BUDGET = 12
_HTTP_ERROR = 400


@dataclass(frozen=True, slots=True)
class PostResult:
    """A hiring lead and the evidence available on the application page."""

    url: str
    title: str
    excerpt: str
    status: str
    requisition: str = ""


class NativeSearchError(RuntimeError):
    """LinkedIn did not expose usable signed-in search results."""


def _linkedin_host(url: str) -> bool:
    p = urlsplit(url)
    return p.scheme == "https" and p.hostname in {"www.linkedin.com", "linkedin.com"}


def _job_url(links: list[str]) -> str | None:
    ids = {m[1] for u in links if _linkedin_host(u) and (m := _JOB.fullmatch(urlsplit(u).path))}
    return f"https://www.linkedin.com/jobs/view/{ids.pop()}/" if len(ids) == 1 else None


def _experience_ok(text: str, years: float | None) -> bool:
    """Require an explicit experience signal before presenting a role as eligible."""
    if years is None:
        return False
    minimum = min_years_required(text)
    if minimum is not None and years < minimum:
        return False
    if match := _EARLY_RANGE.search(text):
        return int(match[1]) <= years <= int(match[2])
    if match := _FRESHER_RANGE.search(text):
        return years <= int(match[1])
    return minimum is not None or (years == 0 and "fresher" in text.casefold())


def _below_salary_floor(text: str, profile: Profile) -> bool:
    floor = profile.preferences.min_salary
    if floor is None or floor.minimum is None:
        return False
    clean = re.sub(r"(?im)^[^\w\n]*(?=(?:salary|pay|compensation|ctc)\b)", "", text)
    offer = disclosed_pay(clean)
    if offer is None or offer.maximum is None:
        return False
    ceiling = comparable_pay(offer.maximum, offer, floor)
    return ceiling is not None and ceiling < floor.minimum


def _search_urls(profile: Profile) -> list[str]:
    options = searches(profile)
    places = " OR ".join(country_names.name(code) for code in sorted(profile.preferences.work_countries)[:2])
    age = profile.preferences.years_experience
    experience = ' (freshers OR "0-2 years" OR junior)' if age is not None and age <= 2 else ""  # noqa: PLR2004
    replacements = {
        "backend engineer": "backend developer",
        "node.js engineer": "Node.js developer",
        "associate software developer": "software developer",
        "backend ai engineer": "Python developer",
    }
    values = list(dict.fromkeys(replacements.get(option.role.casefold(), option.role) for option in options))
    if any(skill.casefold() == "python" for skill in profile.skills):
        values = list(dict.fromkeys(["Python developer", *values]))
    queries = [f'"{role}" "hiring" "0-2 years"' for role in values[:2]] if experience else []
    queries.extend(f'"{role}"{experience} hiring {places}'.strip() for role in values[:3])
    return [
        LINKEDIN + "?" + urlencode({"keywords": terms, "datePosted": '["past-week"]'})
        for terms in queries[:3]
    ]


async def _card_text(button: Locator) -> tuple[str, list[str]]:
    card = button.locator(
        "xpath=ancestor::*[count(.//button[starts-with(@aria-label,'Open control menu for post by ')])=1"
        " and .//button[@aria-label='Comment']][1]"
    )
    if not await card.count():
        card = button.locator("xpath=ancestor::article[1]")
    if not await card.count():
        return "", []
    more = card.get_by_role("button", name=_MORE).first
    if await more.is_visible():
        await more.click(timeout=1500)
    links = await card.get_by_role("link").evaluate_all("(elements) => elements.map(a => a.href || '')")
    text = unicodedata.normalize("NFKC", await card.inner_text(timeout=2500))
    return text, links


async def _post_link(page: Page, button: Locator) -> str | None:
    """Read the visible View post link LinkedIn provides when asked to copy a post."""
    await button.click(timeout=2500)
    await page.get_by_text("Copy link to post", exact=True).click(timeout=2500)
    link = page.get_by_role("link", name="View post", exact=True).last
    await link.wait_for(timeout=4000)
    raw = await link.get_attribute("href", timeout=2500) or ""
    if post_identity(raw):
        return raw
    if not _linkedin_host(raw) or urlsplit(raw).path != "/safety/go/":
        return None
    url = parse_qs(urlsplit(raw).query).get("url", [""])[0]
    p = urlsplit(url)
    return url if p.scheme == "https" and p.hostname == "lnkd.in" and p.path.startswith("/p/") else None


async def _application_status(verification: Page, url: str) -> str | None:
    response = await verification.goto(url, wait_until="domcontentloaded", timeout=7000)
    if response is None or response.status >= _HTTP_ERROR or not _linkedin_host(verification.url):
        return None
    if _ACCOUNT_WALL.search(urlsplit(verification.url).path):
        return None
    main = verification.get_by_role("main").first
    if not await main.count():
        return None
    if _CLOSED.search((await main.inner_text(timeout=3500))[:9000]):
        return "closed"
    buttons = main.get_by_role("button", name=_APPLY).or_(main.get_by_role("link", name=_APPLY))
    for link in await buttons.all():
        if await link.is_visible() and await link.is_enabled():
            return "open"
    return None


async def _consider(  # noqa: PLR0911 (reject different kinds of mismatched posts early)
    page: Page, verification: Page, button: Locator, profile: Profile, now: datetime
) -> PostResult | None:
    text, links = await _card_text(button)
    if not text or _CLOSED.search(text) or _JOB_SEEKER.search(text) or not _HIRING.search(text):
        return None
    first_hiring_line = next((line for line in text.splitlines() if _HIRING.search(line)), "")
    if _PROGRAM.search(first_hiring_line) and not any(
        kind.value == "internship" for kind in profile.preferences.employment_types
    ):
        return None
    if not _experience_ok(text, profile.preferences.years_experience) or _below_salary_floor(text, profile):
        return None
    countries = location_codes(text)
    if profile.preferences.work_countries.isdisjoint(countries) and not (
        "remote" in text.casefold()
        and any(says_anywhere(line) for line in text.splitlines() if "remote" in line.lower())
    ):
        return None
    url = await _post_link(page, button)
    if url is None:
        return None
    if not post_identity(url):
        response = await verification.goto(url, wait_until="domcontentloaded", timeout=7000)
        if response is None or response.status >= _HTTP_ERROR:
            return None
        url = verification.url
    post = _analyse(url, "", text, profile, now)
    if post is None:
        return None
    requisition = _job_url(links)
    state = await _application_status(verification, requisition) if requisition else None
    if state == "closed":
        return None
    status = (
        "LinkedIn job page accepts applications"
        if state == "open"
        else ("Hiring post invites applicants · Vacancy has no verified application status")
    )
    headline = first_hiring_line or "LinkedIn hiring post"
    excerpt = text.partition(first_hiring_line)[2].strip() if first_hiring_line else text
    return PostResult(post.url, headline[:200], excerpt[:1400], status, requisition or "")


async def _load_more(page: Page, buttons: Locator) -> None:
    for _ in range(2):
        count = await buttons.count()
        if count >= _BUDGET:
            break
        await buttons.last.scroll_into_view_if_needed(timeout=3000)
        await page.mouse.wheel(0, 1100)
        try:
            await buttons.nth(count).wait_for(timeout=2200)
        except BrowserError:
            break


async def _scan_query(  # noqa: PLR0913 (explicit browser and search inputs)
    page: Page,
    verification: Page,
    profile: Profile,
    now: datetime,
    url: str,
    *,
    results: list[PostResult],
) -> None:
    response = await page.goto(url, wait_until="domcontentloaded", timeout=9000)
    if response is None or response.status in {403, 429, 999}:
        raise NativeSearchError("LinkedIn restricted this search. Open LinkedIn and check the session.")
    if _ACCOUNT_WALL.search(urlsplit(page.url).path) or not _linkedin_host(page.url):
        raise NativeSearchError("Sign in through Sarthi's LinkedIn login before searching posts.")
    buttons = page.get_by_role("button", name=_MENU)
    try:
        await buttons.first.wait_for(timeout=4500)
    except BrowserError:
        if _ACCOUNT_WALL.search(urlsplit(page.url).path):
            raise NativeSearchError(
                "Sign in through Sarthi's LinkedIn login before searching posts."
            ) from None
        return
    first = min(await buttons.count(), _BUDGET)
    for start in (0, first):
        if start:
            with suppress(BrowserError):
                await _load_more(page, buttons)
        end = min(await buttons.count(), _BUDGET)
        for i in range(start, end if start else first):
            try:
                post = await _consider(page, verification, buttons.nth(i), profile, now)
            except BrowserError:
                continue
            if post is not None:
                results.append(post)


def dedupe_native(posts: list[PostResult]) -> list[PostResult]:
    """Prefer checked requisitions and suppress identical reposts."""
    results: list[PostResult] = []
    seen: set[str] = set()
    for post in sorted(posts, key=lambda row: not row.requisition):
        identity = post_identity(post.url)
        if identity is None:
            continue
        signature = re.sub(r"\W+", "", post.excerpt.casefold())[:600]
        keys = {identity[0], *filter(None, (post.requisition, signature))}
        if not keys & seen:
            results.append(post)
        seen.update(keys)
    return results


async def native_posts(page: Page, verification: Page, profile: Profile, now: datetime) -> list[PostResult]:
    """Search visible posts and retain completed results if a query takes too long."""
    posts: list[PostResult] = []
    for url in _search_urls(profile):
        try:
            async with asyncio.timeout(15):
                await _scan_query(page, verification, profile, now, url, results=posts)
        except (BrowserError, TimeoutError):
            continue
        except NativeSearchError:
            if not posts:
                raise
            break
    return dedupe_native(posts)


def stored_rows(value: str | None, results: list[PostResult]) -> str:
    """Store a deduplicated snapshot of this native search."""
    reviewed = {post.key for post in reviewed_posts(value)}
    return json.dumps(
        [
            {"url": post.url, "title": post.title, "excerpt": post.excerpt, "status": post.status}
            for post in results
            if (identity := post_identity(post.url)) and identity[0] not in reviewed
        ]
    )
