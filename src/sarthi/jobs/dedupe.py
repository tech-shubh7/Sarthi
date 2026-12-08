"""Job identity: one canonical URL per link, and company|role keys that join reposts across boards.

The same job reaches Sarthi from many places (company board, LinkedIn, Naukri, Freehire, a Telegram post).
``job_id_for_url`` gives each canonical link a stable id; ``role_key`` joins one role posted on several
boards or for several cities into one job.
"""

from __future__ import annotations

import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_EXACT = frozenset(
    {"ref", "src", "source", "fbclid", "gclid", "trk", "si", "igshid", "mc_cid", "mc_eid",
     "trackingid", "refid", "lipi", "ref_src", "_hsenc", "_hsmi",
     "gh_src", "lever-source", "lever-origin"}
)  # fmt: skip
_DEFAULT_PORTS = {"http": 80, "https": 443}

_NOISE_WORDS = frozenset(
    {"pvt", "private", "ltd", "limited", "llp", "inc", "llc", "corp", "co", "hiring",
     "is", "for", "the", "we", "are",
     "gmbh", "plc", "pte", "pty", "bv"}
)  # fmt: skip
_NON_WORD = re.compile(r"[^a-z0-9]+")


def normalise_url(url: str) -> str | None:
    """Canonical form of a link without network access; None if it is not a usable http(s) URL.

    Lower-cases scheme and host, drops ``www.``, default ports, fragments, trailing slashes and
    tracking parameters, and sorts the remaining query parameters.
    """
    url = url.strip()
    if "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().removeprefix("www.")
    if scheme not in _DEFAULT_PORTS or "." not in host:
        return None
    if port and port != _DEFAULT_PORTS[scheme]:
        host = f"{host}:{port}"
    query = sorted(
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not (key.lower().startswith("utm_") or key.lower() in _TRACKING_EXACT)
    )
    return urlunsplit((scheme, host, parts.path.rstrip("/"), urlencode(query), ""))


def job_id_for_url(canonical_url: str) -> str:
    """Stable 40-character id for a canonical job URL (not a security hash)."""
    return hashlib.sha1(canonical_url.encode("utf-8"), usedforsecurity=False).hexdigest()


def norm(text: str | None) -> str:
    """Lower-case, drop punctuation and filler words like 'pvt', 'ltd', 'hiring'."""
    words = _NON_WORD.sub(" ", (text or "").lower()).split()
    return " ".join(word for word in words if word not in _NOISE_WORDS)


def fingerprint(company: str | None, role: str | None, location: str | None) -> str | None:
    """``norm(company)|norm(role)|norm(location)``; None unless both company and role are known."""
    key = role_key(company, role)
    return f"{key}|{norm(location)}" if key else None


def role_key(company: str | None, role: str | None) -> str | None:
    """``norm(company)|norm(role)`` with the location left out: one role posted for ten cities is one job.

    None unless both company and role are known.
    """
    company_key, role_text = norm(company), norm(role)
    if not company_key or not role_text:
        return None
    return f"{company_key}|{role_text}"


_POSTING_ID = re.compile(r"/jobs/(\d+)(?:/apply)?/?$")
_SHINE_ID = re.compile(r"/jobs/[^/]+/[^/]+/(\d+)/?$")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_GREENHOUSE = frozenset({"boards.greenhouse.io", "job-boards.greenhouse.io"})
_UUID_BOARDS = {"jobs.lever.co": "lever", "jobs.ashbyhq.com": "ashby"}
_EIGHTFOLD_HOSTS = {
    "apply.careers.microsoft.com": "microsoft",
    "jobs.ericsson.com": "ericsson",
    "nvidia.eightfold.ai": "nvidia",
}


def shine_job_id(url: str) -> str | None:
    """The listing ID from a public Shine job detail URL."""
    parts = urlsplit(url)
    if parts.hostname in {"www.shine.com", "shine.com"} and (match := _SHINE_ID.fullmatch(parts.path)):
        return match[1]
    return None


def board_listing_identity(url: str) -> str | None:
    """Stable board ID, including LinkedIn detail URLs with a title slug."""
    if shine := shine_job_id(url):
        return f"shine:{shine}"
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host == "linkedin.com" or host.endswith(".linkedin.com"):
        match = re.fullmatch(r"/jobs/view/(?:[^/]+-)?([0-9]+)/?", parts.path)
        if match:
            return f"linkedin:{match[1]}"
    return _employer_listing_identity(host, parts.path)


def _employer_listing_identity(host: str, path: str) -> str | None:
    if host == "careers.amd.com" and (match := re.fullmatch(r"/(?:careers-home/)?jobs/([0-9]+)", path)):
        return f"amd:{match[1]}"
    if host in _EIGHTFOLD_HOSTS and (match := re.fullmatch(r"/careers/job/([0-9]+)(?:/[^/]+)?", path)):
        return f"{_EIGHTFOLD_HOSTS[host]}:{match[1]}"
    if host.endswith(".keka.com") and (match := re.fullmatch(r"/careers/jobdetails/([0-9]+)", path, re.I)):
        return f"keka/{host}:{match[1]}"
    if host.endswith(".turbohire.co") and (match := re.fullmatch(r"/job/publicjobs/([^/]+)", path)):
        return f"turbohire/{host}:{match[1]}"
    return None


def requisition_identity(url: str) -> str | None:
    """Return a job-specific ATS identity across supported public detail and apply URLs."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if identity := board_listing_identity(url):
        return identity
    if host in _GREENHOUSE and (found := _POSTING_ID.search(parts.path)):
        return "greenhouse:" + found[1]
    if host in _UUID_BOARDS:
        company, _, job = parts.path.strip("/").removesuffix("/apply").partition("/")
        if company and _UUID.fullmatch(job):
            return f"{_UUID_BOARDS[host]}:{company.casefold()}:{job.lower()}"
    for name, value in parse_qsl(parts.query):
        if name == "gh_jid" and value.isascii() and value.isdigit():
            return "greenhouse:" + value
    return None
