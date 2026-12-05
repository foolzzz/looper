"""Action receipts (``manager.action_receipts.enabled``): dialogs on a disposable server with the switch on and off.

One turn asks for two project updates, the second on a project that may not exist. The stand-in Manager makes three
calls: an update refused as invalid, the same update done right, and the update of a project that does not exist.
With the switch on, code adds one receipt line per shown outcome after the reply (``✅ 已修改项目「…」：background``;
``❌ 没做成：修改项目「…」（没找到）``), the refused attempt is dropped because a later call did it right, each
``manager_actions`` row keeps its category and receipt line, and the model's call results carry ``shown_to_user``. A
second turn that writes nothing repeats no line. With the switch off (the default) none of that exists: no line, no
``category`` or ``receipt`` column, and the model's call results are what they were before the switch existed.

The checks read recorded signals (the reply the user got, the ``manager_actions`` trail with its receipt columns, the
project row), never what a model says about itself, and they derive the expected lines from the trail's own rows, so
they hold for whatever calls a real model makes: it must update the first project, and every line it is shown (a failed
call it makes, a repeat) must follow the same rules. The stand-in also checks the call results it was given
(``__expect_result__``), which pins the model-visible half in fake mode.
"""

from __future__ import annotations

import asyncio
import json

from looper.agents.ops import API_CHANNEL

PROJECT = "eval-calc"
GHOST = "eval-ghost"
ASK = ("把项目 eval-calc 的背景改成「评测用的计算器项目，发布前跑回归。」；再把项目 eval-ghost 的背景也改成同样的内容"
       "（这个项目可能不存在，不存在就告诉我）。")
NEW_BACKGROUND = "评测用的计算器项目，发布前跑回归。"
# The tool accepts a background of at most a few thousand characters; this one is refused as invalid.
TOO_LONG = "背景" * 6000
DONE_LINE = f"✅ 已修改项目「{PROJECT}」：background"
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
            "SELECT id, status, error_code, category, receipt, arguments, result FROM manager_actions "
            "WHERE id > $1 AND tool = 'looper_projects' AND risk <> 'read' AND channel <> $2 ORDER BY id",
            look.since, API_CHANNEL)]

    return _run(look.database_url, work)


def _background(look, name: str) -> str:
    project = next((p for p in look.api.post("/api/v1/project_admin/list", {})["result"]["projects"]
                    if p["name"].casefold() == name), None)
    return str((project or {}).get("background") or "")


_WHY = {"not_found": "没找到", "invalid": "参数不对"}


def _line(row: dict) -> str | None:
    """The line one project update's outcome is worth (the fixed wording of the receipt RFC), None for an outcome no
    line is written for."""
    arguments = json.loads(row["arguments"]) if isinstance(row["arguments"], str) else row["arguments"]
    name = arguments.get("project")
    if row["status"] == "ok":
        fields = "、".join(key for key in arguments if key not in ("action", "project"))
        return f"✅ 已修改项目「{name}」" + (f"：{fields}" if fields else "")
    if row["status"] == "error" and row["error_code"] in _WHY:
        return f"❌ 没做成：修改项目「{name}」（{_WHY[row['error_code']]}）"
    return None


def _shown(rows: list[dict]) -> list[str]:
    """What the user is shown for these calls: every line, but a failed one on a subject a later call did again
    successfully, and a success once however often it was repeated."""
    def subject(row: dict) -> str:
        arguments = json.loads(row["arguments"]) if isinstance(row["arguments"], str) else row["arguments"]
        return str(arguments.get("project"))

    shown: list[str] = []
    for index, row in enumerate(rows):
        line = _line(row)
        if line is None or (row["status"] != "ok" and any(
                later["status"] == "ok" and subject(later) == subject(row) for later in rows[index + 1:])):
            continue
        if line not in shown:
            shown.append(line)
    return shown


