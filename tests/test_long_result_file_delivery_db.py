"""Long task result file delivery: Telegram, Lark Bot, Lark CLI, graceful degradation, idempotency, DB & attention."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from looper.agents import attention
from looper.agents.bus import MessageBus
from looper.agents.channels import lark_cli
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.lark_api import LarkApi, LarkApiError
from looper.agents.channels.lark_bot import BotTransport
from looper.agents.channels.lark_cli import LarkCliError
from looper.agents.channels.lark_transport import CliTransport
from looper.agents.delivery_state import DeliveryRecord, DeliveryState, FileDeliveryStatus, TRIGGER_CHARS
from looper.agents.message import MANAGER_ADDRESS, TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType, channel_address, planner_address
from looper.agents.result_file_delivery import (
    INLINE_RESULT_THRESHOLD_CHARS,
    MAX_RESULT_FILE_BYTES,
    ResultFileSpec,
    build_result_file_spec,
    concise_notice_text,
    result_filename,
    temp_result_file,
)
from looper.agents.task_notice import Notice, NotifyChannel, NotifyTarget, TargetKind
from looper.agents.tiers.task import Task, TaskRouter
from looper.db import projects as db_projects, task_delivery as db_task_delivery, tasks as db_tasks
from tests.db_support import DSN, run_db

OPEN_ID = "ou_user123456"
BOT_ID = "ou_bot123456"
LONG_MD = "# Detailed Report\n\n" + "\n".join(f"- Finding {i}: " + ("detail " * 12) for i in range(40))
assert len(LONG_MD) > INLINE_RESULT_THRESHOLD_CHARS


def _notice_envelope(channel: str, notice: Notice, *, metadata: dict[str, Any] | None = None) -> MessageEnvelope:
    return MessageEnvelope.create(
        source=MANAGER_ADDRESS,
        target=channel_address(channel),
        message_type=MessageType.CHAT_NOTICE,
        payload=notice.payload(),
        correlation_id="corr-long-result",
        metadata=metadata or {},
    )


# --- Unit tests: threshold, filename sanitization, concise text, atomic temp file ---


def test_short_results_at_or_below_1000_chars_trigger_no_file_spec() -> None:
    for size in (0, 1, 500, TRIGGER_CHARS - 1, TRIGGER_CHARS):
        text = "a" * size
        assert build_result_file_spec(task_id="task-short1", run_no=1, title="short", result_summary=text) is None
        assert build_result_file_spec(
            task_id="task-short1", run_no=1, title="short", result_summary="ok", stored_step_summary=text
        ) is None

    over = "b" * (TRIGGER_CHARS + 1)
    spec = build_result_file_spec(task_id="task-long1", run_no=1, title="Long Report", result_summary=over)
    assert spec is not None
    assert spec.char_count == TRIGGER_CHARS + 1
    assert spec.byte_size == TRIGGER_CHARS + 1
    assert spec.filename == "task-long1-Long-Report.md"
    assert spec.source == "result_summary"


def test_result_filename_sanitizes_traversal_and_special_chars() -> None:
    name = result_filename("task-abc12345", "../../etc/passwd: <Quarterly> Report?*\n")
    assert name.startswith("task-abc12345-")
    assert name.endswith(".md")
    assert "/" not in name and "\\" not in name and ".." not in name and "\x00" not in name

    mid_dots = result_filename("task-abc12345", "Q4 / ../Report: Final?")
    assert mid_dots == "task-abc12345-Q4-Report-Final.md"

    assert result_filename("task-abc12345", "") == "task-abc12345-result.md"
    assert result_filename("task-abc12345", "///...") == "task-abc12345-result.md"
    cjk = result_filename("task-xyz99", "季度风控策略复盘报告" * 10)
    assert cjk.startswith("task-xyz99-") and cjk.endswith(".md")
    assert len(cjk.encode("utf-8")) <= 120


def test_temp_result_file_writes_verbatim_utf8_and_cleans_up_on_success_and_error() -> None:
    captured_path: Path | None = None
    sample = "# 报告\n\nVerbatim content — 100% untouched 🚀\n"
    with temp_result_file(sample, "task-t1-report.md") as path:
        captured_path = path
        assert path.exists()
        assert path.name == "task-t1-report.md"
        assert path.read_text(encoding="utf-8") == sample
        assert path.read_bytes() == sample.encode("utf-8")
    assert captured_path is not None
    assert not captured_path.exists()
    assert not captured_path.parent.exists()

    failed_path: Path | None = None
    with pytest.raises(RuntimeError, match="upload boom"):
        with temp_result_file(sample, "task-t2-report.md") as path:
            failed_path = path
            assert path.exists()
            raise RuntimeError("upload boom")
    assert failed_path is not None
    assert not failed_path.exists()
    assert not failed_path.parent.exists()


def test_lark_cli_file_commands_strictly_use_as_bot_never_user() -> None:
    up_argv = lark_cli.upload_file_command("task-1-result.md", profile="prod")
    assert "--as" in up_argv and up_argv[up_argv.index("--as") + 1] == "bot"
    assert "user" not in up_argv and "send_as_user" not in " ".join(up_argv)

    send_chat = lark_cli.send_file_command("file_v2_abc", chat_id="oc_team", idempotency_key="k1")
    assert "--as" in send_chat and send_chat[send_chat.index("--as") + 1] == "bot"
    assert "--chat-id" in send_chat and "--msg-type" in send_chat
    assert send_chat[send_chat.index("--msg-type") + 1] == "file"
    assert json.loads(send_chat[send_chat.index("--content") + 1]) == {"file_key": "file_v2_abc"}
    assert "user" not in send_chat

    send_user = lark_cli.send_file_command("file_v2_abc", user_id=OPEN_ID)
    assert "--as" in send_user and send_user[send_user.index("--as") + 1] == "bot"
    assert "--user-id" in send_user


def test_concise_notice_text_preserves_header_and_link_and_leaves_short_unchanged() -> None:
    short = "✅ 任务完成 · calc\nShort result\nhttps://looper.example/#tasks/t1"
    assert concise_notice_text(short) == short

    long_notice = "✅ 任务完成 · calc\n" + ("Line detail content.\n" * 120) + "https://looper.example/#tasks/t1"
    concise = concise_notice_text(long_notice)
    assert concise.startswith("✅ 任务完成 · calc\n")
    assert concise.endswith("https://looper.example/#tasks/t1")
    assert len(concise) <= INLINE_RESULT_THRESHOLD_CHARS + 5


# --- TaskRouter integration: short unchanged vs long attaches result_file ---


@pytest.mark.usefixtures("agent_db")
def test_task_router_attaches_result_file_only_above_1000_chars(tmp_path: Path) -> None:
    router = TaskRouter(runtime_root=tmp_path, dashboard_url="https://looper.example")
    router._bus = SimpleNamespace(publish=AsyncMock())

    short_summary = "s" * TRIGGER_CHARS
    router._tasks["task-short"] = Task(
        task_id="task-short", requirement="r", goal_id="g", work_dir=str(tmp_path), project_id="p1",
        origin_channel_id="channel-telegram", notify=NotifyTarget(TargetKind.CHAT, "42"), title="Short Task", run_no=1,
    )
    asyncio.run(router._handle_planner_status(MessageEnvelope.create(
        source=planner_address("task-short"), target=TASK_ROUTER_ADDRESS, message_type=MessageType.GOAL_STATUS,
        payload={"task_id": "task-short", "status": "completed", "run_no": 1, "summary": short_summary},
    )))
    short_notice = router._bus.publish.await_args_list[-1].args[0].payload["notice"]
    assert "result_file" not in short_notice

    router._tasks["task-long"] = Task(
        task_id="task-long", requirement="r", goal_id="g", work_dir=str(tmp_path), project_id="p1",
        origin_channel_id="channel-telegram", notify=NotifyTarget(TargetKind.CHAT, "42"), title="Long Report", run_no=1,
    )
    asyncio.run(router._handle_planner_status(MessageEnvelope.create(
        source=planner_address("task-long"), target=TASK_ROUTER_ADDRESS, message_type=MessageType.GOAL_STATUS,
        payload={"task_id": "task-long", "status": "completed", "run_no": 1, "summary": LONG_MD},
    )))
    long_notice_payload = router._bus.publish.await_args_list[-1].args[0].payload["notice"]
    assert "result_file" in long_notice_payload
    parsed = Notice.from_payload(long_notice_payload)
    assert parsed is not None and parsed.result_file is not None
    assert parsed.result_file.task_id == "task-long"
    assert parsed.result_file.filename == "task-long-Long-Report.md"
    assert parsed.result_file.char_count == len(LONG_MD)
    assert parsed.result_file.byte_size == len(LONG_MD.encode("utf-8"))


# --- Telegram channel tests ---


class _FakeTelegramBot:
    def __init__(self, *, doc_error: Exception | None = None) -> None:
        self.messages: list[dict[str, Any]] = []
        self.documents: list[dict[str, Any]] = []
        self.doc_error = doc_error

    async def send_message(self, **kwargs: Any) -> Any:
        self.messages.append(kwargs)
        return SimpleNamespace(message_id=100 + len(self.messages))

    async def send_document(self, **kwargs: Any) -> Any:
        if self.doc_error is not None:
            raise self.doc_error
        doc = kwargs["document"]
        raw = doc.read()
        self.documents.append({
            "chat_id": kwargs["chat_id"],
            "filename": kwargs.get("filename"),
            "message_thread_id": kwargs.get("message_thread_id"),
            "bytes": raw,
        })
        return SimpleNamespace(message_id=500 + len(self.documents))


def _telegram_adapter(bot: _FakeTelegramBot) -> Any:
    pytest.importorskip("telegram")
    from looper.agents.channels.telegram import TelegramChannelAdapter

    adapter = TelegramChannelAdapter(
        bot_token="123456:SECRET_BOT_TOKEN_XYZ",
        allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})),
    )
    adapter._app = SimpleNamespace(bot=bot)
    return adapter


def test_telegram_delivers_inline_summary_and_md_document_to_chat_and_topic() -> None:
    bot = _FakeTelegramBot()
    adapter = _telegram_adapter(bot)
    spec = build_result_file_spec(
        task_id="task-tg1", run_no=1, title="TG Report", result_summary=LONG_MD, inline_content=LONG_MD
    )
    assert spec is not None
    target = NotifyTarget(TargetKind.CHAT, "-100999", group=True)
    notice = Notice(NotifyChannel.TELEGRAM, target, f"✅ 任务完成 · TG Report\n{LONG_MD}",
                    channel_id="channel-telegram", result_file=spec)
    env = _notice_envelope("telegram", notice, metadata={"reply_route": {"chat_id": "-100999", "thread_id": "77"}})

    receipt = asyncio.run(adapter.deliver(env))
    assert receipt.success
    assert len(bot.messages) == 1
    assert bot.messages[0]["chat_id"] == -100999
    assert len(bot.messages[0]["text"]) <= INLINE_RESULT_THRESHOLD_CHARS + 50
    assert len(bot.documents) == 1
    assert bot.documents[0]["chat_id"] == -100999
    assert bot.documents[0]["filename"] == "task-tg1-TG-Report.md"
    assert bot.documents[0]["message_thread_id"] == 77
    assert bot.documents[0]["bytes"] == LONG_MD.encode("utf-8")


def test_telegram_short_result_does_not_send_document() -> None:
    bot = _FakeTelegramBot()
    adapter = _telegram_adapter(bot)
    target = NotifyTarget(TargetKind.CHAT, "7")
    notice = Notice(NotifyChannel.TELEGRAM, target, "✅ 任务完成 · short\nAll good.", channel_id="channel-telegram")
    receipt = asyncio.run(adapter.deliver(_notice_envelope("telegram", notice)))
    assert receipt.success
    assert len(bot.messages) == 1
    assert bot.documents == []


def test_telegram_document_failure_degrades_gracefully_without_leaking_token(caplog: pytest.LogCaptureFixture) -> None:
    bot = _FakeTelegramBot(doc_error=RuntimeError("sendDocument failed token=123456:SECRET_BOT_TOKEN_XYZ"))
    adapter = _telegram_adapter(bot)
    spec = build_result_file_spec(
        task_id="task-tgfail", run_no=1, title="Fail Doc", result_summary=LONG_MD, inline_content=LONG_MD
    )
    assert spec is not None
    notice = Notice(NotifyChannel.TELEGRAM, NotifyTarget(TargetKind.CHAT, "7"),
                    "✅ 任务完成 · Fail Doc\nSummary.", channel_id="channel-telegram", result_file=spec)
    with caplog.at_level("WARNING"):
        receipt = asyncio.run(adapter.deliver(_notice_envelope("telegram", notice)))
    assert receipt.success  # inline summary still delivered cleanly
    assert len(bot.messages) == 2  # inline summary + degradation note
    assert "task-tgfail-Fail-Doc.md" in bot.messages[1]["text"]
    assert "SECRET_BOT_TOKEN_XYZ" not in caplog.text
    assert "result_file_delivery status=failed" in caplog.text


# --- Lark Bot (LarkApi + BotTransport) & Lark CLI tests ---


def _mock_lark_http(
    *,
    upload_status: int = 200,
    upload_json: dict[str, Any] | None = None,
    send_file_status: int = 200,
    send_file_json: dict[str, Any] | None = None,
) -> tuple[httpx.AsyncClient, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        entry: dict[str, Any] = {
            "method": request.method,
            "path": path,
            "query": dict(request.url.params),
            "auth": request.headers.get("authorization", ""),
            "content_type": request.headers.get("content-type", ""),
            "raw": request.content,
        }
        calls.append(entry)
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-bot-secret-token-999", "expire": 7200})
        if path == "/open-apis/im/v1/files":
            return httpx.Response(upload_status, json=upload_json or {"code": 0, "data": {"file_key": "file_v2_ok"}})
        if path == "/open-apis/im/v1/messages":
            body = json.loads(request.content.decode("utf-8"))
            entry["json"] = body
            if body.get("msg_type") == "file" and send_file_json is not None:
                return httpx.Response(send_file_status, json=send_file_json)
            return httpx.Response(200, json={"code": 0, "data": {"message_id": f"om_{len(calls)}", "chat_id": "oc_dm"}})
        return httpx.Response(404, json={"code": 404, "msg": "unexpected path"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), calls


def test_lark_bot_uploads_and_sends_file_strictly_as_bot_token(tmp_path: Path) -> None:
    async def main() -> None:
        http, calls = _mock_lark_http()
        transport = BotTransport("cli_app1", "app-secret-xyz")
        transport._api = LarkApi("cli_app1", "app-secret-xyz", http=http)
        adapter = LarkChannelAdapter(
            channel_type="lark_bot", transport=transport, runtime_root=tmp_path,
            allowlist=SenderAllowlist("channel-lark_bot", frozenset({OPEN_ID})), bot_open_id=BOT_ID,
        )
        spec = build_result_file_spec(
            task_id="task-lb1", run_no=1, title="Lark Bot Report", result_summary=LONG_MD, inline_content=LONG_MD
        )
        assert spec is not None
        target = NotifyTarget(TargetKind.CHAT, "oc_team", mention=OPEN_ID, group=True)
        notice = Notice(NotifyChannel.LARK_BOT, target, f"✅ 任务完成 · Lark Bot Report\n{LONG_MD}",
                        channel_id="channel-lark_bot", result_file=spec)

        receipt = await adapter.deliver(_notice_envelope("lark_bot", notice))
        await http.aclose()
        assert receipt.success

        upload_calls = [c for c in calls if c["path"] == "/open-apis/im/v1/files"]
        msg_calls = [c for c in calls if c["path"] == "/open-apis/im/v1/messages"]
        assert len(upload_calls) == 1
        assert upload_calls[0]["auth"] == "Bearer t-bot-secret-token-999"
        assert LONG_MD.encode("utf-8") in upload_calls[0]["raw"]
        assert b"task-lb1-Lark-Bot-Report.md" in upload_calls[0]["raw"]

        assert len(msg_calls) == 2
        # First message: concise inline summary (post markdown)
        assert msg_calls[0]["json"]["msg_type"] == "post"
        assert msg_calls[0]["json"]["receive_id"] == "oc_team"
        # Second message: uploaded file message strictly as bot
        assert msg_calls[1]["json"]["msg_type"] == "file"
        assert msg_calls[1]["auth"] == "Bearer t-bot-secret-token-999"
        assert json.loads(msg_calls[1]["json"]["content"]) == {"file_key": "file_v2_ok"}
        assert "uuid" in msg_calls[1]["json"]

    asyncio.run(main())


def test_lark_bot_missing_im_resource_permission_degrades_gracefully_and_redacts_secrets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def main() -> None:
        http, calls = _mock_lark_http(
            upload_status=400,
            upload_json={
                "code": 99991672,
                "msg": "Access denied. Scope im:resource required. token=t-bot-secret-token-999 secret=app-secret-xyz",
            },
        )
        transport = BotTransport("cli_app1", "app-secret-xyz")
        transport._api = LarkApi("cli_app1", "app-secret-xyz", http=http)
        adapter = LarkChannelAdapter(
            channel_type="lark_bot", transport=transport, runtime_root=tmp_path,
            allowlist=SenderAllowlist("channel-lark_bot", frozenset({OPEN_ID})), bot_open_id=BOT_ID,
        )
        spec = build_result_file_spec(
            task_id="task-perm1", run_no=1, title="Perm Report", result_summary=LONG_MD, inline_content=LONG_MD
        )
        assert spec is not None
        target = NotifyTarget(TargetKind.USER, OPEN_ID)
        notice = Notice(NotifyChannel.LARK_BOT, target, "✅ 任务完成 · Perm Report\nConcise summary.",
                        channel_id="channel-lark_bot", result_file=spec)

        with caplog.at_level("WARNING"):
            receipt = await adapter.deliver(_notice_envelope("lark_bot", notice))
        await http.aclose()

        assert receipt.success
        msg_calls = [c for c in calls if c["path"] == "/open-apis/im/v1/messages"]
        assert len(msg_calls) == 1
        assert msg_calls[0]["json"]["msg_type"] == "post"
        sent_text = msg_calls[0]["json"]["content"]
        assert "Concise summary." in sent_text
        assert "im:resource" in sent_text
        assert "t-bot-secret-token-999" not in caplog.text
        assert "app-secret-xyz" not in caplog.text
        assert "result_file_delivery status=permission_missing" in caplog.text

    asyncio.run(main())


def test_lark_cli_uploads_and_sends_file_and_degrades_on_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def main() -> None:
        recorded_argvs: list[tuple[list[str], Path | None, bytes | None]] = []

        async def fake_run_json(argv: list[str], *, timeout: float = 20.0, cwd: Path | None = None, **_kw: Any) -> dict[str, Any]:
            file_bytes = None
            if "files" in argv and "create" in argv and cwd is not None:
                fname = argv[argv.index("--file") + 1].split("=", 1)[1]
                file_bytes = (cwd / fname).read_bytes()
            recorded_argvs.append((list(argv), cwd, file_bytes))
            if "files" in argv and "create" in argv:
                return {"code": 0, "data": {"file_key": "file_cli_123"}}
            return {"code": 0, "data": {"message_id": "om_cli_1", "chat_id": "oc_team"}}

        async def fake_run(argv: list[str], **_kw: Any) -> str:
            recorded_argvs.append((list(argv), None, None))
            return json.dumps({"code": 0, "data": {"message_id": "om_cli_txt"}})

        monkeypatch.setattr(lark_cli, "run_json", fake_run_json)
        monkeypatch.setattr(lark_cli, "run", fake_run)

        adapter = LarkChannelAdapter(
            channel_type="lark", transport=CliTransport(profile="work"), runtime_root=tmp_path,
            allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})), bot_open_id=BOT_ID,
        )
        spec = build_result_file_spec(
            task_id="task-cli1", run_no=1, title="CLI Report", result_summary=LONG_MD, inline_content=LONG_MD
        )
        assert spec is not None
        target = NotifyTarget(TargetKind.USER, OPEN_ID)
        notice = Notice(NotifyChannel.LARK, target, "✅ 任务完成 · CLI Report\nSummary.",
                        channel_id="channel-lark", result_file=spec)

        receipt = await adapter.deliver(_notice_envelope("lark", notice))
        assert receipt.success
        assert len(recorded_argvs) == 3

        upload_argv, upload_cwd, uploaded_bytes = recorded_argvs[0]
        assert upload_argv[:6] == ["lark-cli", "--profile", "work", "im", "files", "create"]
        assert "--as" in upload_argv and upload_argv[upload_argv.index("--as") + 1] == "bot"
        assert uploaded_bytes == LONG_MD.encode("utf-8")
        assert upload_cwd is not None and not upload_cwd.exists()  # temp dir cleaned up

        summary_argv = recorded_argvs[1][0]
        assert "+messages-send" in summary_argv and summary_argv[summary_argv.index("--as") + 1] == "bot"

        file_msg_argv = recorded_argvs[2][0]
        assert "+messages-send" in file_msg_argv
        assert file_msg_argv[file_msg_argv.index("--as") + 1] == "bot"
        assert file_msg_argv[file_msg_argv.index("--msg-type") + 1] == "file"
        assert json.loads(file_msg_argv[file_msg_argv.index("--content") + 1]) == {"file_key": "file_cli_123"}

        # Now simulate missing im:resource permission on CLI upload.
        recorded_argvs.clear()

        async def deny_upload(argv: list[str], **_kw: Any) -> dict[str, Any]:
            recorded_argvs.append((list(argv), None, None))
            raise LarkCliError("Access denied (missing scope: im:resource)", code=99991672)

        monkeypatch.setattr(lark_cli, "run_json", deny_upload)
        receipt2 = await adapter.deliver(_notice_envelope("lark", notice))
        assert receipt2.success
        assert len(recorded_argvs) == 2  # failed upload + inline summary with note (no file msg)
        assert "im:resource" in recorded_argvs[1][0][-1]

    asyncio.run(main())


def test_oversized_file_skips_upload_and_appends_note(tmp_path: Path) -> None:
    async def main() -> None:
        http, calls = _mock_lark_http()
        transport = BotTransport("cli_app1", "app-secret-xyz")
        transport._api = LarkApi("cli_app1", "app-secret-xyz", http=http)
        adapter = LarkChannelAdapter(
            channel_type="lark_bot", transport=transport, runtime_root=tmp_path,
            allowlist=SenderAllowlist("channel-lark_bot", frozenset({OPEN_ID})), bot_open_id=BOT_ID,
        )
        oversized_spec = ResultFileSpec(
            task_id="task-huge",
            run_no=1,
            filename="task-huge-report.md",
            char_count=MAX_RESULT_FILE_BYTES + 100,
            byte_size=MAX_RESULT_FILE_BYTES + 100,
            sha256="a" * 64,
            source="result_summary",
        )
        notice = Notice(NotifyChannel.LARK_BOT, NotifyTarget(TargetKind.USER, OPEN_ID),
                        "✅ 任务完成 · Huge\nConcise summary.", channel_id="channel-lark_bot", result_file=oversized_spec)

        receipt = await adapter.deliver(_notice_envelope("lark_bot", notice))
        await http.aclose()
        assert receipt.success
        assert [c for c in calls if c["path"] == "/open-apis/im/v1/files"] == []
        msg_calls = [c for c in calls if c["path"] == "/open-apis/im/v1/messages"]
        assert len(msg_calls) == 1
        assert "10 MiB" in msg_calls[0]["json"]["content"]

    asyncio.run(main())


# --- PostgreSQL DB tests: persistence, retry idempotency, existing delivery preservation, task detail & attention ---


def test_db_persists_file_delivery_state_deduplicates_retries_and_surfaces_in_detail_and_attention(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if not DSN:
        pytest.skip("LOOPER_TEST_DATABASE_URL is not set")

    from looper.agents import projects as agent_projects

    async def check(pool) -> None:
        project = await db_projects.create_project(name="file-deliv", work_dir=str(tmp_path), pool=pool)
        await db_tasks.create_task(
            task_id="task-db-ok",
            requirement="Generate report",
            project_id=project["id"],
            status="completed",
            title="DB Report",
            origin_channel_id="channel-lark_bot",
            chat_id=OPEN_ID,
            chat_kind="user",
            pool=pool,
        )
        await db_tasks.update_task_status("task-db-ok", "completed", result_summary=LONG_MD, pool=pool)

        # Seed an existing chunked body delivery record to verify merge preserves it.
        prior = DeliveryRecord(
            state=DeliveryState.DELIVERED_FULL, parts_sent=2, parts_total=2,
            chars_sent=len(LONG_MD), chars_total=len(LONG_MD), failed_part=None, run_no=1,
        )
        assert await db_task_delivery.write_delivery("task-db-ok", prior.to_json())

        # Deliver via Lark Bot loading full content from PostgreSQL (inline_content=None!).
        http, calls = _mock_lark_http()
        transport = BotTransport("cli_app1", "app-secret-xyz")
        transport._api = LarkApi("cli_app1", "app-secret-xyz", http=http)
        adapter = LarkChannelAdapter(
            channel_type="lark_bot", transport=transport, runtime_root=tmp_path,
            allowlist=SenderAllowlist("channel-lark_bot", frozenset({OPEN_ID})), bot_open_id=BOT_ID,
        )
        spec = build_result_file_spec(task_id="task-db-ok", run_no=1, title="DB Report", result_summary=LONG_MD)
        assert spec is not None and spec.inline_content is None
        notice = Notice(NotifyChannel.LARK_BOT, NotifyTarget(TargetKind.USER, OPEN_ID),
                        "✅ 任务完成 · DB Report\nSummary.", channel_id="channel-lark_bot", result_file=spec)

        receipt1 = await adapter.deliver(_notice_envelope("lark_bot", notice))
        assert receipt1.success
        assert len([c for c in calls if c["path"] == "/open-apis/im/v1/files"]) == 1
        file_msgs = [c for c in calls if c["path"] == "/open-apis/im/v1/messages" and c["json"]["msg_type"] == "file"]
        assert len(file_msgs) == 1

        # Verify persisted DeliveryRecord kept prior fields AND recorded file_delivery_status == "sent".
        stored = DeliveryRecord.from_json(await db_task_delivery.read_delivery("task-db-ok"))
        assert stored is not None
        assert stored.state is DeliveryState.DELIVERED_FULL
        assert stored.parts_sent == 2
        assert stored.file_delivery_status is FileDeliveryStatus.SENT
        assert stored.file_delivery is not None
        assert stored.file_delivery["filename"] == "task-db-ok-DB-Report.md"

        # Replay delivery (simulating retry/crash recovery): MUST NOT upload or send file a second time!
        receipt2 = await adapter.deliver(_notice_envelope("lark_bot", notice))
        assert receipt2.success
        assert len([c for c in calls if c["path"] == "/open-apis/im/v1/files"]) == 1
        file_msgs_after = [c for c in calls if c["path"] == "/open-apis/im/v1/messages" and c["json"]["msg_type"] == "file"]
        assert len(file_msgs_after) == 1

        # Task Detail API exposes typed file_delivery_status & file_delivery.
        detail = await agent_projects.task_detail("task-db-ok")
        assert detail["delivery"]["file_delivery_status"] == "sent"
        assert detail["delivery"]["file_delivery"]["filename"] == "task-db-ok-DB-Report.md"
        await http.aclose()

        # Second task: permission_missing on Lark Bot -> persisted & surfaced in Needs You / attention!
        await db_tasks.create_task(
            task_id="task-db-perm",
            requirement="Generate perm report",
            project_id=project["id"],
            status="completed",
            title="Perm Task",
            origin_channel_id="channel-lark_bot",
            chat_id=OPEN_ID,
            chat_kind="user",
            pool=pool,
        )
        await db_tasks.update_task_status("task-db-perm", "completed", result_summary=LONG_MD, pool=pool)
        http_deny, deny_calls = _mock_lark_http(
            upload_status=400,
            upload_json={"code": 99991672, "msg": "Access denied: missing im:resource"},
        )
        transport_deny = BotTransport("cli_app1", "app-secret-xyz")
        transport_deny._api = LarkApi("cli_app1", "app-secret-xyz", http=http_deny)
        adapter_deny = LarkChannelAdapter(
            channel_type="lark_bot", transport=transport_deny, runtime_root=tmp_path,
            allowlist=SenderAllowlist("channel-lark_bot", frozenset({OPEN_ID})), bot_open_id=BOT_ID,
        )
        spec_perm = build_result_file_spec(task_id="task-db-perm", run_no=1, title="Perm Task", result_summary=LONG_MD)
        assert spec_perm is not None
        notice_perm = Notice(NotifyChannel.LARK_BOT, NotifyTarget(TargetKind.USER, OPEN_ID),
                             "✅ 任务完成 · Perm Task\nSummary.", channel_id="channel-lark_bot", result_file=spec_perm)
        receipt_perm = await adapter_deny.deliver(_notice_envelope("lark_bot", notice_perm))
        assert receipt_perm.success
        # Replay does not retry permission_missing upload infinitely!
        await adapter_deny.deliver(_notice_envelope("lark_bot", notice_perm))
        assert len([c for c in deny_calls if c["path"] == "/open-apis/im/v1/files"]) == 1
        await http_deny.aclose()

        perm_detail = await agent_projects.task_detail("task-db-perm")
        assert perm_detail["delivery"]["file_delivery_status"] == "permission_missing"
        assert perm_detail["delivery"]["file_delivery"]["error_code"] == 99991672

        # Attention / Needs You surfaces permission_missing task, and NOT the sent task!
        summary = await attention.collect()
        deliveries_section = next(s for s in summary["sections"] if s["kind"] == "deliveries")
        keys = [item["key"] for item in deliveries_section["items"]]
        assert "delivery:result_file:task-db-perm:1" in keys
        assert "delivery:result_file:task-db-ok:1" not in keys
        perm_item = next(item for item in deliveries_section["items"] if item["key"] == "delivery:result_file:task-db-perm:1")
        assert "im:resource" in perm_item["title"]
        assert perm_item["href"] == "#tasks/task-db-perm"

    run_db(check, monkeypatch)


def test_reply_progress_prevents_duplicate_telegram_document_on_bus_replay(tmp_path: Path) -> None:
    async def main() -> None:
        bot = _FakeTelegramBot()
        adapter = _telegram_adapter(bot)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        spec = build_result_file_spec(
            task_id="task-tgreplay", run_no=1, title="Replay", result_summary=LONG_MD, inline_content=LONG_MD
        )
        assert spec is not None
        notice = Notice(NotifyChannel.TELEGRAM, NotifyTarget(TargetKind.CHAT, "7"),
                        "✅ 任务完成 · Replay\nConcise.", channel_id="channel-telegram", result_file=spec)
        env1 = _notice_envelope("telegram", notice)
        receipt1 = await adapter.deliver(env1)
        assert receipt1.success
        assert len(bot.documents) == 1

        # Simulate replayed envelope that already recorded delivered_reply_parts=["notice", "result_file"].
        env2 = MessageEnvelope(
            message_id=env1.message_id,
            correlation_id=env1.correlation_id,
            source=env1.source,
            target=env1.target,
            message_type=env1.message_type,
            payload=env1.payload,
            timestamp=env1.timestamp,
            metadata={"delivered_reply_parts": ["notice", "result_file"]},
        )
        receipt2 = await adapter.deliver(env2)
        assert receipt2.success
        assert len(bot.documents) == 1  # never double-sent!
        await bus.shutdown()

    asyncio.run(main())
