"""Startup concurrency and deduplication for manifest prewarm, Lark probes and login inspections."""

from __future__ import annotations

import asyncio
import gc
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper import components, db, ops_config
from looper.agents import (
    acceptance_runner,
    chat_settings,
    git_confinement,
    kept_dirs,
    lanes_settings,
    persona,
    proc_tree,
    profile_registry,
    read_only_copies,
    scheduler_settings,
    serve,
    session_tools_settings,
    task_conversations_settings,
    waits,
)
from looper.agents.channels import down_alert_settings, lark_cli
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.runtimes import coco_login, codex_login, grok_login
from looper.db import channel_configs as db_channel_configs
from tests.time_scale_support import time_scale


def _stub_startup_until_kept_scan(monkeypatch: pytest.MonkeyPatch, pool: SimpleNamespace) -> None:
    for module, name in (
        (db, "ensure_schema"),
        (db, "close_pool"),
        (serve, "_back_up_before_schema_change"),
        (serve, "seed_role_configs"),
        (serve, "seed_channel_configs"),
        (scheduler_settings, "load"),
        (chat_settings, "load"),
        (lanes_settings, "load"),
        (session_tools_settings, "load"),
        (persona, "load"),
        (task_conversations_settings, "load"),
        (down_alert_settings, "load"),
        (waits, "load"),
        (git_confinement, "load"),
        (git_confinement, "load_profile_denies"),
        (proc_tree, "sweep"),
        (acceptance_runner, "recover"),
    ):
        monkeypatch.setattr(module, name, AsyncMock())
    monkeypatch.setattr(profile_registry, "register_found_runtimes", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        serve.self_check,
        "check_database",
        AsyncMock(return_value=serve.self_check.Check("database", "Database", "ok", "ready")),
    )
    monkeypatch.setattr(
        serve,
        "tasks_left_running",
        AsyncMock(return_value=SimpleNamespace(resumable=set())),
    )


def test_manifest_prewarm_overlaps_early_startup_and_cleans_up_on_early_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog,
) -> None:
    expected = components.manifest_from_directory(components.CONFIG.parent.parent)
    components.loaded_manifest.cache_clear()
    events: list[tuple[str, float]] = []

    def slow_manifest(root):
        events.append(("manifest_start", time.monotonic()))
        time.sleep(0.25)
        events.append(("manifest_end", time.monotonic()))
        return expected

    monkeypatch.setattr(components, "manifest_from_directory", slow_manifest)
    pool = SimpleNamespace(fetch=AsyncMock(return_value=[]))
    _stub_startup_until_kept_scan(monkeypatch, pool)

    async def slow_pool(dsn):
        events.append(("pool_start", time.monotonic()))
        await asyncio.sleep(0.25)
        events.append(("pool_end", time.monotonic()))
        return pool

    class ReachedScan(Exception):
        pass

    async def stop_at_scan(*args, **kwargs):
        raise ReachedScan

    monkeypatch.setattr(db, "init_pool", slow_pool)
    monkeypatch.setattr(kept_dirs, "scan_at_start", stop_at_scan)
    ops = ops_config.OpsConfig(
        runtime_root=tmp_path, path=tmp_path / "ops.toml", port=0, operator_notes_root=str(tmp_path),
    )

    async def run_overlap() -> float:
        started = time.monotonic()
        with pytest.raises(ReachedScan):
            await serve._run_agent_system_owned(ops=ops, runtime_root=tmp_path, work_dir=tmp_path, skip_backup=True)
        return time.monotonic() - started

    try:
        with caplog.at_level("INFO", logger=serve.__name__):
            asyncio.run(asyncio.wait_for(run_overlap(), 10 * time_scale()))
        by_name = dict(events)
        assert by_name["manifest_start"] < by_name["pool_end"]
        overlap_window = max(by_name["manifest_end"], by_name["pool_end"]) - min(
            by_name["manifest_start"], by_name["pool_start"]
        )
        assert overlap_window < 0.45 * time_scale(), (
            f"expected manifest prewarm to overlap init_pool, window={overlap_window:.3f}s"
        )
        assert "startup step: code_manifest" in caplog.text

        # Early failure before code_manifest cancels and reaps the prewarm task cleanly.
        # Even if the shielded background read later raises an error, the done callback
        # clears _loaded_manifest_task and retrieves the exception without warning.
        components.loaded_manifest.cache_clear()
        started_read = threading.Event()
        release_read = threading.Event()
        finished_read = threading.Event()

        def failing_blocked_manifest(root):
            started_read.set()
            release_read.wait(2.0)
            try:
                raise OSError("background manifest failure")
            finally:
                finished_read.set()

        async def failing_pool(dsn):
            await asyncio.sleep(0.02)
            raise RuntimeError("early pool failure")

        monkeypatch.setattr(components, "manifest_from_directory", failing_blocked_manifest)
        monkeypatch.setattr(db, "init_pool", failing_pool)

        async def run_failure() -> None:
            loop = asyncio.get_running_loop()
            unhandled: list[dict] = []
            previous_handler = loop.get_exception_handler()
            loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))
            try:
                with pytest.raises(RuntimeError, match="early pool failure"):
                    await serve._run_agent_system_owned(
                        ops=ops, runtime_root=tmp_path, work_dir=tmp_path, skip_backup=True,
                    )
                assert not any(t.get_name() == "code-manifest-prewarm" for t in asyncio.all_tasks())
                assert started_read.wait(2.0 * time_scale())
                release_read.set()
                assert finished_read.wait(2.0 * time_scale())
                # Let the done callback run on the event loop, then check for unretrieved exceptions.
                for _ in range(5):
                    await asyncio.sleep(0.01)
                    if components._loaded_manifest_task is None:
                        break
                gc.collect()
                assert components._loaded_manifest_task is None
                assert unhandled == []
                # A subsequent startup can retry cleanly.
                monkeypatch.setattr(components, "manifest_from_directory", lambda _root: expected)
                assert await components.prepare_loaded_manifest() is expected
            finally:
                release_read.set()
                loop.set_exception_handler(previous_handler)

        asyncio.run(asyncio.wait_for(run_failure(), 5 * time_scale()))
    finally:
        components.loaded_manifest.cache_clear()


