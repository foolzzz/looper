"""Prove the per-test watchdog fails and names a test that runs past its own limit.

The case deliberately sleeps, so it is skipped in every normal run; the CI
reliability change runs it once with ``LOOPER_RUN_TIMEOUT_PROBE=1`` and checks
that pytest reports this node id as timed out instead of hanging the shard.
"""

from __future__ import annotations

import os
import time

import pytest

pytestmark = pytest.mark.timeout_probe


@pytest.mark.skipif(
    os.environ.get("LOOPER_RUN_TIMEOUT_PROBE") != "1",
    reason="deliberately overruns its timeout; set LOOPER_RUN_TIMEOUT_PROBE=1 to run the probe",
)
@pytest.mark.timeout(2, method="thread")
def test_timeout_watchdog_names_the_overrunning_test() -> None:
    time.sleep(30)
