"""Run the installed CLI with synthetic runtime and Telegram transport."""

import asyncio
import json
import os
from pathlib import Path
import sys

import asyncpg
from telegram.request import HTTPXRequest

from looper import cli
from looper.agents import chat_settings, db_backup, serve
from looper.agents.task_notice import NotifyTarget, TargetKind

sys.path.insert(0, "/opt/looper-compose")
from start import ROOT, SERVE_ARGS, database_url

state = Path(ROOT) / "acceptance"
state.mkdir(exist_ok=True)
hold = state / "hold-worker"
if os.environ["ACCEPTANCE_PHASE"] == "previous":
    hold.touch()
else:
    hold.unlink(missing_ok=True)
bridge = state / "bridge.sock"
signal_ready = state / "sigterm-ready"
signal_ready.unlink(missing_ok=True)
channel_id = "channel-telegram"
receiver = f"http://host.docker.internal:{os.environ['ACCEPTANCE_RECEIVER_PORT']}"

original_send = HTTPXRequest.do_request
original_register = serve.ChannelRegistry.register
original_stop_handler = serve.stop_signal_handler


def stop_handler(*args, **kwargs):
    loop = asyncio.get_running_loop()

    def record_handler():
        # This callback runs after the synchronous add_signal_handler calls.
        signal_ready.touch()

    loop.call_soon(record_handler)
    return original_stop_handler(*args, **kwargs)


async def send_to_receiver(self, url, **kwargs):
    if not url.startswith("https://api.telegram.org/"):
        raise AssertionError("unexpected Telegram transport URL")
    return await original_send(self, receiver + "/" + url.rsplit("/", 1)[-1], **kwargs)


async def bot_rows():
    return [{"channel_id": channel_id, "channel_type": "telegram",
             "config": {"allowed_user_ids": [1234]}, "secret": "987:synthetic"}]


def append(event):
    with (state / "submissions.jsonl").open("a") as stream:
        stream.write(json.dumps(event) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


async def register(self, adapter):
    await original_register(self, adapter)
    if adapter.channel_type != "web":
        return
    chat_settings.set_outbound_enabled(True)
    bridge.unlink(missing_ok=True)

    async def post(reader, writer):
        try:
            async with asyncio.timeout(20):
                data = json.loads(await reader.readline())
                event = {"phase": os.environ["ACCEPTANCE_PHASE"], **data}
                append({"event": "submit", **event})
                receipt = await self.post(
                    channel_id, NotifyTarget(TargetKind.CHAT, "1234"), "Upgrade acceptance",
                    idempotency_key=data["key"],
                )
                if not receipt.success or len(receipt.external_ids) != 1:
                    raise AssertionError(f"send failed: {receipt}")
                response = {"external_id": receipt.external_ids[0]}
                append({"event": "receipt", **event, **response})
                writer.write(json.dumps(response).encode() + b"\n")
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    self.acceptance_bridge = await asyncio.start_unix_server(post, path=bridge)
    bridge.chmod(0o600)


HTTPXRequest.do_request = send_to_receiver
serve._enabled_bot_rows = bot_rows
serve.ChannelRegistry.register = register
serve.stop_signal_handler = stop_handler

fault = os.getenv("ACCEPTANCE_FAULT")
if fault == "backup":
    def fail_backup(*args, **kwargs):
        raise db_backup.BackupFailed("acceptance: simulated backup failure")

    db_backup.back_up = fail_backup
elif fault == "online":
    original_execute = asyncpg.Connection.execute

    async def execute(self, query, *args, **kwargs):
        if query == "ALTER TABLE llm_records VALIDATE CONSTRAINT llm_records_failure_check":
            raise asyncpg.PostgresError("acceptance: simulated online validation failure")
        return await original_execute(self, query, *args, **kwargs)

    asyncpg.Connection.execute = execute

os.environ["LOOPER_DATABASE_URL"] = database_url()
# The synthetic upgrade harness (`fake_agent.py`) exercises a Planner + Worker send barrier.
os.environ.setdefault("LOOPER_DEFAULT_COORDINATOR_MODE", "planner")
os.environ["PATH"] = f"/opt/looper-acceptance:{os.environ['PATH']}"
raise SystemExit(cli.main(SERVE_ARGS))