def test_enabled_bot_rows_probes_lark_profiles_concurrently_and_deduplicates(monkeypatch: pytest.MonkeyPatch) -> None:
    configs = [
        {"channel_id": "channel-lark", "channel_type": "lark", "enabled": True, "config": {"profile": "p1"}},
        {"channel_id": "channel-lark-2", "channel_type": "lark", "enabled": True, "config": {"profile": "p2"}},
        {"channel_id": "channel-lark-3", "channel_type": "lark", "enabled": True, "config": {"profile": "p1"}},
    ]
    monkeypatch.setattr(db_channel_configs, "list_configs", AsyncMock(return_value=configs))
    monkeypatch.setattr(db_channel_configs, "get_bot_token", AsyncMock(return_value=""))
    probed_profiles: list[str | None] = []

    async def slow_identity(profile: str | None = None, *, fresh: bool = False) -> lark_cli.Identity:
        probed_profiles.append(profile)
        await asyncio.sleep(0.15)
        return lark_cli.Identity(profile=profile or "", app_id=f"cli_{profile}", bot_name="Bot", bot_open_id="ou_bot1")

    monkeypatch.setattr(lark_cli, "identity", slow_identity)

    async def run():
        started = time.monotonic()
        rows = await serve._enabled_bot_rows()
        return rows, time.monotonic() - started

    rows, elapsed = asyncio.run(run())
    assert [(r["channel_id"], r["app_id"]) for r in rows] == [
        ("channel-lark", "cli_p1"),
        ("channel-lark-2", "cli_p2"),
        ("channel-lark-3", "cli_p1"),
    ]
    assert probed_profiles == ["p1", "p2"]
    assert elapsed < 0.25 * time_scale(), f"expected concurrent lark_app_id probes, took {elapsed:.3f}s"


