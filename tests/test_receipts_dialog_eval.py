"""Action receipts through the Manager dialog harness: fake mode on a disposable server, switch on and off."""

from pathlib import Path

import pytest

from evals.prompt_regression import dialogs, receipts_dialogs
from tests.db_support import DSN


def test_receipt_dialogs_are_listed_with_their_switch_shape():
    on, off = dialogs.select(["receipts_on", "receipts_off"])
    assert {"manager", "receipts"} <= set(on.tags) and "default_off" in off.tags
    assert dialogs.RECEIPT_SEEDS == {"receipts_on": {"enabled": True}, "receipts_off": {"enabled": False}}
    assert receipts_dialogs.DONE_LINE == "✅ 已修改项目「eval-calc」：background"


@pytest.mark.parametrize("case_id", ["receipts_on", "receipts_off"])
@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_receipt_dialog_passes_in_fake_mode(tmp_path: Path, case_id: str) -> None:
    case, = dialogs.select([case_id])
    result, _ = dialogs.run(mode="fake", dialogs=(case,), admin_url=str(DSN), out_dir=tmp_path,
                            agent="claude-code/opus")
    assert result["aborted"] is None
    row, = result["dialogs"]
    assert row["outcome"] == "pass", (row["problems"], [t["reply"] for t in row["turns"]])
