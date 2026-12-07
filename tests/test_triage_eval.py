"""The event triage turn eval: its zone helper and judge, and every case in fake mode on a disposable server."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from evals.prompt_regression import triage_eval as eval_
from tests.db_support import DSN

CASES = {case.id: case for case in eval_.CASES}


@pytest.mark.parametrize("hour", range(24))
def test_the_midday_zone_puts_the_delivery_layer_outside_its_quiet_hours(hour: int) -> None:
    now = datetime(2026, 12, 4, hour, 30, tzinfo=timezone.utc)
    local = now.astimezone(ZoneInfo(eval_._midday_zone(now)))
    assert local.hour == 12, local


def _found(states, *, runs=1, messages=1, prompt="[TRIAGE] x " + eval_.FENCE, stored=None, text=eval_.MESSAGE_REPLY):
    return {"events": [{"state": s, "reason": r} for s, r in states],
            "runs": [{"input_text": prompt}] * runs,
            "messages": [{"method": "+messages-send", "target": eval_.OPERATOR, "text": text}] * messages,
            "stored": [{"category": "important"}] * len(states) if stored is None else stored}


def test_the_judge_accepts_each_cases_expected_records_and_names_every_deviation() -> None:
    message = CASES["triage_message"]
    assert eval_.problems_of(message, _found([("delivered", None)]), fake=True) == []
    # Each deviation is named: the wrong end, no turn, a second message, an unfenced event, an altered text, a lost event.
    assert any("ended as" in p for p in eval_.problems_of(message, _found([("fallback", "empty_reply")]), fake=True))
    assert any("turn(s)" in p for p in eval_.problems_of(message, _found([("delivered", None)], runs=0), fake=True))
    assert any("message(s)" in p for p in eval_.problems_of(message, _found([("delivered", None)], messages=2), fake=True))
    assert any("untrusted fence" in p for p in eval_.problems_of(message, _found([("delivered", None)], prompt="[TRIAGE]"), fake=True))
    assert any("not the Manager's reply" in p for p in eval_.problems_of(message, _found([("delivered", None)], text="x"), fake=True))
    assert any("stored events" in p for p in eval_.problems_of(message, _found([("delivered", None)], stored=[{"category": "digest"}]), fake=True))
    off = CASES["triage_off"]
    assert eval_.problems_of(off, _found([("fallback", "off")], runs=0, messages=0), fake=True) == []
    assert any("switch off" in p for p in eval_.problems_of(off, _found([("fallback", "off")], runs=1, messages=0), fake=True))
    silent = CASES["triage_no_reply"]
    assert eval_.problems_of(silent, _found([("skipped", "manager_silent")], messages=0), fake=True) == []
    assert any("message(s)" in p for p in eval_.problems_of(silent, _found([("skipped", "manager_silent")], messages=1), fake=True))


def test_a_real_model_may_send_once_or_stay_silent_but_never_both() -> None:
    message = CASES["triage_message"]
    assert eval_.problems_of(message, _found([("delivered", None)], text="any wording"), fake=False) == []
    assert eval_.problems_of(message, _found([("skipped", "manager_silent")], messages=0), fake=False) == []
    assert eval_.problems_of(message, _found([("skipped", "manager_silent")], messages=1), fake=False)
    assert eval_.problems_of(message, _found([("fallback", "empty_reply")], messages=0), fake=False)
    assert eval_.problems_of(message, _found([("delivered", None)], messages=0), fake=False)


def test_the_cases_cover_the_switch_the_reply_contract_the_failure_and_the_cap() -> None:
    assert set(CASES) == {"triage_off", "triage_message", "triage_no_reply", "triage_invalid_reply",
                          "triage_turn_failed", "triage_daily_cap"}
    assert CASES["triage_off"].enabled is False and CASES["triage_off"].expect_turns == 0
    cap = CASES["triage_daily_cap"]
    assert cap.max_turns == 2 and len(cap.batches) == 3 and cap.expect_states[-1] == ("fallback", "daily_cap")
    assert eval_.REAL_CASES == ("triage_message",)


def test_real_mode_refuses_without_a_cap_a_budget_and_a_ledger(tmp_path: Path) -> None:
    with pytest.raises(eval_.EvalError, match="finite positive total cap"):
        eval_.run(mode="real", admin_url="unused", out_dir=tmp_path, cases=(CASES["triage_message"],))
    with pytest.raises(eval_.EvalError, match="spend ledger"):
        eval_.run(mode="real", admin_url="unused", out_dir=tmp_path, cases=(CASES["triage_message"],),
                  total_cap_usd=2.0, case_budget_usd=0.5)


@pytest.mark.parametrize("case_id", [case.id for case in eval_.CASES])
@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_every_triage_case_passes_in_fake_mode(tmp_path: Path, case_id: str) -> None:
    result, _ = eval_.run(mode="fake", admin_url=str(DSN), out_dir=tmp_path, cases=(CASES[case_id],))
    (row,) = result["cases"]
    assert row["outcome"] == "pass", row["problems"]


def test_a_message_to_any_chat_but_the_operators_direct_chat_fails_every_case() -> None:
    for case in CASES.values():
        found = {**_found([], runs=0, messages=0, stored=[]), "elsewhere": [{"target": "oc_evalsourcegroup"}]}
        found["events"] = [{"state": s, "reason": r} for s, r in case.expect_states]
        found["stored"] = [{"category": "important"}] * len(case.expect_states)
        assert any("other than the operator" in p for p in eval_.problems_of(case, found, fake=True)), case