def test_register_bots_reuses_cached_lark_identity_on_first_pass_and_refreshes_on_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    lark_cli.forget()
    probes: list[str | None] = []

    async def fake_identity(profile: str | None) -> lark_cli.Identity:
        probes.append(profile)
        return lark_cli.Identity(
            profile=profile or "", app_id="cli_same", bot_name="Bot", bot_open_id="ou_bot00000001",
        )

    monkeypatch.setattr(lark_cli, "_identity", fake_identity)
    monkeypatch.setattr(
        db_channel_configs,
        "list_configs",
        AsyncMock(return_value=[{
            "channel_id": "channel-lark",
            "channel_type": "lark",
            "enabled": True,
            "manager_id": "manager",
            "config": {"profile": "work", "allowed_open_ids": ["ou_allowed000001"]},
        }]),
    )
    monkeypatch.setattr(db_channel_configs, "get_bot_token", AsyncMock(return_value=""))
    monkeypatch.setattr(
        db_channel_configs,
        "get_config",
        AsyncMock(return_value={
            "channel_id": "channel-lark",
            "channel_type": "lark",
            "enabled": True,
            "manager_id": "manager",
            "config": {"profile": "work", "allowed_open_ids": ["ou_allowed000001"]},
        }),
    )

    class _Registry:
        def __init__(self, *, retry: bool = False) -> None:
            self.adapters: list[LarkChannelAdapter] = []
            self.retry = retry

        async def start_bot(self, channel_id, start):
            await start(self.retry)

        def resolve_chat(self, channel_id: str, chat_id: str):
            raise RuntimeError("unused")

        async def register(self, adapter: LarkChannelAdapter) -> None:
            self.adapters.append(adapter)
            adapter.healthcheck = lambda: {"healthy": True}  # type: ignore[method-assign]

    async def run() -> None:
        rows = await serve._enabled_bot_rows()
        assert len(probes) == 1
        assert rows[0]["app_id"] == "cli_same"

        registry = _Registry()
        await serve._register_bots(registry, rows, tmp_path, lambda _: True, ("lark",))  # type: ignore[arg-type]
        # First startup pass reuses the fresh identity cached seconds earlier by _enabled_bot_rows().
        assert len(probes) == 1
        assert len(registry.adapters) == 1

        # A retry pass (retry=True) must bypass the cache and probe fresh.
        retry_registry = _Registry(retry=True)
        await serve._register_bots(retry_registry, rows, tmp_path, lambda _: True, ("lark",))  # type: ignore[arg-type]
        assert len(probes) == 2
        assert len(retry_registry.adapters) == 1

        # A row whose initial app_id probe failed (app_id is None) must also probe fresh.
        rows_without_app_id = [{**rows[0], "app_id": None}]
        await serve._register_bots(
            _Registry(), rows_without_app_id, tmp_path, lambda _: True, ("lark",),  # type: ignore[arg-type]
        )
        assert len(probes) == 3

    try:
        asyncio.run(run())
    finally:
        lark_cli.forget()


