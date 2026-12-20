"""Filling an application form and submitting it only with the user's approval of that exact fill.

``fill`` opens the form, fills every field it has an answer for (files first: some forms read the resume and
prefill fields), takes a screenshot and returns a one-time code. ``submit`` works only with that code, on the
same open page, at the same address, with no required field left blank; it never solves a CAPTCHA (a challenge
goes to the user) and only reports "submitted" when the hiring system's own success page is seen.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, cast
from urllib.parse import parse_qs, urljoin, urlparse
from weakref import WeakValueDictionary

from playwright.async_api import Browser, BrowserContext, Page, Playwright, Request, Route, async_playwright
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Response as PlaywrightResponse

from sarthi.apply import adapters, keeper, linkedin, naukri
from sarthi.apply.adapters import Adapter, FillError, PostingClosedError

if TYPE_CHECKING:
    from playwright._impl._api_structures import SetCookieParam
from sarthi.apply.agent import SIGN_IN_TO_APPLY, ApplicationBrowser, Walked
from sarthi.jobs.forms import FormContext, FormField, resume_field, suggest
from sarthi.jobs.net import is_public_url

log = logging.getLogger(__name__)

UrlCheck = Callable[[str], Awaitable[bool]]


INTERRUPTED = "a browser window was opened for you during this fill: it is filled again in a minute"
CLOSED_UNDER_FILL = "the browser closed during this fill: it is filled again in a minute"
CLOSED_RETRIES = 2
_BROWSER_GONE = "Target page, context or browser has been closed"


class EnginePausedError(Exception):
    """The browser profile is lent to a visible window (a login, a form finished by hand): try later."""


CLOSED_TEXT = adapters.CLOSED_TEXT
UNKNOWN = "unknown"  # Submit was pressed, no answer seen: perhaps sent
_GONE = frozenset({404, 410})


def _gone(response: PlaywrightResponse | None, url: str) -> None:
    """Raise ``PostingClosedError`` when the job's own address answers 404 or 410 (the posting is gone)."""
    if response is not None and response.status in _GONE:
        raise PostingClosedError(
            f"the posting is closed ({adapters.host_of(url) or 'the site'} answered {response.status}: "
            "the page no longer exists)"
        )


PAGE_IDLE_S = 30 * 60  # a filled form waits this long for Submit; then it must be filled again
MAX_OPEN_PREVIEWS = 6
SUBMIT_WAIT_S = 20.0
HAND_WAIT_S = 600.0  # finishing a form by hand (a CAPTCHA, then Submit): ten minutes
NAV_TIMEOUT_MS = 45_000
SETTLE_TIMEOUT_MS = 10_000
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 6


def new_code() -> str:
    """A short one-time approval code (no look-alike characters)."""
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


@dataclass
class FillResult:
    """What the fill did."""

    adapter: str
    filled: list[tuple[str, str]] = field(default_factory=list)  # (label, value shown to the user)
    blanks: list[FormField] = field(default_factory=list)  # required, no answer: the user must answer
    failed: list[tuple[str, str]] = field(
        default_factory=list
    )  # (label, why) required but could not be entered
    captcha: bool = False
    screenshot: Path | None = None
    code: str = ""
    resume_attached: bool = False


@dataclass
class SubmitResult:
    """How a submission ended: submitted, needs_human, failed or verification_failed."""

    outcome: str
    detail: str
    screenshot: Path | None = None


@dataclass
class _Open:
    page: Page
    adapter: Adapter
    code: str = ""
    url: str = ""
    blanks: int = 0
    touched: float = field(default_factory=time.monotonic)


class ResumeRoute(StrEnum):
    """What the job's application page explicitly exposes before filling it."""

    UPLOAD = "upload"
    SAVED = "saved"
    UNKNOWN = "unknown"


_SAVED_APPLICATION = re.compile(
    r"\b(?:apply with (?:your|my) (?:[\w-]+ )?profile|"
    r"(?:use|apply with) (?:your|my|the) (?:saved|indeed|existing) (?:resume|résumé|cv)|"
    r"use a file already uploaded to your profile|"
    r"(?:your|the) (?:current|default|saved) (?:resume|résumé|cv) will be (?:used|sent|shared))\b",
    re.IGNORECASE,
)
RESUME_RENDER_WAIT_S = 4
_COMPANY_LINK = (
    'a[href]:text-matches("apply on (?:the )?company (?:site|website)", "i"), '
    'a[href][aria-label*="company website" i], a#company-site-button[href]'
)


_DHL_JOB_ID = re.compile(r"/job/DPDHGLOBALAV(\d+)ENGLOBALEXTERNAL(?:/|$)")
_DHL_APPLY = re.compile(r'"imApplyUrl"\s*:\s*"([^"]+)"')
_AVATURE_UPLOAD = '#methodButton--file[data-registermethod="file"]'
_YC_JOB_APPLY = 'a[href^="https://account.ycombinator.com/authenticate?"]:text-matches("Apply to role", "i")'


def _check_resume_response(response: PlaywrightResponse | None, url: str) -> None:
    _gone(response, url)
    if response is None:
        return
    if response.status == 429:  # noqa: PLR2004
        raise FillError(f"{adapters.host_of(url)} rate limited this request (HTTP 429).")
    if response.status == 403:  # noqa: PLR2004
        raise FillError(adapters.blocked_reason(url))


