import socket
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sarthi.clock import local_day_start
from sarthi.db.answers import AnswerStore
from sarthi.db.applications import ApplicationStatus, ApplicationStore
from sarthi.db.chat import ChatStore, JobStatus
from sarthi.db.dashboard import DashboardQueries
from sarthi.db.documents import DocumentRecord, DocumentStore
from sarthi.db.jobs import JobStore
from sarthi.db.matches import MatchRecord, MatchStore
from sarthi.db.replies import ReplyRecord, ReplyStore
from sarthi.db.source_state import SourceStateStore
from sarthi.jobs.forms import FormField
from sarthi.web import server
from sarthi.web.app import ago, create_app, read_only
from tests.conftest import FakeClock
from tests.matching.conftest import make_job

PAGES = [
    "/",
    "/matches",
    "/matches?show=alert",
    "/matches?show=digest",
    "/applications",
    "/sources",
    "/sources/listings",
]


@pytest.fixture
def client(conn: sqlite3.Connection, tmp_path: Path, clock: FakeClock) -> TestClient:
    # The dashboard's own read-only connection on the database ``conn`` writes to, as when it runs.
    app = create_app(read_only(tmp_path / "data" / "sarthi.db"), clock=clock)
    return TestClient(app, base_url="http://127.0.0.1")


def match(conn: sqlite3.Connection, clock: FakeClock, job_id: str, score: int, decision: str) -> None:
    MatchStore(conn, clock=clock).save(
        MatchRecord(job_id, "1", score, decision, "strong", None, ("Relevant role",), (), False)
    )


