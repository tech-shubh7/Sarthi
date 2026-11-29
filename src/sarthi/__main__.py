"""``python -m sarthi``: the same commands as ``sarthi``.

On Windows with Smart App Control on, the ``sarthi.exe`` that uv writes is unsigned and blocked
(2026-11-29, fresh install); ``uv run python -m sarthi run`` goes through the signed python.exe instead.
"""

from sarthi.cli import app

app(prog_name="sarthi")
