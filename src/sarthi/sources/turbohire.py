"""Read a TurboHire tenant's public careers inventory."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote

from pydantic import ValidationError

from sarthi.jobs.geo import location_codes
from sarthi.jobs.models import JobPosting
from sarthi.queue.tasks import RetryableError
from sarthi.sources import web

if TYPE_CHECKING:
    import httpx

API = "https://thapi.azurewebsites.net"
TENANT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_ORG_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def valid_tenant(tenant: str) -> bool:
    """Exclude vendor-owned service hosts."""
    return bool(TENANT.fullmatch(tenant)) and tenant not in {"api", "app", "www"}


def _location(value: object) -> str:
    if isinstance(value, str):
        if not value.lstrip().startswith(("[", "{")):
            return web.plain_text(value)
        try:
            value = json.loads(value)
        except ValueError:
            return ""
    if not isinstance(value, list):
        return ""
    return "; ".join(
        dict.fromkeys(
            web.plain_text(row["Address"])
            for row in value
            if isinstance(row, dict) and isinstance(row.get("Address"), str)
        )
    )


async def fetch_board(
    tenant: str, name: str, transport: httpx.AsyncBaseTransport | None = None
) -> list[JobPosting]:
    """Read only pageType 0, the board shown on the public careers site."""
    origin = f"https://{tenant}.turbohire.co"
    async with web.client(transport) as http:
        http.follow_redirects = False
        response = await web.request(
            http, name, "GET", API + "/api/token/noauth", headers={"Origin": origin, "Referer": origin + "/"}
        )
        info = web.decode_json(response, name)
        token = info.get("access_token") if isinstance(info, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise RetryableError(f"{name}: missing public careers token")
        headers = {"Authorization": f"Bearer {token}"}
        response = await web.request(
            http,
            name,
            "GET",
            API + "/api/publicorganizations",
            headers=headers,
            params={"accountName": tenant},
        )
        org = web.decode_json(response, name)
        org_id = org.get("OrgID") if isinstance(org, dict) else None
        if not isinstance(org_id, str) or not _ORG_ID.fullmatch(org_id) or not org_id.strip("0-"):
            raise RetryableError(f"{name}: missing careers organization identifier")
        response = await web.request(
            http,
            name,
            "POST",
            API + "/api/careerpagev2/filteredjobs",
            headers=headers,
            params={"orgId": org_id, "pageType": "0"},
            json={},
        )
        envelope = web.decode_json(response, name)
    rows = envelope.get("Result") if isinstance(envelope, dict) else None
    if not isinstance(rows, list):
        raise RetryableError(f"{name}: expected a public jobs list")

    org_name = next(
        (
            org[key]
            for key in ("CompanyName", "OrgName", "OrganizationName", "Name")
            if isinstance(org.get(key), str) and org[key].strip()
        ),
        tenant,
    )
    jobs: dict[str, JobPosting] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(raw_id := row.get("JobIdObfuscated"), str):
            continue
        try:
            key = quote(unquote(raw_id, errors="strict"), safe="")
        except UnicodeError:
            continue
        if not key or key in {".", ".."}:
            continue
        company = row.get("ClientName") if row.get("ShowClientName") is True else None
        if not isinstance(company, str) or not company.strip() or company.strip() == "[REDACTED]":
            company = org_name
        location = _location(row.get("Location"))
        date = web.publication_time(row.get("PublishedDate"))
        description = web.plain_text(row.get("JobDescV2") if isinstance(row.get("JobDescV2"), str) else None)
        try:
            jobs[key] = JobPosting(
                source="turbohire",
                source_job_id=key,
                url=origin + "/job/publicjobs/" + key,
                title=row.get("JobTitle"),
                company=web.plain_text(company)[:300],
                location_text=location[:300],
                country_codes=location_codes(location),
                posted_at=date,
                employer_posted_at=date,
                description=description,
                description_complete=bool(description),
            )
        except ValidationError:
            continue
    return list(jobs.values())