@pytest.mark.parametrize("path", PAGES)
def test_every_page_works_on_an_empty_database(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200
    assert "<!doctype html>" in response.text


def test_pages_show_matches_applications_replies_and_sources(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    strong = job_store.save(make_job(title="AI Backend Engineer", company="Acme")).job_id
    fair = job_store.save(make_job(url="https://jobs.example/2", title="Data Analyst", company="Beta")).job_id
    hidden = job_store.save(
        make_job(url="https://jobs.example/3", title="Senior Architect", company="Gamma")
    ).job_id
    match(conn, clock, strong, 82, "alert")
    match(conn, clock, fair, 48, "digest")
    match(conn, clock, hidden, 0, "hide")
    ChatStore(conn, clock=clock).set_job_status(strong, JobStatus.APPLY)
    ApplicationStore(conn, clock=clock).record(strong, ApplicationStatus.SUBMITTED, site="greenhouse")
    ReplyStore(conn, clock=clock).save(ReplyRecord("m1", strong, "interview", received_at=clock()))
    SourceStateStore(conn, clock=clock).record_failure("feed:remotive", "RetryableError: HTTP 503")

    overview = client.get("/").text
    assert ">3<" in overview  # jobs found
    matches = client.get("/matches?answer=any").text  # the default leaves out jobs already applied to
    assert "AI Backend Engineer" in matches
    assert "Why it matched" in matches and "Relevant role" in matches
    assert "Data Analyst" in matches
    assert "Senior Architect" not in matches  # hidden jobs are not matches
    assert matches.index("AI Backend Engineer") < matches.index("Data Analyst")  # best first
    assert "Applying" in matches
    assert "Data Analyst" not in client.get("/matches?show=alert").text
    applications = client.get("/applications/submitted").text
    assert "Submitted" in applications
    assert "Interview" in applications
    sources = client.get("/sources").text
    assert "remotive" in sources and "feed" in sources
    assert "HTTP 503" in sources


def test_old_matches_are_left_out(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    old = job_store.save(make_job(title="Old Role")).job_id
    match(conn, clock, old, 90, "alert")
    clock.advance(timedelta(days=8).total_seconds())
    assert "Old Role" not in client.get("/matches").text


def test_job_text_is_never_run_as_markup(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    evil = job_store.save(
        make_job(title="<script>alert(1)</script> Dev", company="<img src=x onerror=1>")
    ).job_id
    match(conn, clock, evil, 80, "alert")
    page = client.get("/matches").text
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;" in page
    assert "<img src=x" not in page


def test_security_headers_and_this_computer_only(client: TestClient) -> None:
    response = client.get("/")
    csp = response.headers["content-security-policy"]
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["cache-control"] == "no-store"
    # A site pointing its own name at 127.0.0.1 (DNS rebinding) is refused.
    assert client.get("/", headers={"host": "evil.example"}).status_code == 400
    assert client.get("/", headers={"host": "localhost:8765"}).status_code == 200


@pytest.mark.parametrize("path", ["/", "/matches", "/applications"])
def test_nothing_can_be_changed(client: TestClient, path: str) -> None:
    assert client.post(path).status_code == 405


def test_odd_filters_and_unknown_pages(client: TestClient) -> None:
    assert client.get("/matches?show=<script>").status_code == 200
    assert client.get("/jobs/../../etc/passwd").status_code == 404
    assert client.get("/docs").status_code == 404  # no API browser


def test_static_files_are_versioned(client: TestClient) -> None:
    page = client.get("/").text
    href = page.split('href="/static/app.css?v=', 1)[1].split('"', 1)[0]
    assert len(href) == 10
    css = client.get(f"/static/app.css?v={href}")
    assert css.status_code == 200
    assert css.headers["cache-control"] == "no-cache"


def test_the_dashboard_connection_cannot_write(conn: sqlite3.Connection, tmp_path: Path) -> None:
    ro = read_only(tmp_path / "data" / "sarthi.db")
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("DELETE FROM job")
    ro.close()


@pytest.mark.parametrize(
    ("iso", "text"),
    [
        (None, ""),
        ("", ""),
        ("not a time", ""),
        ("2026-11-20T08:59:30+00:00", "just now"),
        ("2026-11-20T08:48:00+00:00", "12 min ago"),
        ("2026-11-20T06:00:00", "3 h ago"),  # no zone: read as UTC
        ("2026-11-17T09:00:00+00:00", "3 days ago"),
        ("2026-11-21T09:00:00+00:00", "just now"),  # in the future: never negative
    ],
)
def test_ago(iso: str | None, text: str, clock: FakeClock) -> None:
    assert ago(iso, clock()) == text


def test_a_busy_port_moves_to_the_next_free_one() -> None:
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        assert server.free_port(port) != port


def test_only_this_computer_or_a_container_can_be_the_host(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="dashboard host"):
        server.make_server(tmp_path / "x.db", 8765, host="192.168.1.10")


def test_no_free_port_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_bindable", lambda port, host="": False)
    with pytest.raises(server.NoFreePortError, match="SARTHI_DASHBOARD_PORT"):
        server.free_port(8765)


def test_the_link_to_connect_telegram_is_shown_until_used(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    assert "Connect Telegram" not in client.get("/").text
    chats = ChatStore(conn)
    chats.set_state("telegram.pair_link", "https://t.me/SarthiJobsBot?start=AB12CD")
    page = client.get("/").text
    assert "Connect Telegram" in page
    assert 'href="https://t.me/SarthiJobsBot?start=AB12CD"' in page
    chats.set_state("telegram.pair_link", "javascript:alert(1)")  # never anything but a Telegram link
    assert "Connect Telegram" not in client.get("/").text
    chats.set_state("telegram.pair_link", None)
    assert "Connect Telegram" not in client.get("/").text


def test_application_filters_show_distinct_states_and_include_unanswered_questions(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    ask = job_store.save(make_job(url="https://jobs.example/1", title="Question Engineer")).job_id
    manual = job_store.save(make_job(url="https://jobs.example/2", title="Manual Designer")).job_id
    sent = job_store.save(make_job(url="https://jobs.example/3", title="Sent Analyst")).job_id
    captcha = job_store.save(make_job(url="https://jobs.example/5", title="Captcha Specialist")).job_id
    uncertain = job_store.save(make_job(url="https://jobs.example/4", title="Uncertain Recruiter")).job_id
    AnswerStore(conn, clock=clock).set_pending(ask, [FormField("why", "Why us?", "textarea", True)])
    store = ApplicationStore(conn, clock=clock)
    store.record(manual, ApplicationStatus.NEEDS_HUMAN, detail="Application site requires a login")
    store.record(sent, ApplicationStatus.SUBMITTED)
    store.record(captcha, ApplicationStatus.NEEDS_HUMAN, detail="CAPTCHA required")
    store.record(
        uncertain, ApplicationStatus.NEEDS_HUMAN, detail="Submit was pressed: it may have been sent."
    )

    roles = {
        "input": "Question Engineer",
        "manual": "Manual Designer",
        "captcha": "Captcha Specialist",
        "submitted": "Sent Analyst",
        "verify": "Uncertain Recruiter",
    }
    for tab, title in roles.items():
        result = client.get(f"/applications/{tab}")
        assert result.status_code == 200
        assert title in result.text
        assert all(other not in result.text for other in roles.values() if other != title)
    assert f"/activity/questions?job={ask}#job-{ask}" in client.get("/applications?show=input").text
    assert "Open &amp; apply" not in client.get("/applications?show=verify").text


def test_application_search_site_filter_and_sort(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    store = ApplicationStore(conn, clock=clock)
    for index, (company, site) in enumerate(
        (("Zeta Studio", "ats.example"), ("Alpha Works", "ats.example"), ("Other Group", "other.example"))
    ):
        job_id = job_store.save(
            make_job(
                url=f"https://jobs.example/{index}",
                title="Backend Specialist",
                company=company,
            )
        ).job_id
        store.record(job_id, ApplicationStatus.NEEDS_HUMAN, site=site, detail="Apply at employer site")
        clock.advance(2)
    html = client.get(
        "/applications/manual", params={"q": "backend", "site": "ats.example", "sort": "company"}
    ).text
    assert html.index("Alpha Works") < html.index("Zeta Studio")
    assert "Other Group" not in html
    oldest = client.get("/applications/manual", params={"sort": "oldest"}).text
    assert oldest.index("Zeta Studio") < oldest.index("Alpha Works")
    assert "Alpha Works" not in client.get("/applications/manual", params={"q": "%"}).text


@pytest.mark.parametrize(
    "path", ["/applications/missing", "/settings/missing", "/activity/missing", "/sources/missing"]
)
def test_unknown_section_fails_with_404(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404


def test_matches_filter_by_answer_and_source(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    """2026-11-29: "All" mixed applied and skipped jobs with new ones, and there was no source filter."""
    new = job_store.save(
        make_job(url="https://jobs.example/n", title="New Role", source="feed:remotive")
    ).job_id
    done = job_store.save(make_job(url="https://jobs.example/d", title="Sent Role")).job_id
    gone = job_store.save(make_job(url="https://jobs.example/s", title="Skipped Role")).job_id
    for job_id in (new, done, gone):
        match(conn, clock, job_id, 90, "alert")
    chats = ChatStore(conn, clock=clock)
    chats.set_job_status(done, JobStatus.APPLIED)
    chats.set_job_status(gone, JobStatus.SKIPPED)

    page = client.get("/matches").text  # by default: only what is still to decide
    assert "New Role" in page and "Sent Role" not in page and "Skipped Role" not in page
    assert 'name="answer"' in page and 'name="source"' in page and "filters.js" in page
    page = client.get("/matches?answer=applied").text
    assert "Sent Role" in page and "New Role" not in page
    page = client.get("/matches?answer=any").text
    assert all(t in page for t in ("New Role", "Sent Role", "Skipped Role"))
    page = client.get("/matches?answer=any&source=feed:remotive").text
    assert "New Role" in page and "Sent Role" not in page
    assert '<option value="feed:remotive" selected>remotive</option>' in page
    # pages and tabs keep the filters; an unknown answer or source falls back to the defaults
    assert "answer=any" in page and "source=feed%3Aremotive" in page
    page = client.get("/matches?answer=nonsense&source=nowhere").text
    assert "New Role" in page and "Sent Role" not in page


def test_filter_dropdowns_apply_on_change(client: TestClient) -> None:
    script = client.get("/static/filters.js")
    assert script.status_code == 200 and "requestSubmit" in script.text
    assert "filters.js" in client.get("/activity/timeline").text
    assert "filters.js" in client.get("/applications/submitted").text


def test_current_match_revision_controls_the_rows_counts_and_sources(
    conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    old = job_store.save(make_job(title="Old Result", source="indeed")).job_id
    current = job_store.save(make_job(title="Current Result", url="https://jobs.example.com/current")).job_id
    store = MatchStore(conn, clock=clock)
    for job_id, version in [(old, "old"), (current, "current")]:
        store.save(MatchRecord(job_id, version, 90, "alert", "strong", None, (), (), True))
    queries = DashboardQueries(conn, match_version="current")
    assert [row.job_id for row in queries.matches(("alert",), clock() - timedelta(days=7))] == [current]
    assert queries.count_matches(("alert",), clock() - timedelta(days=7)) == 1
    assert queries.match_sources(clock() - timedelta(days=7)) == ["greenhouse"]


def test_strong_matches_show_an_unverified_pay_warning(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    job_id = job_store.save(make_job(title="Role with undisclosed pay", posted_at=clock())).job_id
    MatchStore(conn, clock=clock).save(
        MatchRecord(job_id, "1", 88, "alert", "salary_unverified", None, (), ("Pay is unverified",), True)
    )

    page = client.get("/matches?show=alert").text
    assert "Role with undisclosed pay" in page
    assert '<span class="chip">Pay unverified</span>' in page


def test_fair_matches_label_title_only_listings_instead_of_showing_a_score(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    job_id = job_store.save(
        make_job(title="Backend Engineer with title only", description="", posted_at=clock())
    ).job_id
    MatchStore(conn, clock=clock).save(
        MatchRecord(job_id, "1", 55, "digest", "unread", None, ("Title matches your target role",), (), False)
    )

    page = client.get("/matches?show=digest").text
    assert "Backend Engineer with title only" in page
    assert '<span class="chip">Title only</span>' in page
    assert "Description unavailable" in page
    assert ">55<" not in page
    assert "Backend Engineer with title only" not in client.get("/matches?show=alert").text


def test_rediscovered_old_job_is_hidden_from_matches(
    conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    job = job_store.save(make_job(posted_at=clock() - timedelta(days=30))).job_id
    MatchStore(conn, clock=clock).save(MatchRecord(job, "current", 99, "alert", "strong", None, (), (), True))
    queries = DashboardQueries(conn, match_version="current")
    assert queries.count_matches(("alert",), clock() - timedelta(days=7)) == 0
    assert queries.matches(("alert",), clock() - timedelta(days=7)) == []


def test_known_closed_jobs_drop_out_of_matches_without_erasing_saved_scores(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    job_id = job_store.save(make_job(title="Closure regression listing", posted_at=clock())).job_id
    match(conn, clock, job_id, 85, "alert")
    assert "Closure regression listing" in client.get("/matches").text
    job_store.record_availability(job_id, closed=True)
    assert "Closure regression listing" not in client.get("/matches").text
    assert MatchStore(conn).get(job_id) is not None


def test_newly_found_sort_uses_discovery_time_not_publication_or_score(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    first = job_store.save(make_job(posted_at=clock(), title="First discovery")).job_id
    match(conn, clock, first, 100, "alert")
    clock.advance(120)
    latest = job_store.save(
        make_job(
            posted_at=clock() - timedelta(hours=1),
            title="Latest discovery",
            url="https://boards.greenhouse.io/acme/jobs/222",
        )
    ).job_id
    match(conn, clock, latest, 71, "digest")
    page = client.get("/matches?sort=found").text
    assert page.index("Latest discovery") < page.index("First discovery")
    assert "2 found in the last hour" in page


def test_shine_source_filter_links_to_shine_when_freehire_found_it_first(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    job = make_job(
        source="freehire",
        title="Backend Engineer",
        url="https://freehire.me/api/v1/go/sample",
        posted_at=clock(),
    )
    first = job_store.save(job)
    shine_url = "https://www.shine.com/jobs/backend-engineer/acme/501"
    related = job_store.save(make_job(source="shine", url=shine_url, title=job.title, posted_at=clock()))
    assert first.job_id == related.job_id and not related.is_new
    match(conn, clock, first.job_id, 77, "digest")

    page = client.get("/matches?source=shine").text
    assert '<option value="shine" selected>shine</option>' in page
    assert 'href="https://shine.com/jobs/backend-engineer/acme/501"' in page
    assert page.count(f'id="job-{first.job_id}"') == 1

    listings = client.get("/sources/listings?source=shine").text
    assert 'href="https://shine.com/jobs/backend-engineer/acme/501"' in listings
    assert listings.count(f'id="job-{first.job_id}"') == 1
    assert "Fair match" in listings


def test_source_listings_show_filtered_and_unscored_jobs(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    def save(title: str, number: int, *, age: int = 0, source: str = "shine") -> str:
        return job_store.save(
            make_job(
                title=title,
                source=source,
                url=f"https://jobs.example/{number}",
                posted_at=clock() - timedelta(days=age),
            )
        ).job_id

    hidden = save("Senior Data Engineer", 1)
    pending = save("Platform Support Associate", 2)
    save("Month-old Security Analyst", 3, age=30)
    closed = save("Closed Systems Administrator", 4)
    save("Other Source Director", 5, source="indeed")
    job_store.record_availability(closed, closed=True)
    MatchStore(conn, clock=clock).save(
        MatchRecord(hidden, "1", 0, "hide", "seniority", "Requires 5 years of experience", (), (), False)
    )

    response = client.get("/sources/listings?source=shine")
    assert response.status_code == 200
    page = response.text
    assert '<option value="shine" selected>shine</option>' in page
    assert (
        f'id="job-{hidden}"' in page and "Requires 5 years of experience" in page and "Filtered out" in page
    )
    assert f'id="job-{pending}"' in page and "Not scored" in page
    assert "Month-old Security Analyst" not in page
    assert "Closed Systems Administrator" not in page
    assert "Other Source Director" not in page

    page = client.get("/matches?source=shine").text
    assert '<option value="shine" selected>shine</option>' in page
    assert 'href="/sources/listings?source=shine"' in page
    assert "Senior Data Engineer" not in page


def test_today_filters_distinguish_discovery_from_publication(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    yesterday = local_day_start(clock()) - timedelta(seconds=1)
    found = job_store.save(make_job(title="Yesterday's listing found today", posted_at=yesterday)).job_id
    posted = job_store.save(
        make_job(title="Published today", url="https://jobs.example/today", posted_at=clock())
    ).job_id
    match(conn, clock, found, 84, "digest")
    match(conn, clock, posted, 90, "alert")
    ChatStore(conn, clock=clock).set_job_status(posted, JobStatus.APPLY)

    page = client.get("/matches?today=found&answer=any").text
    assert f"job-{found}" in page and f"job-{posted}" in page
    page = client.get("/matches?today=posted&answer=any").text
    assert f"job-{found}" not in page and f"job-{posted}" in page
    assert "today=posted" in page


def test_search_terms_can_span_company_and_title_in_any_order(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    good = job_store.save(make_job(title="Software Engineer", company="Example Systems", posted_at=clock()))
    other = job_store.save(
        make_job(
            title="Software Engineer",
            company="Another Inc",
            url="https://jobs.example/other",
            posted_at=clock(),
        )
    )
    for job in (good, other):
        match(conn, clock, job.job_id, 85, "alert")

    page = client.get("/matches", params={"q": "Systems Engineer Software"}).text
    assert f'id="job-{good.job_id}"' in page
    assert f'id="job-{other.job_id}"' not in page
    assert f'id="job-{good.job_id}"' not in client.get("/matches", params={"q": "Systems %"}).text


def test_live_revision_updates_when_older_match_is_hidden_or_documents_are_ready(
    client: TestClient, conn: sqlite3.Connection, job_store: JobStore, clock: FakeClock
) -> None:
    older = job_store.save(make_job(title="Older match", posted_at=clock())).job_id
    match(conn, clock, older, 81, "digest")
    clock.advance(1)
    newer = job_store.save(
        make_job(title="Newer match", url="https://jobs.example/another", posted_at=clock())
    ).job_id
    match(conn, clock, newer, 88, "alert")
    revision = client.get("/matches/revision").json()
    clock.advance(1)
    match(conn, clock, older, 20, "hide")
    next_revision = client.get("/matches/revision").json()
    assert next_revision != revision

    DocumentStore(conn, clock=clock).save(DocumentRecord(newer, "1", "resume.pdf", "letter.pdf"))
    assert client.get("/matches/revision").json() != next_revision
    body = client.get("/matches").text
    assert f'href="/applications/{newer}/resume.pdf"' in body
    assert f'href="/applications/{newer}/cover-letter.pdf"' in body
    assert f'href="/applications/{older}/resume.pdf"' not in body
