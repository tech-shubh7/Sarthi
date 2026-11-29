"""Windows Smart App Control blocks DuckDB's and Typst's compiled modules: only what needs them may fail.

Measured on a Windows laptop (2026-11-29): with Smart App Control on, every compiled package loads except
``_duckdb`` and ``_typst`` ("DLL load failed ... An Application Control policy has blocked this file").
"""

import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from sarthi.db.jobs import JobStore
from sarthi.db.source_state import SourceStateStore
from sarthi.documents import render
from sarthi.profile.master import MasterResume
from sarthi.queue.tasks import PermanentError, TaskQueue
from sarthi.sources import catalog
from sarthi.sources.base import SearchQuery
from sarthi.sources.ingest import Ingestor
from tests.conftest import FakeClock

POLICY = "DLL load failed while importing _{name}: An Application Control policy has blocked this file."

# Run in a fresh interpreter: the modules this test suite already imported would hide a top-level import.
BLOCKED_START = """
import sys

class Blocked:
    def find_spec(self, name, path=None, target=None):
        top = name.partition(".")[0]
        if top in {"duckdb", "typst"}:
            raise ImportError(sys.argv[2].format(name=top))
        return None

sys.meta_path.insert(0, Blocked())
from sarthi.app import build
from sarthi.config import Settings

app = build(Settings(_env_file=None, data_dir=sys.argv[1], llm_fast_models=[], llm_quality_models=[]))
app.conn.close()
assert "duckdb" not in sys.modules and "typst" not in sys.modules
print("started")
"""


def test_sarthi_starts_when_duckdb_and_typst_are_blocked(tmp_path: Path) -> None:
    result = subprocess.run(  # noqa: S603  (this interpreter, a fixed script)
        [sys.executable, "-c", BLOCKED_START, str(tmp_path), POLICY],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        cwd=Path(__file__).parent.parent,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().endswith("started")


def block(monkeypatch: pytest.MonkeyPatch, name: str, error: type[Exception] = ImportError) -> None:
    """``import name`` fails as Smart App Control makes it fail."""
    real_import = __import__

    def blocked(module: str, *args: Any, **kwargs: Any) -> Any:
        if module.partition(".")[0] == name:
            raise error(POLICY.format(name=name))
        return real_import(module, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", blocked)


async def test_a_blocked_duckdb_fails_only_the_catalog_with_a_clear_reason(
    monkeypatch: pytest.MonkeyPatch,
    job_store: JobStore,
    queue: TaskQueue,
    conn: Any,
    clock: FakeClock,
) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"generated_at": "v1"}))
    source = catalog.CatalogSource("snapshot.parquet", "https://m.example/manifest.json", transport=transport)
    states = SourceStateStore(conn, clock=clock)
    block(monkeypatch, "duckdb")

    with pytest.raises(PermanentError, match="Smart App Control blocked") as raised:  # not retried forever
        await Ingestor(job_store, queue, states).run(source, SearchQuery(roles=("Nurse",), countries=("GB",)))

    assert "run Sarthi in WSL or Docker" in str(raised.value)
    state = states.get(source.name)  # what the Sources page shows
    assert state is not None
    assert state.last_error is not None
    assert "needs DuckDB, which Windows Smart App Control blocked" in state.last_error


@pytest.mark.parametrize("error", [ImportError, OSError])
def test_a_blocked_typst_is_a_render_error_with_a_clear_reason(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    block(monkeypatch, "typst", error)
    master = MasterResume(name="Asha Testperson")

    with pytest.raises(render.RenderError, match="needs Typst, which Windows Smart App Control blocked"):
        render.resume_pdf(master)
