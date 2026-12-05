"""The test time-scale factor, in a module with no ``conftest`` import.

Test helpers that a serve subprocess imports (``db_support`` and the support modules built on it) must not import
``conftest``: the subprocess has no ``tests/`` directory on ``sys.path``, so ``conftest`` fails there on its own
top-level imports and the server exits before it answers.
"""

from __future__ import annotations

import math
import os


def time_scale() -> float:
    """Factor for test thresholds and timeouts that measure the environment's speed.

    ``LOOPER_TEST_TIME_SCALE`` (a float, default 1.0, never below 1.0) stretches only bounds that a slower runner can
    exceed without the code under test being wrong: client read timeouts, whole-test deadlines, and the sleep and gap
    of a loop-starvation check together. A threshold that is the behaviour under test must not use it.
    """
    try:
        value = float(os.environ.get("LOOPER_TEST_TIME_SCALE", "1"))
    except ValueError:
        return 1.0
    return max(value, 1.0) if math.isfinite(value) else 1.0