def test_login_inspections_run_off_loop_and_in_parallel_before_reclaim_unused(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    # 1. Verify each login module's inspect_at_start runs inspect_homes off the event loop thread.
    async def check_off_loop() -> None:
        loop_thread = threading.get_ident()
        for mod, subdir in ((codex_login, "codex"), (grok_login, "grok"), (coco_login, "coco")):
            (tmp_path / ".local" / subdir).mkdir(parents=True, exist_ok=True)
            seen_threads: list[int] = []

            def spy_inspect(directory, target, seen=seen_threads):
                seen.append(threading.get_ident())
                return []

            monkeypatch.setattr(mod, "inspect_homes", spy_inspect)
            assert await mod.inspect_at_start(tmp_path) is None
            assert len(seen_threads) == 1 and seen_threads[0] != loop_thread

    asyncio.run(check_off_loop())

    # 2. Verify serve runs all three login inspections concurrently BEFORE reclaim_unused so forked OAuth
    # links in stale session homes are still detected before those directories can be removed.
    from looper.agents import operator_mcp, step_workspaces, task_manager_settings, task_workspaces
    from looper.agents.llmrec import control as llmrec_control
    from looper.db import llm_records, room as db_room, system_settings

    pool = SimpleNamespace(fetch=AsyncMock(return_value=[]))
    _stub_startup_until_kept_scan(monkeypatch, pool)
    monkeypatch.setattr(db, "init_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(components, "prepare_loaded_manifest", AsyncMock())
    monkeypatch.setattr(kept_dirs, "scan_at_start", AsyncMock(return_value=SimpleNamespace(record_ids=[], candidates=[])))
    monkeypatch.setattr(llm_records, "end_unfinished_records", AsyncMock(return_value=0))
    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(return_value={"llmrec.enabled": "false"}))
    monkeypatch.setattr(llmrec_control.ProxyControl, "at_start", AsyncMock())
    monkeypatch.setattr(step_workspaces, "sweep", AsyncMock(return_value=0))
    monkeypatch.setattr(task_workspaces, "sweep", AsyncMock(return_value=0))
    monkeypatch.setattr(task_manager_settings, "seed_defaults", AsyncMock())
    monkeypatch.setattr(operator_mcp, "sweep_orphans", lambda _: 0)

    order: list[str] = []
    login_starts: list[float] = []
    login_ends: list[float] = []
    finished_logins: set[str] = set()

    def make_login_inspect(name: str):
        async def inspect(_root):
            login_starts.append(time.monotonic())
            order.append(f"{name}_start")
            await asyncio.sleep(0.15)
            order.append(f"{name}_end")
            finished_logins.add(name)
            login_ends.append(time.monotonic())
            return None

        return inspect

    async def fake_reclaim(_root):
        assert finished_logins == {"codex", "grok", "coco"}, (
            f"reclaim_unused started before all login inspections finished: {finished_logins}"
        )
        order.append("reclaim_start")
        await asyncio.sleep(0.02)
        order.append("reclaim_end")
        return []

    class StopAtRunSessions(Exception):
        pass

    async def stop_after_logins(*args, **kwargs):
        raise StopAtRunSessions

    monkeypatch.setattr(read_only_copies, "reclaim_unused", fake_reclaim)
    monkeypatch.setattr(codex_login, "inspect_at_start", make_login_inspect("codex"))
    monkeypatch.setattr(grok_login, "inspect_at_start", make_login_inspect("grok"))
    monkeypatch.setattr(coco_login, "inspect_at_start", make_login_inspect("coco"))
    monkeypatch.setattr(db_room, "tasks_keeping_sessions", AsyncMock(return_value=[]))
    monkeypatch.setattr(serve, "_enabled_bot_rows", stop_after_logins)

    ops = ops_config.OpsConfig(
        runtime_root=tmp_path, path=tmp_path / "ops.toml", port=0, operator_notes_root=str(tmp_path),
    )

    async def run_startup() -> None:
        with pytest.raises(StopAtRunSessions):
            await serve._run_agent_system_owned(ops=ops, runtime_root=tmp_path, work_dir=tmp_path, skip_backup=True)

    asyncio.run(asyncio.wait_for(run_startup(), 10 * time_scale()))
    assert set(order[:3]) == {"codex_start", "grok_start", "coco_start"}
    assert set(order[3:6]) == {"codex_end", "grok_end", "coco_end"}
    assert order[6:8] == ["reclaim_start", "reclaim_end"]
    login_window = max(login_ends) - min(login_starts)
    assert login_window < 0.35 * time_scale(), f"expected three 0.15s login inspections to overlap, window={login_window:.3f}s"


@pytest.mark.parametrize(("mod", "subdir", "rel_auth", "marker_file"), [
    (codex_login, "codex", "auth.json", "config.toml"),
    (grok_login, "grok", "auth.json", "config.toml"),
    (coco_login, "coco", "cli/auth.json", "traecli.toml"),
], ids=["codex_login", "grok_login", "coco_login"])
def test_login_inspection_cancel_preserves_fork_record_or_next_inspection(
    monkeypatch: pytest.MonkeyPatch, tmp_path, mod, subdir: str, rel_auth: str, marker_file: str,
) -> None:
    target = tmp_path / "operator" / rel_auth
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('{"token":"operator"}\n')
    monkeypatch.setattr(mod, "login_file", lambda: target)

    def make_forked_root(name: str):
        rt = tmp_path / name
        home = rt / ".local" / subdir / "runs" / "r1"
        auth = home / rel_auth
        auth.parent.mkdir(parents=True, exist_ok=True)
        (home / marker_file).write_text(mod.CONFIG_MARKER + "\n")
        auth.write_text('{"token":"forked-copy"}\n')
        return rt

    # 1. Cancelled while inspect_homes is in flight (disk already repaired): record_problems MUST still complete.
    rt_in_flight = make_forked_root("in-flight")
    entered = threading.Event()
    release = threading.Event()
    real_inspect = mod.inspect_homes

    def blocking_inspect(directory, link_target):
        entered.set()
        release.wait(2.0 * time_scale())
        return real_inspect(directory, link_target)

    record_calls: list[list] = []

    async def fake_record(problems):
        await asyncio.sleep(0.01)
        record_calls.append(list(problems))
        return "recorded fork"

    monkeypatch.setattr(mod, "inspect_homes", blocking_inspect)
    monkeypatch.setattr(mod, "record_problems", fake_record)

    async def run_cancel_in_flight() -> None:
        task = asyncio.create_task(mod.inspect_at_start(rt_in_flight))
        assert await asyncio.to_thread(entered.wait, 2.0 * time_scale())
        task.cancel()
        await asyncio.sleep(0.01)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(run_cancel_in_flight(), 5 * time_scale()))
    assert len(record_calls) == 1 and len(record_calls[0]) == 1

    # 2. Cancelled before inspect_homes starts: disk copy stays intact so the next inspection catches it.
    rt_before = make_forked_root("before-start")
    monkeypatch.setattr(mod, "inspect_homes", real_inspect)
    record_calls.clear()

    async def run_cancel_before() -> None:
        task = asyncio.create_task(mod.inspect_at_start(rt_before))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        if not record_calls:
            next_inspection = await mod.inspect_at_start(rt_before)
            assert next_inspection == "recorded fork"

    asyncio.run(asyncio.wait_for(run_cancel_before(), 5 * time_scale()))
    assert len(record_calls) == 1 and len(record_calls[0]) == 1