def dhl_apply_link(url: str, html: str) -> str | None:
    """Find DHL's embedded first-party application URL for the current requisition."""
    if adapters.host_of(url) != "careers.dhl.com" or not (job := _DHL_JOB_ID.search(urlparse(url).path)):
        return None
    for found in _DHL_APPLY.finditer(html):
        link = found[1]
        target = urlparse(link)
        if (
            target.scheme == "https"
            and target.netloc == "dpdhlgroup.avature.net"
            and target.path.endswith("/jobs/ApplicationMethods")
            and parse_qs(target.query).get("jobId") == [job[1]]
        ):
            return link
    return None


async def _open_avature_resume_picker(page: Page) -> bool:
    """Open the verified upload dialog. This control never submits an application."""
    if adapters.host_of(page.url) == "dpdhlgroup.avature.net":
        control = page.locator(_AVATURE_UPLOAD).first
        if await control.is_visible():
            await control.click(timeout=SETTLE_TIMEOUT_MS)
            await page.locator('input[type="file"]:visible').first.wait_for(timeout=SETTLE_TIMEOUT_MS)
            return True
    return False


def resume_route(fields: list[FormField], text: str) -> ResumeRoute:
    """Classify from an explicit upload input or a visible statement about saved application data."""
    uploads = [field for field in fields if resume_field(field)]
    if _SAVED_APPLICATION.search(text) and not any(field.required for field in uploads):
        return ResumeRoute.SAVED
    return ResumeRoute.UPLOAD if uploads else ResumeRoute.UNKNOWN


