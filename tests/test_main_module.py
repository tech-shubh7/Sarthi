"""``python -m sarthi`` runs the same CLI as the ``sarthi`` command (Windows Smart App Control blocks the .exe)."""

import runpy
import sys
from pathlib import Path

import pytest
from filelock import FileLock
from rich.text import Text
from typer.testing import CliRunner

from sarthi import cli
from sarthi.config import Settings


def test_python_m_sarthi_runs_the_cli(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["sarthi", "--help"])
    with pytest.raises(SystemExit) as done:
        runpy.run_module("sarthi", run_name="__main__")
    assert done.value.code == 0
    out = Text.from_ansi(capsys.readouterr().out).plain
    assert "Usage: sarthi" in out and "run" in out


@pytest.mark.parametrize("args", [("run",), ("catchup",), ("login", "linkedin")])
def test_commands_that_own_the_worker_refuse_an_active_data_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    settings = Settings(_env_file=None, data_dir=tmp_path)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    with FileLock(tmp_path / "worker.lock"):
        result = CliRunner().invoke(cli.app, list(args))
    assert result.exit_code == 1
    assert "Sarthi data folder is in use" in result.output
