"""The schema.org JobPosting many job pages embed for search engines (``application/ld+json``).

Written by the employer or job board itself, it carries the full description even on pages that build their
text with JavaScript (Workday and others), so it is read before the page's visible text.
"""

from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any
from urllib.parse import urljoin, urlsplit

from ats_scrapers import resolve_careers_url

from sarthi.jobs.dedupe import norm, normalise_url
from sarthi.sources.sites import NOT_CAREER_PAGES

_LD_JSON = re.compile(r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL)
MAX_DESCRIPTION = 20_000
_TAG = re.compile(r"<[^>]+>")
_BLOCK = re.compile(r"</?(?:p|br|li|ul|ol|div|h[1-6]|tr)\b[^>]*>", re.IGNORECASE)


_ZOHO_HOST = re.compile(r"[a-z0-9][a-z0-9-]*\.zohorecruit\.(?:com|in|eu|ca|jp|sa|com\.au|com\.cn)")
_ZOHO_JOB_PATH = re.compile(r"/jobs/Careers/([0-9]+)(?:/[^/]*)?/?", re.I)
_ZOHO_DETAIL = re.compile(r"\bjobs\s*=\s*JSON\.parse\(\s*'((?:[^'\\]|\\[\s\S])*)'\s*\)")
_JS_ESCAPE = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|(\r\n|[\s\S]))")
_JS_SIMPLE = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "\n": "", "\r": "", "\r\n": ""}


def _decode_js_escape(match: re.Match[str]) -> str:
    hex_code = match[1] or match[2]
    return chr(int(hex_code, 16)) if hex_code else _JS_SIMPLE.get(match[3], match[3])


def _zoho_job(html: str, url: str) -> dict[str, Any] | None:
    """Read an exact public Zoho detail record without executing page scripts."""
    parts = urlsplit(url)
    path = _ZOHO_JOB_PATH.fullmatch(parts.path)
    if parts.scheme != "https" or not _ZOHO_HOST.fullmatch(parts.hostname or "") or path is None:
        return None
    match = _ZOHO_DETAIL.search(html)
    if not match:
        return None
    decoded = _JS_ESCAPE.sub(_decode_js_escape, match[1])
    data = _load(decoded.encode("utf-16", "surrogatepass").decode("utf-16", "replace"))
    if not isinstance(data, list) or len(data) != 1 or not isinstance(row := data[0], dict):
        return None
    if row.get("id") is not None and str(row["id"]) != path[1]:
        return None
    title = row.get("Posting_Title")
    if not isinstance(title, str) or not title.strip():
        return None
    return {
        "@type": "JobPosting",
        "title": title,
        "url": url,
        "description": row.get("Job_Description"),
        "datePosted": row.get("Date_Opened"),
        "closed": row.get("Is_Locked") is True or row.get("Publish") is False,
    }


def _items(node: Any) -> list[Any]:
    """Every object in a JSON-LD document, including those inside lists and @graph."""
    if isinstance(node, list):
        return [item for child in node for item in _items(child)]
    if isinstance(node, dict):
        return [node, *_items(node.get("@graph", []))]
    return []


def _is_job_posting(item: dict[str, Any]) -> bool:
    kind = item.get("@type")
    kinds = kind if isinstance(kind, list) else [kind]
    return "JobPosting" in (str(k) for k in kinds)


def _load(block: str) -> Any:
    try:
        return json.loads(block.strip(), strict=False)  # raw newlines inside strings happen
    except ValueError:
        return None


def find_job_posting(html: str, url: str = "") -> dict[str, Any] | None:
    """Read structured job details, using the listing URL to resolve ambiguities."""
    candidates: list[dict[str, Any]] = []
    for block in _LD_JSON.findall(html):
        data = _load(block) or _load(html_lib.unescape(block))  # some sites escape the block
        candidates.extend(item for item in _items(data) if _is_job_posting(item))
    if not candidates:
        return _zoho_job(html, url)
    if len(candidates) > 1 and url:
        canonical = normalise_url(url)
        candidates = [
            item
            for item in candidates
            if isinstance(item.get("url"), str) and normalise_url(urljoin(url, item["url"])) == canonical
        ]
        if len(candidates) != 1:
            return None
    found = dict(candidates[0])
    if isinstance(found.get("description"), str):
        found["description"] = found["description"][:MAX_DESCRIPTION]
    return found


def _plain(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    text = _TAG.sub(" ", _BLOCK.sub("\n", html_lib.unescape(raw[:MAX_DESCRIPTION])))
    lines = (" ".join(line.split()) for line in html_lib.unescape(text).splitlines())
    return "\n".join(line for line in lines if line)


def description_text(posting: dict[str, Any]) -> str | None:
    """The employer's description and any separate requirements supplied in the job schema."""
    description = _plain(posting.get("description"))
    if not description:
        return None
    parts = [description]
    for field, label in (
        ("qualifications", "Qualifications"),
        ("experienceRequirements", "Experience required"),
        ("educationRequirements", "Education required"),
        ("skills", "Skills"),
        ("responsibilities", "Responsibilities"),
    ):
        text = _plain(posting.get(field))
        if text and text.casefold() not in description.casefold():
            parts.append(f"{label}: {text}")
    return "\n\n".join(parts)


def is_employer_page(url: str, job: dict[str, Any], company: str) -> bool:
    """Recognize an employer or its hiring system before trusting its publication date."""
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    labels = host.split(".")
    if not host or set(labels) & NOT_CAREER_PAGES:
        return False
    resolved = resolve_careers_url(url)
    if resolved is not None and str(resolved.ats) not in NOT_CAREER_PAGES:
        return True
    organization = job.get("hiringOrganization")
    if isinstance(organization, dict):
        website = organization.get("url")
        if isinstance(website, str):
            domain = (urlsplit(website).hostname or "").removeprefix("www.")
            if domain and (host == domain or host.endswith("." + domain)):
                return True
    brand = norm(company).replace(" ", "")
    return bool(brand) and any(label.replace("-", "") == brand for label in labels[:-1])
