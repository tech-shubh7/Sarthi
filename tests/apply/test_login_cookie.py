"""``keeper.has_login_cookie``: is the user really still logged in to a site? (not a false logout)."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sarthi.apply import keeper


def write_cookie(data_dir: Path, name: str, host: str, *, days: int | None, persistent: bool = True) -> None:
    folder = data_dir / keeper.PROFILE_DIR / "Default"
    folder.mkdir(parents=True, exist_ok=True)
    if days is None:
        expires = 0
    else:
        when = datetime.now(UTC) + timedelta(days=days)
        expires = int((when - datetime(1601, 1, 1, tzinfo=UTC)).total_seconds() * 1_000_000)
    conn = sqlite3.connect(folder / "Cookies")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS cookies "
        "(name TEXT, host_key TEXT, expires_utc INTEGER, is_persistent INTEGER)"
    )
    conn.execute("INSERT INTO cookies VALUES (?, ?, ?, ?)", (name, host, expires, int(persistent)))
    conn.commit()
    conn.close()


def test_a_live_auth_cookie_means_signed_in(tmp_path: Path) -> None:
    write_cookie(tmp_path, "li_at", ".www.linkedin.com", days=300)
    assert keeper.has_login_cookie(tmp_path, "www.linkedin.com") is True


def test_an_expired_auth_cookie_means_signed_out(tmp_path: Path) -> None:
    write_cookie(tmp_path, "li_at", ".www.linkedin.com", days=-2)
    assert keeper.has_login_cookie(tmp_path, "www.linkedin.com") is False


def test_a_tracking_cookie_is_not_a_login(tmp_path: Path) -> None:
    write_cookie(tmp_path, "bcookie", ".linkedin.com", days=300)  # not an auth cookie
    assert keeper.has_login_cookie(tmp_path, "www.linkedin.com") is False


def test_a_cookie_for_another_site_does_not_count(tmp_path: Path) -> None:
    write_cookie(tmp_path, "li_at", ".notlinkedin.com", days=300)
    assert keeper.has_login_cookie(tmp_path, "www.linkedin.com") is False


def test_no_profile_is_not_logged_in(tmp_path: Path) -> None:
    assert keeper.has_login_cookie(tmp_path, "www.linkedin.com") is False


def test_a_site_with_no_known_auth_cookie_is_never_assumed_logged_in(tmp_path: Path) -> None:
    write_cookie(tmp_path, "whatever", ".example.com", days=300)
    assert keeper.has_login_cookie(tmp_path, "example.com") is False


@pytest.mark.parametrize("host", ["www.shine.com", "shine.com"])
def test_shine_session_cookie_counts(tmp_path: Path, host: str) -> None:
    write_cookie(tmp_path, "ppid", ".shine.com", days=360)
    assert keeper.has_login_cookie(tmp_path, host) is True
