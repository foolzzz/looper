"""Tests for git diff batching/stamp cache, cat-file pool, worktree acceleration, CodexSharedServerPool, and model listing cache."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from looper.agents import model_listing, step_workspaces as runner, task_changes, task_workspaces as tw
from looper.agents.runtimes import ApiFamily, AuthKind, Capability
from looper.agents.runtimes.channel import DeliveryResult
from looper.agents.runtimes.codex import CodexRuntime
from looper.agents.runtimes.codex_steer import (
    CodexAppServerSession,
    CodexSharedServerPool,
    shared_server_key,
)
from looper.db import task_worktrees, tasks


def _git(cwd: Path | str, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


# ---------------------------------------------------------------------------
# 1. task_changes: Diff 61->1 + Zero-Git Stamp Cache + GitCatFileBatchPool
# ---------------------------------------------------------------------------


@pytest.fixture
def temp_git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    task_changes.clear_caches()
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.com")
    for idx in range(20):
        (repo / f"file_{idx:02d}.txt").write_text(f"initial line {idx}\nline2\n", encoding="utf-8")
    (repo / "spaced file.txt").write_text("hello world\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base commit")
    yield repo
    task_changes.clear_caches()


@pytest.mark.parametrize("mode", ["working_tree", "task_branch"])
def test_read_diff_batches_15_files_into_at_most_2_git_calls_and_0_on_cache_hit(
    temp_git_repo: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    repo = temp_git_repo
    base_sha = _git(repo, "rev-parse", "HEAD")

    # Modify 15 tracked files + 1 untracked file.
    for idx in range(15):
        (repo / f"file_{idx:02d}.txt").write_text(f"updated line {idx}\nline2\nextra {idx}\n", encoding="utf-8")
    (repo / "brand_new.txt").write_text("untracked line\n", encoding="utf-8")

    row = {
        "task_id": "t-diff",
        "repo_dir": str(repo),
        "subdir": "",
        "path": str(repo),
        "branch": "main",
        "base_commit": base_sha,
        "state": "active",
    }
    task = {
        "id": "t-diff",
        "workspace_dir": str(repo),
        "work_dir": str(repo),
        "workspace_mode": "worktree" if mode == "task_branch" else "in_place",
    }

    async def get_task(task_id: str) -> dict[str, Any] | None:
        return task if task_id == "t-diff" else None

    async def get_tree(task_id: str) -> dict[str, Any] | None:
        return row if mode == "task_branch" else None

    monkeypatch.setattr(tasks, "get_task", get_task)
    monkeypatch.setattr(task_worktrees, "get", get_tree)

    git_calls: list[tuple[str, ...]] = []
    original_git = runner._git

    async def counting_git(cwd: str | Path, *args: str, **kwargs: Any) -> Any:
        git_calls.append(tuple(args))
        return await original_git(cwd, *args, **kwargs)

    monkeypatch.setattr(runner, "_git", counting_git)

    # Cold call: <= 2 git subprocesses for 15 modified files + 1 untracked file.
    first = asyncio.run(task_changes.read_diff("t-diff"))
    assert first["kind"] == "ok"
    assert len(git_calls) <= 2, f"expected <= 2 git calls on cold read_diff, got {len(git_calls)}: {git_calls}"
    by_path = {entry["path"]: entry for entry in first["files"]}
    assert len(by_path) == 16
    for idx in range(15):
        entry = by_path[f"file_{idx:02d}.txt"]
        assert entry["status"] == "modified"
        assert entry["additions"] == 2
        assert entry["deletions"] == 1
        assert f"+updated line {idx}" in entry["patch"]
    assert by_path["brand_new.txt"]["status"] == "untracked"
    assert "+untracked line" in by_path["brand_new.txt"]["patch"]

    # Warm second call: 0 git subprocesses!
    git_calls.clear()
    second = asyncio.run(task_changes.read_diff("t-diff"))
    assert len(git_calls) == 0, f"expected 0 git calls on cached read_diff, got {git_calls}"
    assert second == first

    # Immediate same-size edit inside the 2s racy-git window invalidates cache immediately!
    (repo / "file_00.txt").write_text("UPDATED line 00\nline2\nextra 0\n"[: len("updated line 0\nline2\nextra 0\n")], encoding="utf-8")
    git_calls.clear()
    after_edit = asyncio.run(task_changes.read_diff("t-diff"))
    assert len(git_calls) >= 1
    assert len(git_calls) <= 2
    edited_entry = {e["path"]: e for e in after_edit["files"]}["file_00.txt"]
    assert "+UPDATED line 0" in edited_entry["patch"]

    # HEAD change (new commit) invalidates cache immediately!
    _git(repo, "add", "file_01.txt")
    _git(repo, "commit", "-qm", "commit file_01")
    git_calls.clear()
    after_head = asyncio.run(task_changes.read_diff("t-diff"))
    assert len(git_calls) >= 1
    assert len(git_calls) <= 2
    after_head_paths = {e["path"] for e in after_head["files"]}
    if mode == "working_tree":
        assert "file_01.txt" not in after_head_paths
    else:
        assert "file_01.txt" in after_head_paths


def test_git_cat_file_batch_pool_reuses_process_and_recovers_on_exit(temp_git_repo: Path) -> None:
    repo = temp_git_repo

    async def scenario() -> None:
        pool = task_changes.GitCatFileBatchPool(max_per_repo=2, idle_timeout_sec=0.2)
        try:
            blob0 = await pool.read_blob(repo, "HEAD:file_00.txt")
            blob1 = await pool.read_blob(repo, "HEAD:file_01.txt")
            blob2 = await pool.read_blob(repo, "HEAD:spaced file.txt")
            missing = await pool.read_blob(repo, "HEAD:does_not_exist.txt")

            assert blob0 == b"initial line 0\nline2\n"
            assert blob1 == b"initial line 1\nline2\n"
            assert blob2 == b"hello world\n"
            assert missing is None
            assert pool.spawn_count == 1
            assert pool.reuse_count == 3

            # Kill the pooled process abruptly and verify transparent recovery on next lookup.
            state = next(iter(pool._repos.values()))
            assert len(state.idle) == 1
            worker = state.idle[0]
            worker.process.kill()
            await worker.process.wait()
            # Force broken-pipe path even if returncode hasn't been noticed before query
            blob3 = await pool.read_blob(repo, "HEAD:file_02.txt")
            assert blob3 == b"initial line 2\nline2\n"
            assert pool.spawn_count == 2

            # Force a mid-query broken pipe by closing stdin on an alive worker
            state = next(iter(pool._repos.values()))
            worker = state.idle[0]
            worker.process.kill()
            # Re-check direct recovery when worker exits during query
            assert await pool.get_object(repo, "HEAD") is not None

            # Wait for idle auto-eviction
            await asyncio.sleep(0.35)
            assert pool.stats()["idle_processes"] == 0
        finally:
            await pool.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 2. task_workspaces: <50ms O(1) Trash Rename + 3-Layer Creation Acceleration
# ---------------------------------------------------------------------------


class _MemoryStore:
    def __init__(self) -> None:
        self.worktrees: dict[str, dict[str, Any]] = {}
        self.work_dirs: dict[str, str] = {}
        self.notes: list[tuple[str, str]] = []

    async def save(self, row: Any, **_: Any) -> None:
        self.worktrees[row["task_id"]] = dict(row)

    async def get(self, task_id: str, **_: Any) -> dict[str, Any] | None:
        row = self.worktrees.get(task_id)
        return dict(row) if row else None

    async def list_active(self, **_: Any) -> list[dict[str, Any]]:
        return [{**row, "task_status": "completed"} for row in self.worktrees.values() if row["state"] == "active"]

    async def set_work_dir(self, task_id: str, work_dir: str, **_: Any) -> None:
        self.work_dirs[task_id] = work_dir

    async def note(self, kind: str, text: str) -> None:
        self.notes.append((kind, text))


@pytest.fixture
def workspace_store(monkeypatch: pytest.MonkeyPatch) -> _MemoryStore:
    store = _MemoryStore()
    monkeypatch.setattr(task_worktrees, "save", store.save)
    monkeypatch.setattr(task_worktrees, "get", store.get)
    monkeypatch.setattr(task_worktrees, "list_active", store.list_active)
    monkeypatch.setattr(tasks, "set_work_dir", store.set_work_dir)
    return store


def test_finish_trash_renames_500_file_directory_quickly_and_reaps_async(
    temp_git_repo: Path, workspace_store: _MemoryStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "rt"
    task_row = {
        "id": "task-500",
        "work_dir": str(temp_git_repo),
        "workspace_dir": str(temp_git_repo),
        "workspace_mode": "worktree",
        "workspace_base": "",
    }
    work_dir = Path(asyncio.run(tw.prepare(task_row, runtime_root=root, links=(), note=workspace_store.note)))

    # Populate 500 ignored files in nested subdirectories so commit_pending is fast while rmtree would be heavy.
    (work_dir / ".gitignore").write_text("bulk/\n", encoding="utf-8")
    _git(work_dir, "add", ".gitignore")
    _git(work_dir, "commit", "-qm", "ignore bulk dir")
    bulk = work_dir / "bulk"
    for folder_idx in range(10):
        sub = bulk / f"dir_{folder_idx:02d}"
        sub.mkdir(parents=True, exist_ok=True)
        for file_idx in range(50):
            (sub / f"f_{file_idx:02d}.txt").write_text("payload\n" * 10, encoding="utf-8")

    # Verify the trash-rename hot step + finish runs quickly and cleans asynchronously via WorktreeTrashReaper.
    reaper = tw.WorktreeTrashReaper()
    monkeypatch.setattr(tw, "_TRASH_REAPER", reaper)

    async def run_finish() -> tuple[float, Any, list[Path]]:
        # Spy on trash rename timing directly + full finish timing
        t0 = time.perf_counter()
        trash_path, renamed = await asyncio.to_thread(tw._trash_rename_sync, work_dir)
        rename_ms = (time.perf_counter() - t0) * 1000.0
        assert renamed and trash_path is not None
        assert not work_dir.exists()
        assert trash_path.exists()
        assert rename_ms < 50.0, f"trash rename took {rename_ms:.2f}ms (expected < 50ms)"

        # Move back and run full finish() end-to-end
        os.rename(trash_path, work_dir)
        t_start = time.perf_counter()
        finished = await tw.finish("task-500", completed=True)
        # Check worktree path is immediately gone before reaper finishes
        assert not work_dir.exists()
        trash_dirs_now = list((root / tw.TASK_WORKTREES_DIR).glob(f"{tw.TRASH_PREFIX}*"))
        # Drain background reaper
        reaped = await reaper.drain(timeout=15.0)
        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        assert reaped >= 1
        assert list((root / tw.TASK_WORKTREES_DIR).glob(f"{tw.TRASH_PREFIX}*")) == []
        return elapsed_ms, finished, trash_dirs_now

    _elapsed_ms, finished, _trash_before_drain = asyncio.run(run_finish())
    assert finished is not None and finished.state is tw.WorktreeState.REMOVED
    assert "task-worktrees" not in _git(temp_git_repo, "worktree", "list")


def test_fast_remove_worktree_falls_back_on_exdev_rename_error(
    temp_git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "wt-exdev"
    target.mkdir()
    (target / "a.txt").write_text("data", encoding="utf-8")

    def fail_rename(_src: Any, _dst: Any) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "rename", fail_rename)
    asyncio.run(tw._fast_remove_worktree(str(temp_git_repo), target, repo_exists=False))
    assert not target.exists()


def test_worktree_3_layer_creation_prepared_cow_and_checkout_workers(
    temp_git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "rt"
    base_sha = _git(temp_git_repo, "rev-parse", "HEAD")

    # Track git worktree add calls to confirm -c checkout.workers=4 is passed on cold path.
    git_calls: list[tuple[str, ...]] = []
    original_git = runner._git

    async def spy_git(cwd: str | Path, *args: str, **kwargs: Any) -> Any:
        git_calls.append(tuple(args))
        return await original_git(cwd, *args, **kwargs)

    monkeypatch.setattr(runner, "_git", spy_git)

    async def scenario() -> None:
        # 1. Cold checkout passes -c checkout.workers=4
        wt1 = root / tw.TASK_WORKTREES_DIR / "t1"
        wt1.parent.mkdir(parents=True, exist_ok=True)
        layer1 = await tw.create_worktree(
            str(temp_git_repo), wt1, "looper/t1/task", base_sha, runtime_root=root, create_branch=True
        )
        assert layer1 == "cold"
        assert any(
            "-c" in call and f"checkout.workers={tw.CHECKOUT_WORKERS}" in call and "worktree" in call
            for call in git_calls
        )
        assert _git(wt1, "status", "--porcelain") == ""

        # 2. Second checkout at same commit on macOS APFS uses APFS CoW template (or cold on non-APFS)
        wt2 = root / tw.TASK_WORKTREES_DIR / "t2"
        layer2 = await tw.create_worktree(
            str(temp_git_repo), wt2, "looper/t2/task", base_sha, runtime_root=root, create_branch=True
        )
        if sys.platform == "darwin" and tw._supports_apfs_clone_sync(root / tw.TASK_WORKTREES_DIR):
            assert layer2 == "apfs_cow"
        else:
            assert layer2 == "cold"
        assert _git(wt2, "status", "--porcelain") == ""
        assert (wt2 / "file_00.txt").read_text(encoding="utf-8") == "initial line 0\nline2\n"

        # 3. Preparation pool: warm 2 clean detached worktrees, claim one, verify shutdown cleans remaining
        pool = tw.WorktreePreparationPool(max_prepared=2, idle_timeout_sec=60.0, auto_refill=False)
        try:
            created = await pool.warm(str(temp_git_repo), base_sha, root, count=2)
            assert created == 2
            wt3 = root / tw.TASK_WORKTREES_DIR / "t3"
            layer3 = await tw.create_worktree(
                str(temp_git_repo),
                wt3,
                "looper/t3/task",
                base_sha,
                runtime_root=root,
                create_branch=True,
                prep_pool=pool,
            )
            assert layer3 == "prepared"
            assert pool.claimed_count == 1
            assert _git(wt3, "symbolic-ref", "HEAD") == "refs/heads/looper/t3/task"
            assert _git(wt3, "status", "--porcelain") == ""
        finally:
            cleaned = await pool.shutdown()
            assert cleaned == 1

        # Clean up test worktrees and drain reaper
        for wt in (wt1, wt2, wt3):
            await tw._fast_remove_worktree(str(temp_git_repo), wt, repo_exists=True)
        await tw.get_trash_reaper().drain(timeout=15.0)
        assert "task-worktrees" not in _git(temp_git_repo, "worktree", "list")

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 3. CodexSharedServerPool: Concurrent Multiplexing, Idle Auto-Stop & Crash Isolation
# ---------------------------------------------------------------------------


_MULTIPLEX_APP_SERVER = r'''
import json
import os
import sys
import threading
import time

write_lock = threading.Lock()
thread_seq = 0
turn_seq = 0
turn_events = {}
pid = os.getpid()
mode = os.environ.get("FAKE_SHARED_MODE", "normal")

def send(obj):
    with write_lock:
        print(json.dumps({"jsonrpc": "2.0", **obj}), flush=True)

def run_turn(thread_id, turn_id, prompt):
    send({"method": "turn/started", "params": {"threadId": thread_id, "turnId": turn_id, "turn": {"id": turn_id}}})
    if prompt.startswith("CRASH_NOW"):
        os._exit(1)
    if prompt.startswith("HOLD"):
        ev = threading.Event()
        turn_events[(thread_id, turn_id)] = [ev, ""]
        ev.wait(timeout=5.0)
        steered = turn_events[(thread_id, turn_id)][1]
        text = f"pid={pid}|tid={thread_id}|prompt={prompt}|steered={steered}"
    else:
        time.sleep(0.05)
        text = f"pid={pid}|tid={thread_id}|prompt={prompt}"
    send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "delta": text}})
    send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": f"m-{turn_id}", "type": "agentMessage", "text": text}}})
    send({"method": "turn/completed", "params": {"threadId": thread_id, "turnId": turn_id, "turn": {"id": turn_id, "status": "completed"}}})

for line in sys.stdin:
    req = json.loads(line)
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params") or {}
    if method == "initialize":
        if mode == "fail_init":
            send({"id": req_id, "error": {"code": -32000, "message": "init refused"}})
        else:
            send({"id": req_id, "result": {"serverPid": pid}})
    elif method == "initialized":
        continue
    elif method == "thread/start":
        thread_seq += 1
        tid = f"thr-{thread_seq}"
        send({"id": req_id, "result": {"thread": {"id": tid}}})
    elif method == "thread/resume":
        tid = params.get("threadId") or "thr-resumed"
        send({"id": req_id, "result": {"thread": {"id": tid}}})
    elif method == "turn/start":
        turn_seq += 1
        tid = params["threadId"]
        turn_id = f"turn-{turn_seq}"
        prompt = params["input"][0]["text"]
        send({"id": req_id, "result": {"turn": {"id": turn_id}}})
        threading.Thread(target=run_turn, args=(tid, turn_id, prompt), daemon=True).start()
    elif method == "turn/steer":
        tid = params["threadId"]
        turn_id = params["expectedTurnId"]
        steer_text = params["input"][0]["text"]
        send({"id": req_id, "result": {"turnId": turn_id}})
        entry = turn_events.get((tid, turn_id))
        if entry is not None:
            entry[1] = steer_text
            entry[0].set()
'''


def _write_mock_codex_server(tmp_path: Path, name: str = "mock_codex_shared.py") -> list[str]:
    script = tmp_path / name
    script.write_text(_MULTIPLEX_APP_SERVER, encoding="utf-8")
    return [sys.executable, "-u", str(script)]


def test_codex_shared_server_pool_multiplexes_concurrent_turns_and_auto_stops_idle(tmp_path: Path) -> None:
    cmd = _write_mock_codex_server(tmp_path)

    async def scenario() -> None:
        pool = CodexSharedServerPool(idle_timeout_sec=0.15, request_timeout_sec=4.0)
        try:
            sess_a = pool.open_session(cmd, cwd=str(tmp_path), model="gpt-5-codex")
            sess_b = pool.open_session(cmd, cwd=str(tmp_path), model="gpt-5-codex")

            events_a: list[dict[str, Any]] = []
            events_b: list[dict[str, Any]] = []

            async def run_a() -> None:
                async for ev in sess_a.run_turn("HOLD alpha"):
                    events_a.append(ev)

            async def run_b() -> None:
                async for ev in sess_b.run_turn("beta quick"):
                    events_b.append(ev)

            # Start both turns concurrently on the SAME shared server process!
            task_a = asyncio.create_task(run_a())
            task_b = asyncio.create_task(run_b())

            # Wait for B to complete while A is still held on the same process
            await task_b
            while sess_a.active_turn_id is None:
                await asyncio.sleep(0.01)
            assert await sess_a.steer("nudge-A") is DeliveryResult.ACCEPTED
            await task_a

            assert pool.spawn_count == 1
            assert pool.reuse_count == 1
            assert sess_a.using_shared_server and sess_b.using_shared_server
            assert sess_a.session_id != sess_b.session_id

            res_a = [e for e in events_a if e.get("type") == "result"][-1]
            res_b = [e for e in events_b if e.get("type") == "result"][-1]
            assert "prompt=HOLD alpha|steered=nudge-A" in res_a["result"]
            assert "prompt=beta quick" in res_b["result"]
            # Confirm BOTH turns ran in the exact same subprocess PID (zero cross-talk)!
            pid_a = res_a["result"].split("|")[0]
            pid_b = res_b["result"].split("|")[0]
            assert pid_a == pid_b

            # Release both sessions and confirm idle auto-stop cleans up the server process.
            await sess_a.stop()
            await sess_b.stop()
            assert pool.stats()["servers"] == 1
            await asyncio.sleep(0.30)
            assert pool.stats()["servers"] == 0
            assert pool.evicted_count == 1
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_codex_shared_server_pool_crash_isolation_and_recovery(tmp_path: Path) -> None:
    cmd = _write_mock_codex_server(tmp_path)

    async def scenario() -> None:
        pool = CodexSharedServerPool(idle_timeout_sec=5.0, request_timeout_sec=4.0)
        try:
            sess = pool.open_session(cmd, cwd=str(tmp_path), model="gpt-5-codex")
            events_crash = [ev async for ev in sess.run_turn("CRASH_NOW")]
            assert any(e.get("type") == "result" and e.get("is_error") for e in events_crash)
            assert pool.stats()["servers"] == 0

            # Subsequent turn transparently spawns a fresh shared server and succeeds!
            events_ok = [ev async for ev in sess.run_turn("recovered")]
            res = [e for e in events_ok if e.get("type") == "result"][-1]
            assert not res["is_error"]
            assert "prompt=recovered" in res["result"]
            assert pool.spawn_count == 2
            await sess.stop()
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_shared_server_key_never_exposes_raw_env_secrets() -> None:
    secret = "sk-super-secret-value-12345"
    k1 = shared_server_key(["codex", "app-server"], cwd_root="/repo", env={"LOOPER_PROVIDER_API_KEY": secret})
    k2 = shared_server_key(["codex", "app-server"], cwd_root="/repo", env={"LOOPER_PROVIDER_API_KEY": "other-key"})
    assert k1 != k2
    assert secret not in k1


# ---------------------------------------------------------------------------
# 4. model_listing: Input-Stamped 5m TTL Cache + Credential Invalidation + force_refresh
# ---------------------------------------------------------------------------


def test_model_listing_caches_repeated_hits_and_invalidates_on_credential_or_force_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_listing.clear_model_listing_cache()
    state = {
        "api_key": "secret-key-v1",
        "base_url": "https://cache-test.invalid/v1",
        "registered": [],
        "remote_models": ["gpt-a", "gpt-b"],
    }

    async def get_provider(_pid: str) -> dict[str, Any]:
        return {
            "id": "prov-cache",
            "name": "CacheTest",
            "vendor_type": "custom",
            "auth": "api_key",
            "endpoints": [{"protocol": "openai-responses", "base_url": state["base_url"]}],
        }

    async def get_api_key(_pid: str) -> str:
        return str(state["api_key"])

    async def list_models(**_: Any) -> list[dict[str, Any]]:
        return list(state["registered"])

    monkeypatch.setattr(model_listing.db, "get_provider", get_provider)
    monkeypatch.setattr(model_listing.db, "get_api_key", get_api_key)
    monkeypatch.setattr(model_listing.db, "list_models", list_models)

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"data": [{"id": m} for m in state["remote_models"]]})

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            # 1. Cold fetch hits remote once
            first = await model_listing.fetch_provider_models("prov-cache", client=client)
            assert len(requests) == 1
            assert [m["name"] for m in first["listings"][0]["models"]] == ["gpt-a", "gpt-b"]

            # 2. Repeated fetch hits cache (0 remote requests), even while DB registered list updates dynamically!
            state["registered"] = [{"name": "gpt-a", "protocol": "openai-responses"}]
            second = await model_listing.fetch_provider_models("prov-cache", client=client)
            assert len(requests) == 1
            models_second = {m["name"]: m for m in second["listings"][0]["models"]}
            assert models_second["gpt-a"]["registered"] == ["openai-responses"]

            # 3. Credential change invalidates cache immediately
            state["api_key"] = "secret-key-v2"
            state["remote_models"] = ["gpt-a", "gpt-c"]
            third = await model_listing.fetch_provider_models("prov-cache", client=client)
            assert len(requests) == 2
            assert [m["name"] for m in third["listings"][0]["models"]] == ["gpt-a", "gpt-c"]

            # 4. Endpoint URL change invalidates cache immediately
            state["base_url"] = "https://cache-test-v2.invalid/v1"
            await model_listing.fetch_provider_models("prov-cache", client=client)
            assert len(requests) == 3

            # 5. force_refresh=True bypasses cache
            state["remote_models"] = ["gpt-fresh"]
            refreshed = await model_listing.fetch_provider_models("prov-cache", client=client, force_refresh=True)
            assert len(requests) == 4
            assert [m["name"] for m in refreshed["listings"][0]["models"]] == ["gpt-fresh"]

            # Raw secrets never leak into cache keys
            assert all("secret-key" not in k for k in model_listing._LISTING_CACHE._entries)

    try:
        asyncio.run(scenario())
    finally:
        model_listing.clear_model_listing_cache()


def test_fast_remove_worktree_refuses_repo_root_and_ancestor(tmp_path: Path) -> None:
    from looper.agents import task_workspaces

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "keep.txt").write_text("important\n", encoding="utf-8")

    async def scenario() -> None:
        # Must refuse removing the repo root itself or any ancestor of repo_dir
        await task_workspaces._fast_remove_worktree(str(repo), repo, repo_exists=False)
        await task_workspaces._fast_remove_worktree(str(repo), tmp_path, repo_exists=False)
        await task_workspaces.get_trash_reaper().drain()

    asyncio.run(scenario())
    assert (repo / "keep.txt").read_text(encoding="utf-8") == "important\n"


def test_sweep_reaps_trash_in_templates_and_prepared_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents import task_workspaces
    from looper.db import task_worktrees as db_task_worktrees

    async def _no_active() -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(db_task_worktrees, "list_active", _no_active)

    wt_root = tmp_path / task_workspaces.TASK_WORKTREES_DIR
    tpl_trash = wt_root / task_workspaces.COW_TEMPLATE_DIR_NAME / f"{task_workspaces.TRASH_PREFIX}tpl1"
    prep_trash = wt_root / task_workspaces.PREPARED_DIR_NAME / f"{task_workspaces.TRASH_PREFIX}prep1"
    tpl_trash.mkdir(parents=True)
    prep_trash.mkdir(parents=True)
    (tpl_trash / "a").write_text("x", encoding="utf-8")
    (prep_trash / "b").write_text("y", encoding="utf-8")

    async def scenario() -> None:
        await task_workspaces.sweep(tmp_path)
        await task_workspaces.get_trash_reaper().drain()

    asyncio.run(scenario())
    assert not tpl_trash.exists()
    assert not prep_trash.exists()