class ApplyEngine:
    """One browser retaining a bounded number of pages between fill and submit."""

    def __init__(  # noqa: PLR0913  (explicit dependencies)
        self,
        shots_dir: Path,
        *,
        profile_dir: Path | None = None,
        headless: bool = True,
        browser: ApplicationBrowser | None = None,
        env: dict[str, str] | None = None,
        url_check: UrlCheck | None = is_public_url,
    ) -> None:
        """Screenshots go to ``shots_dir``; ``profile_dir`` keeps the user's site logins between runs.

        ``browser`` walks the sites no adapter knows (and boards with a saved login); None: they are handed
        over. ``env`` shows a visible browser on another screen (the virtual one of ``sarthi.apply.screen``).
        ``url_check``: every address the browser opens or loads (frames and tabs included; the job link's
        redirects are checked after the fact) must pass it. Job links come from public sources, so by
        default only public internet hosts (no requests into the user's own network).
        None turns the guard off: tests only (forms from files and localhost).
        """
        self.shots_dir = shots_dir
        self.browser = browser
        self.profile_dir = profile_dir
        self.headless = headless
        self.env = env
        self.url_check = url_check
        self._public: dict[str, bool] = {}
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._open: dict[str, _Open] = {}
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._busy = 0  # fills and submits under way
        self._submitting = 0  # submits under way (a visible window waits for these, never for fills)
        self._generation = 0  # one more each time a visible window takes the browser: older fills are void
        self._held = 0  # visible windows holding the browser profile
        self._closed_retries: dict[str, int] = {}  # fills of a job cut off by a closed browser, by job
        self._idle = asyncio.Condition()

    def _lock(self, job_id: str) -> asyncio.Lock:
        return self._locks.setdefault(job_id, asyncio.Lock())

    def _page_in_use(self, job_id: str) -> bool:
        lock = self._locks.get(job_id)
        return lock is not None and lock.locked()

    @contextlib.asynccontextmanager
    async def _in_use(self, *, submitting: bool = False) -> AsyncIterator[None]:
        """A fill or submit; ``EnginePausedError`` while a visible window holds the profile."""
        if self._held:
            raise EnginePausedError("a browser window is open for you: the application waits for it")
        self._busy += 1
        self._submitting += submitting
        try:
            yield
        finally:
            if submitting and self._context is not None:
                await keep_sessions(self._context)  # a power cut or a killed Sarthi skips aclose()
            self._busy -= 1
            self._submitting -= submitting
            async with self._idle:
                self._idle.notify_all()

    @contextlib.asynccontextmanager
    async def _interruptible(self, job_id: str = "") -> AsyncIterator[None]:
        """A fill that a visible window may cut short: it ends as ``EnginePausedError`` (filled again later).

        Whatever the cut-off fill raised or returned (a closed page, fields it could not enter) says nothing
        about the form, so it never becomes a hand-over to the user.
        """
        generation = self._generation
        try:
            yield
        except EnginePausedError:
            raise
        except Exception as error:
            if self._generation != generation:
                raise EnginePausedError(INTERRUPTED) from error
            if _BROWSER_GONE in str(error) and self._closed_retries.get(job_id, 0) < CLOSED_RETRIES:
                # The browser (or this tab) went away under the fill: that says nothing about the form, so the
                # job is filled again, not handed to the user (2026-11-28). Twice at most: a site that closes
                # its own tab every time still reaches the user.
                self._closed_retries[job_id] = self._closed_retries.get(job_id, 0) + 1
                raise EnginePausedError(CLOSED_UNDER_FILL) from error
            raise
        if self._generation != generation:
            raise EnginePausedError(INTERRUPTED)

    @property
    def busy(self) -> bool:
        """True while a fill or a submit is under way."""
        return self._busy > 0

    @contextlib.asynccontextmanager
    async def paused(self) -> AsyncIterator[None]:
        """Lend the browser profile to a visible window at once: new fills wait, running fills are cut short.

        A fill may take minutes, and the user who clicked "Log in" should not wait for it: it is voided
        (``EnginePausedError``, filled again later), never handed over. A submit under way is waited for,
        since cutting one off could leave an application half sent.
        """
        self._held += 1
        try:
            async with self._idle:
                await self._idle.wait_for(lambda: self._submitting == 0)
            self._generation += 1
            await self.aclose()
            yield
        finally:
            self._held -= 1

    async def _allowed(self, url: str) -> bool:
        """``url_check`` for one address, remembered per scheme and host (a page loads many files)."""
        if self.url_check is None:
            return True
        scheme = url.partition(":")[0].lower()
        if scheme in ("data", "blob", "about"):
            return True  # made inside the page: nothing leaves the browser
        key = f"{scheme}://{adapters.host_of(url)}"
        if key not in self._public:
            checked = "http" + url[2:] if scheme in ("ws", "wss") else url
            self._public[key] = await self.url_check(checked)
        return self._public[key]

    async def _guard(self, route: Route, request: Request) -> None:
        """Every request of the browser (pages, frames, tabs, files): non-public addresses are refused."""
        if await self._allowed(request.url):
            await route.continue_()
            return
        log.warning("blocked a request to a non-public address (%s)", adapters.host_of(request.url))
        await route.abort("blockedbyclient")

    async def _check_redirects(self, response: PlaywrightResponse | None) -> None:
        """Refuse a page reached through a redirect to a non-public address.

        Playwright routes only the first request of a redirect chain, so ``_guard`` cannot stop the hop
        itself; its answer is never used (filled, screenshotted or shown to the user).
        """
        request = response.request if response is not None else None
        while request is not None:
            await self._check_link(request.url)
            request = request.redirected_from

    async def _check_link(self, url: str) -> None:
        """Refuse a job link to a non-public address before the browser opens it."""
        if not await self._allowed(url):
            raise FillError(
                f"its link ({adapters.host_of(url) or url[:80]}) is not a public web address, "
                "so Sarthi did not open it"
            )

    async def _new_page(self, *, retried: bool = False) -> Page:
        if self._context is None:
            self._playwright = await async_playwright().start()
            if self.profile_dir is not None:
                # The user's saved site logins (`sarthi login`, /login) live in this profile: without it every
                # board that needs an account would meet its login page.
                self.profile_dir.mkdir(parents=True, exist_ok=True)
                self._context = await self._playwright.chromium.launch_persistent_context(
                    str(self.profile_dir),
                    headless=self.headless,
                    locale="en-US",
                    viewport={"width": 1280, "height": 1600} if self.headless else None,
                    env=_browser_env(self.env),
                    args=(
                        ["--window-position=0,0", "--window-size=1280,900"]
                        if self.env
                        # a normal window on the user's own screen: out of the way, in the taskbar
                        else []
                        if self.headless
                        else ["--start-minimized", "--window-size=1280,900"]
                    ),
                    service_workers="block",  # a service worker's requests would skip the address guard
                )
            else:
                self._browser = await self._playwright.chromium.launch(headless=self.headless)
                self._context = await self._browser.new_context(
                    locale="en-US", viewport={"width": 1280, "height": 1600}, service_workers="block"
                )
            if self.url_check is not None:
                await self._context.route("**/*", self._guard)
        try:
            page = await self._context.new_page()
        except PlaywrightError:
            if retried:
                raise
            # The browser window was closed (by the user, or it crashed): every later application failed with
            # "Target page, context or browser has been closed" (2026-11-28). Start a fresh browser once.
            log.info("the application browser was closed: starting it again")
            await self._reset_browser()
            return await self._new_page(retried=True)
        page.set_default_timeout(15_000)
        return page

    @contextlib.asynccontextmanager
    async def reading_page(self) -> AsyncIterator[Page]:
        """Open an isolated tab using the existing browser's signed-in session."""
        async with self._lock("linkedin-posts-search"), self._in_use(), self._interruptible():
            page = await self._new_page()
            try:
                yield page
            finally:
                with contextlib.suppress(PlaywrightError):
                    await self._close_page(page)

    async def _reset_browser(self) -> None:
        """Forget a closed browser, so the next page starts a new one."""
        self._open.clear()
        for closer in (self._context, self._browser):
            if closer is not None:
                with contextlib.suppress(PlaywrightError):
                    await closer.close()
        if self._playwright is not None:
            with contextlib.suppress(PlaywrightError):
                await self._playwright.stop()
        self._context = self._browser = self._playwright = None

    async def close_job(self, job_id: str) -> None:
        """Forget the job's open page (closing it)."""
        opened = self._open.pop(job_id, None)
        if opened is not None:
            await self._close_page(opened.page)

    @staticmethod
    async def _close_page(page: Page) -> None:
        if not page.is_closed():
            with contextlib.suppress(PlaywrightError):
                await page.close()

    async def close_idle(self) -> None:
        """Release closed and expired forms when nobody is using them."""
        now = time.monotonic()
        for job_id, opened in list(self._open.items()):
            if (
                self._open.get(job_id) is opened
                and not self._page_in_use(job_id)
                and (opened.page.is_closed() or now - opened.touched >= PAGE_IDLE_S)
            ):
                await self.close_job(job_id)

    async def _remember_preview(self, job_id: str, page: Page, adapter: Adapter, result: FillResult) -> None:
        retired: _Open | None = None
        if len(self._open) >= MAX_OPEN_PREVIEWS:
            oldest = next((key for key in self._open if not self._page_in_use(key)), None)
            if oldest is None:
                await self._close_page(page)
                raise EnginePausedError("all retained application previews are in use; the form will retry")
            retired = self._open.pop(oldest)

        result.code = new_code()
        self._open[job_id] = _Open(
            page, adapter, result.code, page.url, len(result.blanks) + len(result.failed)
        )
        if retired is not None:
            await self._close_page(retired.page)

    async def aclose(self) -> None:
        """Close every page and the browser."""
        for job_id in list(self._open):
            await self.close_job(job_id)
        if self._context is not None:
            # A site that renewed its login cookie while applying (Shine does, as "until the browser closes")
            # would sign the user out with this close (2026-11-28): keep those first.
            await keep_sessions(self._context)
        for closer in (self._context, self._browser):
            if closer is not None:
                with contextlib.suppress(PlaywrightError):
                    await closer.close()
        if self._playwright is not None:
            await self._playwright.stop()
        self._playwright = self._browser = self._context = None

    def can_submit(self, job_id: str, code: str) -> bool:
        """True when this exact fill is still open and ``code`` is its approval code."""
        opened = self._open.get(job_id)
        code = code.strip()
        return bool(
            opened
            and opened.code
            and not opened.page.is_closed()
            and time.monotonic() - opened.touched < PAGE_IDLE_S
            and code.isascii()
            and secrets.compare_digest(opened.code, code.upper())
        )

    async def _screenshot(
        self, page: Page, job_id: str, tag: str, adapter: Adapter | None = None
    ) -> Path | None:
        """The form itself when it can be found (readable on a phone), else the whole page."""
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", job_id)[:60]
        path = self.shots_dir / f"{safe}-{tag}-{int(time.time())}.png"
        if adapter is not None:
            with contextlib.suppress(PlaywrightError):
                form = page.locator(adapter.root).first
                if await form.is_visible():
                    await form.screenshot(path=str(path))
                    return path
        try:
            await page.screenshot(path=str(path), full_page=True)
        except PlaywrightError:
            return None
        return path

    @property
    def walks(self) -> bool:
        """True when sites without an adapter are walked by the application browser."""
        return self.browser is not None

    async def inspect_resume_route(self, job_id: str, url: str) -> tuple[ResumeRoute, str]:
        """Inspect up to one explicit employer link, without pressing Apply or entering profile data."""
        async with self._in_use(), self._interruptible(job_id):
            await self._check_link(url)
            page = await self._new_page()
            try:
                return await self._inspect_resume_page(page, url)
            finally:
                with contextlib.suppress(PlaywrightError):
                    await page.close()

    async def _visible_resume_route(self, page: Page, adapter: Adapter, text: str) -> ResumeRoute:
        fields = await adapters.scan_fields(page, adapter)
        # On a form a checked radio labelled with a résumé filename is evidence of a selected saved file.
        selected = await page.locator(
            "form input[type=radio]:checked, [role=dialog] input[type=radio]:checked"
        ).evaluate_all(
            """items => items.map(item => (item.getAttribute('aria-label') ||
                [...(item.labels || [])].map(label => label.innerText).join(' ')).trim())"""
        )
        if any(re.search(r"\.(?:pdf|docx?)\b", str(label), re.I) for label in selected):
            text += "\nThe saved resume will be used."
        route = resume_route(fields, text)
        if route is ResumeRoute.UNKNOWN and linkedin.is_linkedin(page.url):
            upload = page.locator(linkedin.MODAL).first.locator(linkedin.UPLOAD_RESUME)
            if any([await control.is_visible() for control in await upload.all()]):
                return ResumeRoute.UPLOAD
        return route

    async def _preflight_text(self, page: Page) -> str:
        if (await adapters.detect_captcha(page)).get("interactive") or "recaptcha" in (
            await page.title()
        ).lower():
            raise FillError("The application page shows a CAPTCHA.")
        text = await adapters.body_text(page)
        if adapters.BLOCKED_PAGE.search(text) or _BOT_CHECK_TITLE.search(await page.title()):
            raise FillError(adapters.blocked_reason(page.url))
        if await page.locator("input[type=password]:visible").count() or SIGN_IN_TO_APPLY.search(text):
            raise linkedin.LoginNeededError("The application asks you to sign in.")
        if CLOSED_TEXT.search(text):
            raise PostingClosedError("The posting is closed.")
        return text

    async def _inspect_resume_page(self, page: Page, url: str) -> tuple[ResumeRoute, str]:
        target = adapters.apply_url(url)
        for hop in range(2):
            await self._check_link(target)
            response = await page.goto(target, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            await self._check_redirects(response)
            _check_resume_response(response, page.url)
            if (
                not hop
                and adapters.host_of(page.url) == "careers.dhl.com"
                and (employer_url := dhl_apply_link(page.url, await page.content()))
            ):
                target = employer_url
                continue
            text = await self._preflight_text(page)
            if await _open_avature_resume_picker(page):
                text = await self._preflight_text(page)
            if adapters.host_of(page.url) in {"ycombinator.com", "www.ycombinator.com"} and (
                await page.locator(_YC_JOB_APPLY).first.is_visible()
            ):
                raise FillError("Work at a Startup needs a logged-in Y Combinator account to apply.")

            deadline = time.monotonic() + RESUME_RENDER_WAIT_S
            while True:
                adapter = await adapters.refine_for_page(page, adapters.adapter_for(page.url))
                route = await self._visible_resume_route(page, adapter, text)
                if route is ResumeRoute.UPLOAD:
                    return route, page.url
                links = [link for link in await page.locator(_COMPANY_LINK).all() if await link.is_visible()]
                if links or route is ResumeRoute.SAVED or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.25)
                text = await self._preflight_text(page)
            if links:
                href = await links[0].get_attribute("href")
                if not hop and href and not href.startswith("#"):
                    target = urljoin(page.url, href)
                    continue
                return ResumeRoute.UNKNOWN, page.url
            host = adapters.host_of(page.url)
            if route is ResumeRoute.UNKNOWN and (host == "naukri.com" or host.endswith(".naukri.com")):
                direct = page.locator("#apply-button, button.apply-button")
                employer = page.locator(naukri.COMPANY_SITE_BUTTON)
                if not any([await button.is_visible() for button in await employer.all()]) and any(
                    [await button.is_visible() for button in await direct.all()]
                ):
                    route = ResumeRoute.SAVED
            return route, page.url
        return ResumeRoute.UNKNOWN, page.url

    async def fill(self, job_id: str, url: str, ctx: FormContext, *, one_click: bool = False) -> FillResult:
        """Open and fill the form; never submits. Re-filling voids any earlier approval.

        ``one_click``: a job board with the user's login, where its "Apply" may send at once (it is held for
        approval).
        """
        async with self._in_use(), self._lock(job_id), self._interruptible(job_id):
            await self.close_job(job_id)
            await self._check_link(url)
            page = await self._new_page()
            if linkedin.is_linkedin(url) or naukri.is_naukri(url):
                return await self._fill_board(job_id, page, url, ctx)
            adapter = adapters.adapter_for(url)
            try:
                response = await page.goto(
                    adapters.apply_url(url), wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS
                )
                await self._check_redirects(response)
                _gone(response, url)
                await _open_avature_resume_picker(page)
                adapter = await adapters.refine_for_page(page, adapter)
            except PlaywrightError as error:
                with contextlib.suppress(PlaywrightError):
                    await page.close()
                raise FillError(f"the form did not load: {str(error).splitlines()[0][:200]}") from error
            except FillError:
                with contextlib.suppress(PlaywrightError):
                    await page.close()
                raise
            if adapter is adapters.GENERIC and self.browser is not None:
                walked = await self._walk(page, url, ctx, one_click=one_click)
                if not walked.known_form:
                    return await self._walked(job_id, walked)
                page = walked.page
                adapter = await adapters.refine_for_page(page, adapters.adapter_for(walked.known_form))
            return await self._fill_with(job_id, page, adapter, ctx)

    async def _walk(self, page: Page, url: str, ctx: FormContext, *, one_click: bool) -> Walked:
        if self.browser is None:
            raise FillError("no application browser")
        try:
            walked = await self.browser.walk(page, url, ctx, one_click=one_click)
        except FillError:
            await self._close_tabs(page)
            raise
        except PlaywrightError as error:
            await self._close_tabs(page)
            raise FillError(
                f"the page did not work as expected: {str(error).splitlines()[0][:200]}"
            ) from error
        if walked.page is not page:
            with contextlib.suppress(PlaywrightError):
                await page.close()  # the job page; the form opened in its own tab
        return walked

    @staticmethod
    async def _close_tabs(page: Page) -> None:
        for tab in list(page.context.pages):
            with contextlib.suppress(PlaywrightError):
                if tab is page or await tab.opener() is page:
                    await tab.close()

    async def _walked(self, job_id: str, walked: Walked) -> FillResult:
        """The application browser's fill, held open for approval like any other."""
        adapter = walked.adapter()
        result = FillResult(
            adapter.name,
            walked.filled,
            walked.blanks,
            walked.failed,
            walked.captcha,
            resume_attached=walked.resume_attached,
        )
        result.screenshot = await self._screenshot(walked.page, job_id, "filled")
        await self._remember_preview(job_id, walked.page, adapter, result)
        return result

    async def _fill_with(self, job_id: str, page: Page, adapter: Adapter, ctx: FormContext) -> FillResult:
        """A known hiring system's form (or a plain one), filled by its adapter."""
        try:
            fields = await adapters.discover(page, adapter)
        except PlaywrightError as error:
            with contextlib.suppress(PlaywrightError):
                await page.close()
            raise FillError(f"the form did not load: {str(error).splitlines()[0][:200]}") from error
        result = FillResult(adapter=adapter.name)
        ordered = [f for f in fields if f.type == "file"] + [f for f in fields if f.type != "file"]
        for form_field in ordered:
            await self._fill_one(page, adapter, form_field, ctx, result)
        if not fields and not result.filled:
            # Any hiring system: a closed posting shows its page without the form (Greenhouse, Lever and
            # Ashby wait for a form that never comes and find nothing): never offered for Submit.
            closed = CLOSED_TEXT.search(await adapters.body_text(page))
            with contextlib.suppress(PlaywrightError):
                await page.close()
            if closed:
                raise PostingClosedError(f'the posting is closed (the site says "{closed.group(0)}")')
            raise FillError("no application form on the page (the job may be closed)")
        if adapter is adapters.GENERIC and all(_is_search(f) for f in fields):
            # A job description or a site's search box, not an application form: never offered for Submit.
            with contextlib.suppress(PlaywrightError):
                await page.close()
            raise FillError("no application form was found on the page: apply on the site yourself")
        result.captcha = bool((await adapters.detect_captcha(page)).get("interactive"))
        result.screenshot = await self._screenshot(page, job_id, "filled", adapter)
        await self._remember_preview(job_id, page, adapter, result)
        return result

    async def _fill_board(self, job_id: str, page: Page, url: str, ctx: FormContext) -> FillResult:
        """LinkedIn Easy Apply or Naukri one-click apply, with the user's saved login."""
        try:
            if linkedin.is_linkedin(url):
                adapter: Adapter = linkedin.LINKEDIN
                await linkedin.open_easy_apply(page, url)
                walked = await linkedin.walk(page, ctx, ctx.resume_file)
                result = FillResult(
                    adapter.name,
                    walked.filled,
                    walked.blanks,
                    walked.failed,
                    resume_attached=walked.resume_attached,
                )
                if not walked.ready and not walked.blanks and not walked.failed:
                    result.failed.append(("Easy Apply", walked.note or "the last step was not reached"))
            else:
                adapter = naukri.NAUKRI
                await naukri.open_job(page, url)
                result = FillResult(adapter.name, [("Apply with", "your Naukri profile")])
        except FillError:
            with contextlib.suppress(PlaywrightError):
                await page.close()
            raise
        except PlaywrightError as error:
            with contextlib.suppress(PlaywrightError):
                await page.close()
            raise FillError(
                f"the page did not work as expected: {str(error).splitlines()[0][:200]}"
            ) from error
        result.captcha = bool((await adapters.detect_captcha(page)).get("interactive"))
        result.screenshot = await self._screenshot(page, job_id, "filled", adapter)
        await self._remember_preview(job_id, page, adapter, result)
        return result

    async def _fill_one(
        self, page: Page, adapter: Adapter, form_field: FormField, ctx: FormContext, result: FillResult
    ) -> None:
        suggestion = suggest(form_field, ctx)
        if suggestion is None:
            if form_field.required:
                result.blanks.append(form_field)
            return
        try:
            await adapters.fill_field(page, adapter, form_field, suggestion.value)
        except (FillError, PlaywrightError) as error:
            if form_field.required:
                result.failed.append((form_field.label, str(error).splitlines()[0][:200]))
            return
        shown = Path(suggestion.value).name if form_field.type == "file" else suggestion.value
        result.filled.append((form_field.label, shown[:200]))
        if form_field.type == "file":
            if suggestion.value == ctx.resume_file:
                result.resume_attached = True
            await page.wait_for_timeout(800)

    async def submit(
        self, job_id: str, code: str, *, before_click: Callable[[], None] | None = None
    ) -> SubmitResult:
        """Submit the approved fill. Refuses without the code, a still-open page, or with blanks left.

        After the press, no confirmation is ``unknown`` (it may have been sent), never ``failed``.
        """
        async with self._in_use(submitting=True), self._lock(job_id):
            if not self.can_submit(job_id, code):
                return SubmitResult(
                    "expired", "That approval is no longer valid (the form was closed or filled again)."
                )
            opened = self._open[job_id]
            opened.code = ""  # single use, whatever happens next
            page, adapter = opened.page, opened.adapter
            if opened.blanks:
                return SubmitResult("needs_human", "Required fields are still blank on the form.")
            if page.url.split("#")[0] != opened.url.split("#")[0]:
                return SubmitResult("expired", "The form page changed after it was filled.")
            if (await adapters.detect_captcha(page)).get("interactive"):
                return SubmitResult("needs_human", "The form shows a CAPTCHA, which Sarthi never solves.")
            before = await adapters.body_text(page)
            # The application browser's walk names the exact button it stopped at: that one first.
            prefer = str(adapter.extra.get("button") or "")
            if refused := await adapters.press_submit(
                page, adapter.submit, prefer=prefer, before_click=before_click
            ):
                return SubmitResult(*refused, await self._screenshot(page, job_id, refused[0]))
            try:
                outcome, detail = await self._outcome(page, adapter, opened.url, before)
                if adapter is naukri.NAUKRI and outcome != "submitted" and await naukri.chatbot_open(page):
                    outcome, detail = (
                        "needs_human",
                        "Naukri asked follow-up questions in its chatbot: answer them on Naukri.",
                    )
            except PlaywrightError:
                outcome, detail = UNKNOWN, "The form stopped responding after Submit. Check the site."
            shot = await self._screenshot(page, job_id, outcome)
            if outcome == "submitted":
                await self.close_job(job_id)
            return SubmitResult(outcome, detail, shot)

    async def watch(self, job_id: str, wait_s: float = HAND_WAIT_S) -> SubmitResult:
        """The user finishes a filled form themselves (solves its CAPTCHA, presses Submit): wait and tell.

        Submitted when the site confirms or shows a thank-you page; needs_human when the window was closed or
        ``wait_s`` passed first. Sarthi presses nothing here.
        """
        async with self._lock(job_id):
            opened = self._open.get(job_id)
            if opened is None:
                return SubmitResult("expired", "The filled form is no longer open.")
            page, adapter, form_url = opened.page, opened.adapter, opened.url
            before = await adapters.body_text(page)
            end = time.monotonic() + wait_s
            while time.monotonic() < end:
                if page.is_closed():
                    return SubmitResult("needs_human", "The window was closed before the form was sent.")
                try:
                    if await adapters.confirmed(page, adapter):
                        shot = await self._screenshot(page, job_id, "submitted")
                        return SubmitResult(
                            "submitted", f"You sent it; confirmation seen at {page.url}", shot
                        )
                    now = await adapters.body_text(page)
                    moved = page.url.split("#")[0] != form_url.split("#", maxsplit=1)[0]
                    if adapters.THANKS.search(now) and (
                        moved
                        or (not adapters.THANKS.search(before) and await adapters.form_gone(page, adapter))
                    ):
                        shot = await self._screenshot(page, job_id, "submitted")
                        return SubmitResult(
                            "submitted", f"You sent it; thank-you page seen at {page.url}", shot
                        )
                except PlaywrightError:
                    pass  # the page is navigating: look again in a moment
                await asyncio.sleep(1.5)
            return SubmitResult("needs_human", f"Not sent within {round(wait_s / 60)} minutes.")

    async def _outcome(  # noqa: PLR0911  (each way a submit can end)
        self, page: Page, adapter: Adapter, form_url: str, before: str = ""
    ) -> tuple[str, str]:
        end = time.monotonic() + SUBMIT_WAIT_S
        while time.monotonic() < end and not page.is_closed():
            await asyncio.sleep(0.5)
            if await adapters.confirmed(page, adapter):
                return "submitted", f"Confirmation seen at {page.url}"
            if why := await adapters.rejected(page, adapter):
                return "verification_failed", why
            shown = await adapters.body_text(page)
            if adapters.APPLIED_NOW.search(shown) and not adapters.APPLIED_NOW.search(before):
                return "submitted", f"The site marked it applied at {page.url}"
            if not adapter.strict_success:
                moved = page.url.split("#")[0] != form_url.split("#", maxsplit=1)[0]
                now = await adapters.body_text(page)
                if moved and adapters.THANKS.search(now):
                    return "submitted", f"Thank-you page seen at {page.url}"
                # Many sites show the thanks in place, at the same address: new thank-you text counts too.
                if (
                    adapter.extra.get("agent")
                    and adapters.THANKS.search(now)
                    and not adapters.THANKS.search(before)
                    and await adapters.form_gone(page, adapter)
                ):
                    return "submitted", f"Thank-you message shown at {page.url}"
            if why := await _held_up(page):
                return "needs_human", why
        # Submit was pressed: it may well have gone out. Never "failed" (a retry could send it twice).
        return UNKNOWN, (
            "Submit was pressed but no confirmation appeared within 20 seconds: it may have been sent. "
            "Check the site (or your email) before applying again."
        )


