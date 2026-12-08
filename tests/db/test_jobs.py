from datetime import timedelta
from typing import Any

import pytest

from sarthi.db.jobs import JobStore
from sarthi.jobs.models import JobPosting
from tests.conftest import FakeClock


def make(**overrides: Any) -> JobPosting:
    data: dict[str, Any] = {
        "source": "greenhouse",
        "url": "https://boards.greenhouse.io/razorpay/jobs/1",
        "title": "Backend Engineer",
        "company": "Razorpay",
        "country_codes": ["IN"],
    }
    return JobPosting.model_validate(data | overrides)


def test_new_job_is_saved_and_read_back(job_store: JobStore) -> None:
    job = make()
    result = job_store.save(job)
    assert result.is_new
    assert job_store.get(result.job_id) == job
    assert job_store.count() == 1
    assert job_store.get("missing") is None


def test_same_link_with_tracking_params_is_the_same_job(job_store: JobStore) -> None:
    first = job_store.save(make())
    again = job_store.save(make(url="https://boards.greenhouse.io/razorpay/jobs/1/?utm_source=x&gh_src=y"))
    assert (again.job_id, again.is_new) == (first.job_id, False)
    assert job_store.sources(first.job_id) == ["https://boards.greenhouse.io/razorpay/jobs/1"]


def test_same_role_on_another_board_joins_the_first_job(job_store: JobStore) -> None:
    first = job_store.save(make())
    linkedin = job_store.save(
        make(source="linkedin", url="https://www.linkedin.com/jobs/view/42", company="Razorpay Pvt Ltd")
    )
    assert (linkedin.job_id, linkedin.is_new) == (first.job_id, False)
    assert len(job_store.sources(first.job_id)) == 2
    assert job_store.count() == 1


def test_same_role_in_another_country_is_a_different_job(job_store: JobStore) -> None:
    india = job_store.save(make())
    uk = job_store.save(make(url="https://boards.greenhouse.io/razorpay/jobs/2", country_codes=["GB"]))
    assert uk.is_new
    assert uk.job_id != india.job_id


def test_unknown_country_joins_a_recent_same_role(job_store: JobStore) -> None:
    first = job_store.save(make())
    unknown = job_store.save(make(source="freehire", url="https://freehire.me/j/9", country_codes=[]))
    assert (unknown.job_id, unknown.is_new) == (first.job_id, False)


def test_an_old_role_reposted_after_the_window_is_new(job_store: JobStore, clock: FakeClock) -> None:
    first = job_store.save(make())
    clock.advance(31 * 24 * 3600)
    later = job_store.save(make(url="https://boards.greenhouse.io/razorpay/jobs/7"))
    assert later.is_new
    assert later.job_id != first.job_id


def test_unusable_link_is_refused(job_store: JobStore) -> None:
    with pytest.raises(ValueError, match="not a usable"):
        job_store.save(make(url="https://localhost/jobs/1"))


def test_a_resolved_apply_link_replaces_the_redirect(job_store: JobStore) -> None:
    saved = job_store.save(make(apply_url="https://freehire.me/api/v1/go/backend-acme-x1"))
    job_store.set_apply_url(saved.job_id, "https://jobs.lever.co/acme/1")
    job = job_store.get(saved.job_id)
    assert job is not None and str(job.apply_url) == "https://jobs.lever.co/acme/1"
    with pytest.raises(ValueError, match="not a usable"):  # still validated: never a local address
        job_store.set_apply_url(saved.job_id, "https://localhost/apply")


def test_full_text_is_kept_compressed_and_capped(job_store: JobStore) -> None:
    long_text = "Build payment APIs. " * 2000
    result = job_store.save(make(description="Build payment APIs."), full_text=long_text)
    stored = job_store.full_text(result.job_id)
    assert stored == long_text[:12_000]
    assert job_store.get(result.job_id) is not None
    assert job_store.full_text("missing") == ""
    without = job_store.save(
        make(url="https://boards.greenhouse.io/razorpay/jobs/99", title="Other", description="")
    )
    assert job_store.full_text(without.job_id) == ""


def test_cross_board_links_to_the_same_ats_posting_are_one_job(job_store: JobStore) -> None:
    first = job_store.save(make())
    alias = job_store.save(
        make(
            source="freehire",
            title="Backend Developer",
            url="https://freehire.me/go/abc",
            apply_url="https://company.example/careers?gh_jid=1&utm_source=feed",
        )
    )
    assert first.is_new and not alias.is_new
    assert first.job_id == alias.job_id and job_store.count() == 1


def test_source_identifier_survives_title_and_link_changes_within_a_company(job_store: JobStore) -> None:
    first = job_store.save(make(source="board", source_job_id="42", url="https://board.example/j/one"))
    edited = job_store.save(
        make(
            source="board",
            source_job_id="42",
            url="https://board.example/j/two",
            title="Engineer II",
        )
    )
    separate = job_store.save(
        make(
            source="board",
            source_job_id="42",
            url="https://board.example/j/three",
            company="Other company",
        )
    )
    assert edited.job_id == first.job_id and not edited.is_new
    assert separate.is_new and separate.job_id != first.job_id