def test_serve_startup_cancel_during_codex_login_waits_for_record_before_closing_pool(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    from looper.agents import operator_mcp, step_workspaces, task_manager_settings, task_workspaces
    from looper.agents.llmrec import control as llmrec_control
    from looper.db import llm_records, system_settings

    pool = SimpleNamespace(fetch=AsyncMock(return_value=[]))
    _stub_startup_until_kept_scan(monkeypatch, pool)
    monkeypatch.setattr(db, "init_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(components, "prepare_loaded_manifest", AsyncMock())
    monkeypatch.setattr(kept_dirs, "scan_at_start", AsyncMock(return_value=SimpleNamespace(record_ids=[], candidates=[])))
    monkeypatch.setattr(llm_records, "end_unfinished_records", AsyncMock(return_value=0))
    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(return_value={"llmrec.enabled": "false"}))
    monkeypatch.setattr(llmrec_control.ProxyControl, "at_start", AsyncMock())
    monkeypatch.setattr(step_workspaces, "sweep", AsyncMock(return_value=0))
    monkeypatch.setattr(task_workspaces, "sweep", AsyncMock(return_value=0))
    monkeypatch.setattr(task_manager_settings, "seed_defaults", AsyncMock())
    monkeypatch.setattr(operator_mcp, "sweep_orphans", lambda _: 0)

    events: list[str] = []
    entered = threading.Event()
    release = threading.Event()

    async def fake_close_pool():
        events.append("close_pool")

    monkeypatch.setattr(db, "close_pool", fake_close_pool)

    target = tmp_path / "operator" / "auth.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('{"token":"operator"}\n')
    monkeypatch.setattr(codex_login, "login_file", lambda: target)
    home = tmp_path / ".local" / "codex" / "runs" / "r1"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(codex_login.CONFIG_MARKER + "\n")
    (home / "auth.json").write_text('{"token":"forked"}\n')
    real_inspect = codex_login.inspect_homes

    def blocking_inspect(directory, link_target):
        entered.set()
        release.wait(2.0 * time_scale())
        return real_inspect(directory, link_target)

    async def fake_record(problems):
        await asyncio.sleep(0.02)
        events.append("record_problems")
        return "recorded fork"

    monkeypatch.setattr(codex_login, "inspect_homes", blocking_inspect)
    monkeypatch.setattr(codex_login, "record_problems", fake_record)
    monkeypatch.setattr(grok_login, "inspect_at_start", AsyncMock(return_value=None))
    monkeypatch.setattr(coco_login, "inspect_at_start", AsyncMock(return_value=None))

    ops = ops_config.OpsConfig(
        runtime_root=tmp_path, path=tmp_path / "ops.toml", port=0, operator_notes_root=str(tmp_path),
    )

    async def run() -> None:
        task = asyncio.create_task(
            serve._run_agent_system_owned(ops=ops, runtime_root=tmp_path, work_dir=tmp_path, skip_backup=True)
        )
        assert await asyncio.to_thread(entered.wait, 3.0 * time_scale())
        task.cancel()
        await asyncio.sleep(0.01)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(run(), 10 * time_scale()))
    assert "record_problems" in events
    assert "close_pool" in events
    assert events.index("record_problems") < events.index("close_pool")