async def _held_up(page: Page) -> str:
    """Why the press led nowhere the user wanted, or "": a CAPTCHA, or a board's sign-in wall."""
    if (await adapters.detect_captcha(page)).get("interactive"):
        return "A CAPTCHA appeared after clicking submit."
    if SIGN_IN_TO_APPLY.search(await adapters.body_text(page)):
        # A board's Apply led to its guest page ("Let's get you applied ... Sign in to apply"): nothing went
        # out; the user is signed out there (a login fills it again).
        return (
            f"{urlparse(page.url).hostname or 'the site'} shows you as signed out: nothing was sent. "
            "Log in once (Settings or /login) and it is filled again."
        )
    return ""


_SEARCH = re.compile(r"\b(?:search|keywords?|find jobs?)\b", re.IGNORECASE)


def _is_search(form_field: FormField) -> bool:
    """A site's search box (often the only "form" on a careers page), not a question of an application."""
    return bool(_SEARCH.search(form_field.label))


LOGIN_PAGES = {
    "linkedin": "https://www.linkedin.com/login",
    "naukri": "https://www.naukri.com/nlogin/login",
    "indeed": "https://secure.indeed.com/auth",
    "instahyre": "https://www.instahyre.com/login/",
    "wellfound": "https://wellfound.com/login",
    "foundit": "https://www.foundit.in/rio/login",
    "glassdoor": "https://www.glassdoor.com/profile/login_input.htm",
    "shine": "https://www.shine.com/myshine/login/",
    "hirist": "https://www.hirist.tech/login",
}
SITE_NAMES = {
    "linkedin": "LinkedIn",
    "naukri": "Naukri",
    "indeed": "Indeed",
    "instahyre": "Instahyre",
    "wellfound": "Wellfound",
    "foundit": "foundit",
    "glassdoor": "Glassdoor",
    "shine": "Shine",
    "hirist": "Hirist",
}
_LOGIN_PATH = re.compile(r"log-?in|sign-?in|auth|sso|account|register", re.IGNORECASE)
_SIGNED_IN = {
    "linkedin": re.compile(r"^/(?:feed|jobs|in|mynetwork)(?:/|$)"),
    "naukri": re.compile(r"^/(?:mnjuser|homepage|myapply)(?:/|$)"),
}
LOGIN_WAIT_S = 600
# A page only a signed-in user sees; a signed-out visit is sent to the login page instead.
SIGNED_IN_CHECK = {
    "linkedin": "https://www.linkedin.com/feed/",
    "naukri": "https://www.naukri.com/mnjuser/homepage",
    # Account pages that send a signed-out visitor to the login page. The login pages themselves look the
    # same signed in or out, so checking them said "not logged in" to a signed-in Indeed user (2026-11-27).
    "indeed": "https://profile.indeed.com/",
    "shine": "https://www.shine.com/myshine/home/",
    "instahyre": "https://www.instahyre.com/candidate/opportunities/",
    "hirist": "https://www.hirist.tech/my-profile",
    "foundit": "https://www.foundit.in/seeker/dashboard",
}
LOGIN_CHECK_S = 30
KEEPER_GRACE_S = 3.0


