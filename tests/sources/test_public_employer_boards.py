import httpx

from sarthi.sources import keka, turbohire
from sarthi.sources.amd import AmdSource
from sarthi.sources.base import SearchQuery
from tests.conftest import FakeClock


async def test_keka_reads_current_public_portal() -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "acme.keka.com"
        if request.url.path == "/careers/api/organization/default/careerportalinfo":
            return httpx.Response(200, json={"name": "Acme India"})
        assert request.url.path == "/careers/api/jobs/default/active"
        return httpx.Response(
            200,
            json=[
                {
                    "id": 14,
                    "title": "Backend Engineer",
                    "description": "<p>Build APIs</p>",
                    "experience": "1-2 years",
                    "publishedOn": "2026-12-07T12:00:00Z",
                    "jobLocations": [{"city": "Noida", "countryCode": "IN"}],
                },
            ],
        )

    jobs = await keka.fetch_board("https://acme.keka.com/careers", "keka:acme", httpx.MockTransport(serve))
    assert jobs is not None
    (job,) = jobs
    assert job.company == "Acme India"
    assert job.country_codes == {"IN"}
    assert job.employer_posted_at == job.posted_at
    assert job.description == "Build APIs\nRequired experience: 1-2 years"
    assert str(job.url) == "https://acme.keka.com/careers/jobdetails/14"


async def test_turbohire_reads_only_the_public_board() -> None:
    org_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "thapi.azurewebsites.net"
        if request.url.path == "/api/token/noauth":
            assert request.headers["Origin"] == "https://acme.turbohire.co"
            return httpx.Response(200, json={"access_token": "public-token"})
        assert request.headers["Authorization"] == "Bearer public-token"
        if request.url.path == "/api/publicorganizations":
            assert request.url.params["accountName"] == "acme"
            return httpx.Response(200, json={"OrgID": org_id, "OrgName": "Acme"})
        assert request.method == "POST"
        assert request.url.params == httpx.QueryParams({"orgId": org_id, "pageType": "0"})
        job = {
            "JobTitle": "Junior Backend Engineer",
            "JobIdObfuscated": "1%2F2",
            "Location": '[{"Address":"Noida, India"}]',
            "PublishedDate": "2026-12-07T12:00:00Z",
            "JobDescV2": "<p>Build APIs</p>",
        }
        return httpx.Response(200, json={"Result": [job, job]})

    (job,) = await turbohire.fetch_board("acme", "turbohire:acme", httpx.MockTransport(serve))
    assert job.company == "Acme"
    assert job.country_codes == {"IN"}
    assert str(job.url).endswith("/1%2F2")
    assert job.description == "Build APIs"


async def test_amd_filters_foreign_and_undated_rows(clock: FakeClock) -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.params["location"] == "India"
        dated = {"slug": "1", "title": "Engineer", "country_code": "IN", "posted_date": clock().isoformat()}
        rows = [dated, dict(dated, slug="2", country_code="US"), dict(dated, slug="3", posted_date=None)]
        return httpx.Response(200, json={"jobs": [{"data": row} for row in rows]})

    jobs = await AmdSource(clock=clock, transport=httpx.MockTransport(serve)).fetch(
        SearchQuery(countries=("IN",), hours_old=36)
    )
    assert [job.source_job_id for job in jobs] == ["1"]