def test_lark_cli_startup_rejects_stale_cached_identity_when_config_or_cache_changed(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    from looper.agents.channels.startup import ChannelStartError

    lark_cli.forget()
    probes: list[str | None] = []
    current_app = "cli_old"

    async def fake_identity(profile: str | None) -> lark_cli.Identity:
        probes.append(profile)
        return lark_cli.Identity(
            profile=profile or "", app_id=current_app, bot_name="Bot", bot_open_id="ou_bot00000001",
        )

    monkeypatch.setattr(lark_cli, "_identity", fake_identity)

    class _Registry:
        def __init__(self) -> None:
            self.adapters: list[LarkChannelAdapter] = []
            self.errors: list[Exception] = []

        async def start_bot(self, channel_id, start):
            try:
                await start(False)
            except ChannelStartError as exc:
                self.errors.append(exc)

        def resolve_chat(self, channel_id: str, chat_id: str):
            raise RuntimeError("unused")

        async def register(self, adapter: LarkChannelAdapter) -> None:
            self.adapters.append(adapter)
            adapter.healthcheck = lambda: {"healthy": True}  # type: ignore[method-assign]

    async def run() -> None:
        nonlocal current_app
        # Warm the 30s identity cache with cli_old, then switch the real CLI identity to cli_new.
        await lark_cli.identity("work", fresh=True)
        assert len(probes) == 1
        current_app = "cli_new"

        # 1. A row passed to _register_bots without a boot probe from _enabled_bot_rows must NOT trust the stale
        #    30s cached cli_old identity: it probes fresh and rejects the allowlist bound to cli_old.
        stale_row = {
            "channel_id": "channel-lark",
            "channel_type": "lark",
            "enabled": True,
            "manager_id": "manager",
            "app_id": "cli_old",
            "secret": "",
            "env_token": "",
            "config": {"profile": "work", "allowed_open_ids": ["ou_allowed000001"], "allowlist_app_id": "cli_old"},
        }
        reg = _Registry()
        await serve._register_bots(reg, [stale_row], tmp_path, lambda _: True, ("lark",))  # type: ignore[arg-type]
        assert len(probes) == 2
        assert reg.adapters == []
        assert len(reg.errors) == 1 and "cli_old" in str(reg.errors[0]) and "cli_new" in str(reg.errors[0])

        # 2. Within a fresh boot via _enabled_bot_rows, identical config & cache still avoids duplicate fresh calls.
        monkeypatch.setattr(
            db_channel_configs,
            "list_configs",
            AsyncMock(return_value=[{
                "channel_id": "channel-lark",
                "channel_type": "lark",
                "enabled": True,
                "manager_id": "manager",
                "config": {"profile": "work", "allowed_open_ids": ["ou_allowed000001"], "allowlist_app_id": "cli_new"},
            }]),
        )
        monkeypatch.setattr(db_channel_configs, "get_bot_token", AsyncMock(return_value=""))
        rows = await serve._enabled_bot_rows()
        assert len(probes) == 3
        reg_ok = _Registry()
        await serve._register_bots(reg_ok, rows, tmp_path, lambda _: True, ("lark",))  # type: ignore[arg-type]
        assert len(probes) == 3
        assert len(reg_ok.adapters) == 1

        # 3. If row config changed after _enabled_bot_rows, _register_bots probes fresh instead of reusing cache.
        changed_rows = [{**rows[0], "config": {**rows[0]["config"], "allowlist_app_id": "cli_other"}}]
        reg_changed = _Registry()
        await serve._register_bots(reg_changed, changed_rows, tmp_path, lambda _: True, ("lark",))  # type: ignore[arg-type]
        assert len(probes) == 4
        assert reg_changed.adapters == []

        # 4. If the cache was cleared or replaced after _enabled_bot_rows, _register_bots probes fresh.
        lark_cli.forget()
        reg_after_forget = _Registry()
        await serve._register_bots(reg_after_forget, rows, tmp_path, lambda _: True, ("lark",))  # type: ignore[arg-type]
        assert len(probes) == 5
        assert len(reg_after_forget.adapters) == 1

    try:
        asyncio.run(run())
    finally:
        lark_cli.forget()