def test_shine_preserves_distinct_listing_ids_for_the_same_role(job_store: JobStore) -> None:
    first = job_store.save(make(source="shine", url="https://www.shine.com/jobs/backend-engineer/acme/891"))
    second = job_store.save(make(source="shine", url="https://www.shine.com/jobs/backend-engineer/acme/892"))
    duplicate = job_store.save(
        make(source="shine", url="https://shine.com/jobs/backend-developer/new-acme-slug/891")
    )
    assert first.is_new and second.is_new
    assert first.job_id != second.job_id
    assert duplicate.job_id == first.job_id and not duplicate.is_new


def test_fresh_shine_listing_is_distinct_from_a_stale_fuzzy_posting(
    job_store: JobStore, clock: FakeClock
) -> None:
    stale = job_store.save(make(source="freehire", posted_at=clock() - timedelta(days=3)))
    fresh = job_store.save(
        make(source="shine", url="https://www.shine.com/jobs/backend-engineer/acme/442", posted_at=clock()),
        published_since=clock() - timedelta(hours=36),
    )
    assert fresh.is_new and fresh.job_id != stale.job_id
    assert job_store.sources(stale.job_id) == ["https://boards.greenhouse.io/razorpay/jobs/1"]


def test_latest_search_repairs_a_legacy_fuzzy_shine_alias_without_aging_it_again(
    job_store: JobStore, clock: FakeClock
) -> None:
    old = job_store.save(make(source="freehire", posted_at=clock() - timedelta(days=3)))
    shine = make(
        source="shine", url="https://www.shine.com/jobs/backend-engineer/acme/443", posted_at=clock()
    )
    first_seen = clock()
    assert job_store.save(shine).job_id == old.job_id
    clock.advance(3600)
    cutoff = clock() - timedelta(hours=36)
    fixed = job_store.save(shine, published_since=cutoff)
    assert fixed.is_new and fixed.job_id != old.job_id
    assert job_store.first_seen_at(fixed.job_id) == first_seen
    assert len(job_store.sources(old.job_id)) == 1
    same_id = make(
        source="shine", url="https://shine.com/jobs/backend-developer/updated-slug/443", posted_at=clock()
    )
    assert job_store.save(same_id, published_since=cutoff).job_id == fixed.job_id


def test_confirmed_shine_alias_keeps_the_same_job_even_when_its_date_is_older(
    job_store: JobStore, clock: FakeClock
) -> None:
    url = "https://www.shine.com/jobs/engineer/acme/444"
    saved = job_store.save(make(apply_url=url, posted_at=clock() - timedelta(days=3)))
    seen = job_store.save(
        make(source="shine", url=url, posted_at=clock()), published_since=clock() - timedelta(hours=36)
    )
    assert not seen.is_new and seen.job_id == saved.job_id


def test_recent_linkedin_role_is_not_lost_under_old_indeed_date(
    job_store: JobStore, clock: FakeClock
) -> None:
    old = job_store.save(make(source="indeed", posted_at=clock() - timedelta(days=3)))
    job = make(source="linkedin", url="https://linkedin.com/jobs/view/123456", posted_at=clock())
    assert job_store.save(job).job_id == old.job_id
    cutoff = clock() - timedelta(hours=36)
    new = job_store.save(job, published_since=cutoff)
    assert new.is_new and new.job_id != old.job_id
    assert job_store.save(job, published_since=cutoff).job_id == new.job_id


def test_distinct_employer_requisitions_survive_same_title_even_with_an_aggregator_alias(
    job_store: JobStore,
) -> None:
    aggregated = job_store.save(make(source="indeed", url="https://indeed.com/viewjob?jk=key"))
    first = job_store.save(make(source="amd", url="https://careers.amd.com/careers-home/jobs/10"))
    second = job_store.save(make(source="amd", url="https://careers.amd.com/careers-home/jobs/11"))
    repeated = job_store.save(
        make(source="amd", url="https://careers.amd.com/careers-home/jobs/11?utm_source=x")
    )
    assert first.job_id == aggregated.job_id and not first.is_new
    assert second.is_new and first.job_id != second.job_id
    assert repeated.job_id == second.job_id and not repeated.is_new


def test_employer_copy_repairs_an_aggregator_preview_when_title_company_and_time_agree(
    job_store: JobStore, clock: FakeClock
) -> None:
    first = job_store.save(
        make(
            source="startup-jobs",
            url="https://startup.jobs/backend-1",
            description_complete=False,
            posted_at=clock(),
        )
    )
    employer = make(
        posted_at=clock(), employer_posted_at=clock(), description="Build backend services. " * 25
    )
    saved = job_store.save(employer)
    assert saved.job_id == first.job_id
    assert saved.description_updated
    assert job_store.full_text(first.job_id) == employer.description.strip()
    assert job_store.get(first.job_id).employer_posted_at == clock()  # type: ignore[union-attr]
    assert job_store.count() == 1


def test_exact_employer_requisition_corrects_the_aggregator_publication_date(
    job_store: JobStore, clock: FakeClock
) -> None:
    official = make(posted_at=clock(), employer_posted_at=clock())
    aggregated = make(
        source="indeed",
        url="https://indeed.com/viewjob?jk=99",
        apply_url=official.url,
        posted_at=clock() - timedelta(days=1),
    )
    first = job_store.save(aggregated)
    updated = job_store.save(official)
    assert updated.job_id == first.job_id
    assert updated.publication_updated
    job = job_store.get(first.job_id)
    assert job is not None and job.employer_posted_at == clock() and job.posted_at == clock()
    assert job_store.count() == 1