async def login(
    site: str,
    profile_dir: Path,
    *,
    wait_s: float = LOGIN_WAIT_S,
    env: dict[str, str] | None = None,
    headless: bool = True,
) -> bool:
    """Open the site's login page in a plain browser window; the user signs in and closes it.

    The window is an ordinary browser that Sarthi does not control while the user types (no automation
    session attached): sites such as LinkedIn answer an automated window with CAPTCHA after CAPTCHA. It
    uses Sarthi's own browser profile, so the session stays for applying. Sarthi never sees or stores the
    password, only the browser's session cookies in ``profile_dir``. Returns True when, after the window
    is closed (or ``wait_s`` passed), the site recognises the user. ``env`` puts the window on another
    screen (the virtual one of ``sarthi.apply.screen``).
    """
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / keeper.PORT_FILE).unlink(missing_ok=True)  # a stale one would point at a closed port
    executable = await browser_executable()
    args = [executable, f"--user-data-dir={profile_dir}", "--no-first-run", "--no-default-browser-check"]
    args.append(keeper.PORT_ARG)  # local only: lets Sarthi keep the login's session cookies (see keeper)
    if env:
        args += ["--window-position=0,0", "--window-size=1280,900"]
    window = await _open_window([*args, LOGIN_PAGES[site]], {**os.environ, **(env or {})})
    domain = keeper.site_domain(urlparse(LOGIN_PAGES[site]).hostname or "")
    keeping = asyncio.create_task(keeper.keep_while_open(window, profile_dir, domain))
    try:
        await asyncio.wait_for(window.wait(), wait_s)
    except TimeoutError:
        window.terminate()
        await window.wait()
    finally:
        # The keeper never holds up (or breaks) the login check: it gets a moment to finish, then is stopped.
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(keeping, KEEPER_GRACE_S)
    return await signed_in(site, profile_dir, headless=headless)


