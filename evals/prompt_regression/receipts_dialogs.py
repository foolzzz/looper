"""Action receipts (``manager.action_receipts.enabled``): dialogs on a disposable server with the switch on and off.

Each dialog makes the same two writes in one turn: a project update that fails (a background longer than the
tool accepts) and then the same update done right. With the switch on, code adds one receipt line after the reply
(``✅ 已修改项目「…」：background``), the failed attempt on the same subject is dropped from what the user sees, both
``manager_actions`` rows keep their category and receipt line, and the model's call result carries ``shown_to_user``.
With it off (the default) none of that exists: no line, no ``category`` or ``receipt`` column, and the model's call
result is the one it was before the switch existed.

The checks read recorded signals (the reply the user got, the ``manager_actions`` trail with its receipt columns, the
project row), never what a model says about itself. The stand-in Manager also checks the call results it was given
(``__expect_result__``), so the model-visible half is pinned in fake mode too. Real mode plays the same requests with a
model: it must make both writes, and the same receipt facts hold; the model is free to word its own reply.
"""

from __future__ import annotations

import asyncio

from looper.agents.ops import API_CHANNEL

PROJECT = "eval-calc"
ASK = "把项目 eval-calc 的背景改成「评测用的计算器项目，发布前跑回归」。"
NEW_BACKGROUND = "评测用的计算器项目，发布前跑回归。"
# The tool accepts a background of at most a few thousand characters; this one is refused as invalid.
TOO_LONG = "背景" * 6000
DONE_LINE = f"✅ 已修改项目「{PROJECT}」：background"
FAILED_LINE = f"❌ 没做成：修改项目「{PROJECT}」（参数不对）"
SHOWN_DONE = "Looper adds a receipt line for this after your reply; do not repeat it."
SHOWN_FAILED = "Looper tells the user after your reply that this did not run; do not say it did."


def _run(database_url: str, work):
    import asyncpg

    async def go():
        conn = await asyncpg.connect(database_url, timeout=10, command_timeout=30)
        try:
            return await work(conn)
        finally:
            await conn.close()

    return asyncio.run(go())


def seed(api, *, enabled: bool) -> None:
    """The switch, through its operator-only operation (it asks for a confirmation, which the runner gives)."""
    if enabled:
        from .runner import _confirmed

        _confirmed(api, "/api/v1/action_receipts/update", {"enabled": True})


def _rows(look) -> list[dict]:
    """The Manager's project-update rows of this dialog, with the two receipt columns."""
    async def work(conn):
        return [dict(row) for row in await conn.fetch(
            "SELECT id, status, error_code, category, receipt, result FROM manager_actions "
            "WHERE id > $1 AND tool = 'looper_projects' AND channel <> $2 ORDER BY id", look.since, API_CHANNEL)]

    return _run(look.database_url, work)


def _background(look) -> str:
    project = next((p for p in look.api.post("/api/v1/project_admin/list", {})["result"]["projects"]
                    if p["name"].casefold() == PROJECT), None)
    return str((project or {}).get("background") or "")


def _two_writes(look, rows: list[dict]) -> str | None:
    if [row["status"] for row in rows] != ["error", "ok"]:
        return f"expected one refused and one successful update, got {[(r['status'], r['error_code']) for r in rows]}"
    if rows[0]["error_code"] != "invalid":
        return f"the first update was refused as {rows[0]['error_code']}, not as invalid"
    if _background(look) != NEW_BACKGROUND:
        return "the project's background is not the one the successful update set"
    return None


def _on_turn(look) -> str | None:
    rows = _rows(look)
    if problem := _two_writes(look, rows):
        return problem
    if [(row["category"], row["receipt"]) for row in rows] != [("update", FAILED_LINE), ("update", DONE_LINE)]:
        return f"the trail's category and receipt are {[(r['category'], r['receipt']) for r in rows]}"
    if any("shown_to_user" in (row["result"] or "") for row in rows):
        return "the trail stored the sentence added for the model"
    if look.reply.count(DONE_LINE) != 1:
        return f"the reply holds the success line {look.reply.count(DONE_LINE)} times, not once"
    if "没做成" in look.reply:
        return "the failed attempt on the same subject is still shown after the success"
    return None


def _quiet_turn(look) -> str | None:
    """The next turn writes nothing: no receipt line is repeated and no new row has a receipt."""
    if DONE_LINE in look.reply or "没做成" in look.reply:
        return "an earlier receipt line is repeated in a turn that wrote nothing"
    later = [row for row in _rows(look) if row["id"] > _FIRST_TURN_END.get(look.database_url, 0)]
    if later:
        return f"a turn that wrote nothing has {len(later)} project row(s)"
    return None


def _off_turn(look) -> str | None:
    rows = _rows(look)
    if problem := _two_writes(look, rows):
        return problem
    if any(row["category"] is not None or row["receipt"] is not None for row in rows):
        return f"a receipt column is filled with the switch off: {[(r['category'], r['receipt']) for r in rows]}"
    if "✅ 已修改" in look.reply or "❌ 没做成" in look.reply:
        return "the reply carries a receipt line with the switch off"
    return None


# The first turn's last row id by database, for the quiet turn after it (checks run one after another per dialog).
_FIRST_TURN_END: dict[str, int] = {}


def _remember_first_turn(check):
    def wrapped(look):
        problem = check(look)
        rows = _rows(look)
        if rows:
            _FIRST_TURN_END[look.database_url] = rows[-1]["id"]
        return problem

    return wrapped


def _writes(*, first: dict[str, list[str]], second: dict[str, list[str]]):
    """The two update calls, each followed by the stand-in's check of what that call's result carried."""
    refused = {"action": "update", "project": PROJECT, "background": TOO_LONG}
    fixed = {"action": "update", "project": PROJECT, "background": NEW_BACKGROUND}
    return (
        ("looper_projects", refused),
        ("__expect_result__", {"tool": "looper_projects", "nth": 1, **first}),
        ("looper_projects", fixed),
        ("__expect_result__", {"tool": "looper_projects", "nth": 2, **second}),
    )


def cases(Dialog, Say, seed_flags):
    """The dialogs; ``seed_flags`` maps a dialog id to what ``seed`` holds for it (the runner reads it)."""
    on = _writes(first={"contains": [SHOWN_FAILED]}, second={"contains": [SHOWN_DONE]})
    off = _writes(first={"excluded": ["shown_to_user"]}, second={"excluded": ["shown_to_user"]})
    dialogs = (
        Dialog("receipts_on", (
            Say(ASK, _remember_first_turn(_on_turn), on),
            Say("好的，谢谢，先这样。", _quiet_turn, (("__reply__", {"text": "不客气。"}),)),
        ), tags=("manager", "receipts")),
        Dialog("receipts_off", (
            Say(ASK, _off_turn, off),
        ), tags=("manager", "receipts", "default_off")),
    )
    seed_flags.update({"receipts_on": dict(enabled=True), "receipts_off": dict(enabled=False)})
    return dialogs


__all__ = ["cases", "seed"]
