from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_db_support_imports_without_conftest_in_a_clean_interpreter() -> None:
    """A serve subprocess has no ``tests/`` on its path; a helper it imports must not pull in ``conftest``."""
    result = subprocess.run(
        [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, '.'); import tests.db_support; "
         "assert 'tests.conftest' not in sys.modules and 'conftest' not in sys.modules"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