_EXECUTABLE: list[str] = []  # Chromium's path, looked up once (starting Playwright for it took 1.2 s a click)


async def browser_executable() -> str:
    """The Chromium Playwright installed, found once and remembered (call it at start-up to warm it)."""
    if not _EXECUTABLE:
        async with async_playwright() as playwright:
            _EXECUTABLE.append(playwright.chromium.executable_path)
    return _EXECUTABLE[0]


async def _open_window(args: list[str], env: dict[str, str]) -> asyncio.subprocess.Process:
    """Start a plain browser process (replaced in tests)."""
    return await asyncio.create_subprocess_exec(
        *args, env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )


KEEP_SESSION_DAYS = 30
_BOT_CHECK_TITLE = re.compile(r"just a moment|attention required|access denied|blocked", re.IGNORECASE)


async def signed_in(site: str, profile_dir: Path, *, headless: bool = True) -> bool:
    """True when the saved browser profile is signed in to ``site`` (checked out of sight).

    A signed-in session is kept for ``KEEP_SESSION_DAYS``: sites such as Shine sign in with a cookie that
    lasts "until the browser closes", so the login was lost whenever its window closed (2026-11-28).
    A bot-check page (LinkedIn's "Just a moment...", Indeed's "Blocked") is no proof of being signed out:
    the check is then taken as signed in, and a real sign-out is found when Sarthi next opens a form there.
    """
    async with async_playwright() as playwright:
        # The same kind of browser that applies: Shine accepts a login in a normal window and refuses it in a
        # headless one, so a headless check called a signed-in user "signed out" (2026-11-28).
        context = await playwright.chromium.launch_persistent_context(
            str(profile_dir), headless=headless, args=[] if headless else ["--start-minimized"]
        )
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            target = SIGNED_IN_CHECK.get(site, LOGIN_PAGES[site])
            response = await page.goto(target, wait_until="domcontentloaded", timeout=LOGIN_CHECK_S * 1000)
            await page.wait_for_timeout(2000)  # a client-side redirect to the login page
            if await _behind_bot_check(page):
                log.info("%s answered the login check with a bot check: taken as signed in", site)
                await _keep_session(context, site)
                return True
            if response is None or not response.ok or not await _signed_in(page, site):
                return False
            await _keep_session(context, site)
        except PlaywrightError:
            return False
        else:
            return True
        finally:
            with contextlib.suppress(PlaywrightError):
                await context.close()


