"""``python -m sarthi`` runs the same CLI as the ``sarthi`` command (Windows Smart App Control blocks the .exe)."""

import runpy
import sys

import pytest
from rich.text import Text


def test_python_m_sarthi_runs_the_cli(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["sarthi", "--help"])
    with pytest.raises(SystemExit) as done:
        runpy.run_module("sarthi", run_name="__main__")
    assert done.value.code == 0
    out = Text.from_ansi(capsys.readouterr().out).plain
    assert "Usage: sarthi" in out and "run" in out
