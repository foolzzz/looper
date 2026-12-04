"""Throwaway probe: fails the first time it runs in a job, passes on the second."""

import tempfile
from pathlib import Path


def test_fails_once_then_passes() -> None:
    flag = Path(tempfile.gettempdir()) / "looper-rerun-probe-6f1d2c"
    if not flag.exists():
        flag.write_text("seen")
        raise AssertionError("probe failure on the first run")