async def _behind_bot_check(page: Page) -> bool:
    """True when the page is a firewall's or bot check's answer, not the site itself."""
    try:
        title = await page.title()
        text = await page.evaluate("() => (document.body ? document.body.innerText : '').slice(0, 4000)")
    except PlaywrightError:
        return False
    return bool(_BOT_CHECK_TITLE.search(title or "")) or bool(adapters.BLOCKED_PAGE.search(text or ""))


async def keep_sessions(context: BrowserContext) -> None:
    """``_keep_session`` for every job site Sarthi can log in to."""
    for site in LOGIN_PAGES:
        await _keep_session(context, site)


async def _keep_session(context: BrowserContext, site: str) -> None:
    """Give the site's "until the browser closes" cookies an expiry, so the login survives a restart."""
    domain = ".".join((urlparse(LOGIN_PAGES[site]).hostname or "").split(".")[-2:])
    try:
        cookies = await context.cookies()
        until = time.time() + KEEP_SESSION_DAYS * 86400
        kept = cast(
            "list[SetCookieParam]",
            [
                {**c, "expires": until}
                for c in cookies
                if c.get("expires", -1) in (-1, 0) and keeper.belongs(str(c.get("domain", "")), domain)
            ],
        )
        if kept:
            await context.add_cookies(kept)
            log.info("%s: kept %d session cookie(s) for %d days", site, len(kept), KEEP_SESSION_DAYS)
    except PlaywrightError as error:
        log.info("%s: session cookies could not be kept: %s", site, error)


async def _signed_in(page: Page, site: str) -> bool:
    """True once the site shows a page of a signed-in user.

    LinkedIn and Naukri have known addresses for that; elsewhere: the site's own pages again, away from any
    login or sign-up address, with no password field on screen.
    """
    try:
        url = urlparse(page.url)
        host = (url.hostname or "").lower()
        login_host = urlparse(LOGIN_PAGES[site]).hostname or ""
        # These configured sites all have a single-label public suffix.
        domain = ".".join(login_host.split(".")[-2:])
        if host != domain and not host.endswith("." + domain):
            return False
        if allowed := _SIGNED_IN.get(site):
            return allowed.match(url.path) is not None
        if _LOGIN_PATH.search(url.path):
            return False
        return not await page.evaluate(
            "() => Array.from(document.querySelectorAll('input[type=password]'))"
            ".some((e) => e.getClientRects().length > 0)"
        )
    except (PlaywrightError, ValueError):
        return False


def _browser_env(env: dict[str, str] | None) -> dict[str, str | float | bool] | None:
    """Playwright's type for a browser's environment (None: the current one)."""
    return {key: value for key, value in env.items()} if env else None  # noqa: C416  (the type needs a new dict)