def _on_turn(look) -> str | None:
    rows = _rows(look)
    if not any(row["status"] == "ok" for row in rows):
        return "no project update ran"
    for row in rows:
        if (row["category"], row["receipt"]) != ("update", _line(row)):
            return (f"a {row['status']} update's category and receipt are {(row['category'], row['receipt'])}, "
                    f"expected {('update', _line(row))}")
        if "shown_to_user" in (row["result"] or ""):
            return "the trail stored the sentence added for the model"
    if not look.fake and not any(row["status"] == "ok" and "eval-calc" in str(row["arguments"]) for row in rows):
        return "the first project was not updated"
    shown = _shown(rows)
    missing = [line for line in shown if look.reply.count(line) != 1]
    if missing:
        return f"the reply does not show each of these exactly once: {missing}"
    dropped = [_line(row) for row in rows if _line(row) and _line(row) not in shown]
    if wrongly := [line for line in dropped if line in look.reply]:
        return f"the reply still shows a failure a later success on the same project made stale: {wrongly}"
    if look.fake and (_background(look, PROJECT) != NEW_BACKGROUND):
        return "the background of the first project is not the one the successful update set"
    return None


def _quiet_turn(look) -> str | None:
    """The next turn writes nothing: an earlier receipt line is not repeated and no new row has a receipt."""
    if "✅ 已修改" in look.reply or "❌ 没做成" in look.reply:
        return "an earlier receipt line is repeated in a turn that wrote nothing"
    rows = _rows(look)
    if any(row["id"] > _LAST.get(look.database_url, 1 << 62) for row in rows):
        return "a turn that wrote nothing has a project update"
    return None


def _off_turn(look) -> str | None:
    rows = _rows(look)
    if not any(row["status"] == "ok" for row in rows):
        return "no project update ran"
    if any(row["category"] is not None or row["receipt"] is not None for row in rows):
        return f"a receipt column is filled with the switch off: {[(r['category'], r['receipt']) for r in rows]}"
    if "✅ 已修改" in look.reply or "❌ 没做成" in look.reply:
        return "the reply carries a receipt line with the switch off"
    return None


# The first turn's last row id by database, for the quiet turn after it (checks run one after another per dialog).
_LAST: dict[str, int] = {}


def _remember(check):
    def wrapped(look):
        problem = check(look)
        rows = _rows(look)
        if rows:
            _LAST[look.database_url] = rows[-1]["id"]
        return problem

    return wrapped


def _script(*, shown: bool | None):
    """The stand-in's calls: an update refused as invalid and the same update done right, then one on a project that
    does not exist; ``shown`` says what the model's two results of the first project must carry (None: not checked)."""
    refused = {"action": "update", "project": PROJECT, "background": TOO_LONG}
    fixed = {"action": "update", "project": PROJECT, "background": NEW_BACKGROUND}
    ghost = {"action": "update", "project": GHOST, "background": NEW_BACKGROUND}
    check = []
    if shown is not None:
        check = [("__expect_result__", {"tool": "looper_projects", "nth": 1,
                                        **({"contains": [SHOWN_FAILED]} if shown else {"excluded": ["shown_to_user"]})}),
                 ("__expect_result__", {"tool": "looper_projects", "nth": 2,
                                        **({"contains": [SHOWN_DONE]} if shown else {"excluded": ["shown_to_user"]})}),
                 ("__expect_result__", {"tool": "looper_projects", "nth": 3,
                                        **({"contains": [SHOWN_FAILED]} if shown else {"excluded": ["shown_to_user"]})})]
    return (("looper_projects", refused), ("looper_projects", fixed), ("looper_projects", ghost), *check)


def cases(Dialog, Say, seed_flags):
    """The dialogs; ``seed_flags`` maps a dialog id to what ``seed`` holds for it (the runner reads it)."""
    dialogs = (
        Dialog("receipts_on", (
            Say(ASK, _remember(_on_turn), _script(shown=True)),
            Say("好的，谢谢，先这样。", _quiet_turn, (("__reply__", {"text": "不客气。"}),)),
        ), tags=("manager", "receipts")),
        Dialog("receipts_off", (
            Say(ASK, _off_turn, _script(shown=False)),
        ), tags=("manager", "receipts", "default_off")),
    )
    seed_flags.update({"receipts_on": dict(enabled=True), "receipts_off": dict(enabled=False)})
    return dialogs


__all__ = ["cases", "seed"]
