# RFC 0002: ACP-First Runtime Transport and Option-A Warm Pool

- **Status:** Accepted
- **Date:** 2026-12-21

## 1. ACP-First Transport Rule

Every runtime CLI that supports the native Agent Client Protocol (ACP v1 over stdio) — including `agy`, `dsh`, `grok`, generic `acp`, and future ACP-capable runtimes — MUST default to ACP v1 over `AcpResidentSession`.

Transport selection by runtime class is governed as follows:

- **Native ACP v1 runtimes:** Default to ACP v1 over `AcpResidentSession` for interactive, resident, and tool-bearing runs (`manager`, `planner`, `task_manager`, `worker`, `reviewer`, `explorer`, `consult`).
- **Non-ACP duplex runtimes:** Runtimes without native ACP support use their persistent duplex transport (`claude` duplex `stream-json`; `codex` and `coco` `app-server` JSON-RPC).
- **Single-turn headless CLI (`stream-json` / `dsh headless`):** Permitted ONLY for:
  1. Isolated `Launch.no_tools` single-request runs (`chat_router`, `processor.*`, `leads_check`, `advice_check`, `outbound_check`, `memory_draft`, `memory_retro`, `specialist_memory_distill`, `advisor`) where zero tools and strict single-request auditing are required; or
  2. Explicit operator opt-out in the ops configuration (for example, `[runtimes] dsh = "cli"`).
- **Host-owned SDK runner (`[runtimes] dsh = "runner"`):** Remains supported when explicitly selected by the operator and MUST maintain startup prewarm parity (Section 2.6).

## 2. Option-A Blank-Initialized Generic Warm Pool (`WarmAcpPool`)

Cold-starting an ACP runtime process (`spawn` + runtime boot + `initialize`) adds hundreds of milliseconds to seconds of latency before the first token. To eliminate cold-start latency without weakening session isolation, Looper standardizes on the **Option-A Blank-Initialized Warm Pool** (`WarmAcpPool`).

### 2.1 Blank Initialization Only

Prewarmed processes held in `WarmAcpPool` MUST execute ONLY the ACP `initialize` handshake.

- `WarmAcpPool` MUST NEVER invoke `session/new`, `session/load`, or `session/resume` while priming a pool entry.
- Cached entries retain `(process, reader, writer, capabilities, created_at)` so that adopting a warm process skips process spawn and `initialize`, proceeding directly to `session/new` (or `session/load` / `session/resume`) with the caller's session-specific parameters.

### 2.2 Process-Level Keying (`WarmProcessKey`)

`WarmProcessKey` MUST be an immutable, hashable value keyed strictly on process-level identity:

```python
(runtime_name, executable, base_argv, account_key, permission_mode, state_dir)
```

`WarmProcessKey` MUST explicitly EXCLUDE session-level parameters:

- `cwd`
- `prompt_file`
- `mcp_servers`
- `model`
- `effort`

Excluding session-level fields keeps warm-pool hit rates high across different tasks, workspaces, models, and MCP attachments while ensuring every security and account boundary remains part of the key.

### 2.3 Strict Process Isolation (1 Process = 1 Session)

`WarmAcpPool` enforces **strict 1:1 process-to-session isolation**:

- A warm process is handed off exclusively to one `AcpResidentSession` upon adoption and is immediately removed from the pool.
- Cross-session process sharing inside `WarmAcpPool` is prohibited.
- Once adopted, the owning `AcpResidentSession` assumes full lifecycle responsibility for the process and its descendants.

### 2.4 Atomic Adoption, Replenishment, and Resource Bounds

- **Atomic synchronous adoption:** `adopt_initialized(key)` MUST perform a synchronous, atomic scan (~0 ms, zero awaits) that verifies process liveness (`returncode is None`, healthy stdio pipes, non-expired TTL) and pops one entry for the caller.
- **Deduplicated async replenishment:** Adopting an entry immediately schedules a deduplicated background replenishment task for the same `WarmProcessKey` with bounded exponential backoff on failure so repeated spawn errors cannot spin.
- **Bounded capacity and TTL:** The pool MUST enforce a global LRU entry cap and an idle TTL.
- **Zero process leaks:** Every eviction, expiration, startup failure, cancellation, or pool shutdown MUST terminate the entire process tree via `proc_tree.end` and cancel associated stderr drain tasks.

### 2.5 Non-Blocking Startup Prewarm

Server startup (`looper serve`) MUST prewarm configured ACP profiles asynchronously in the background **after** the HTTP server begins listening, so boot readiness is never blocked on runtime initialization.

- **RFC 0001 compliance:** Startup prewarm MUST derive `WarmProcessKey` entries exclusively from registered and configured `AgentProfile` records. Hardcoding model names, provider IDs, or runtime paths in startup warm code is prohibited.

### 2.6 Runner-Mode Parity (`RunnerSupervisor.warm`)

When an operator explicitly runs a host-owned runner pool (such as `[runtimes] dsh = "runner"`), startup prewarm MUST call `RunnerSupervisor.warm(kind)` in the background to start 1 resident member ahead of the first turn, relying on the supervisor's existing single-member keep-alive policy (`_stop_idle` retains the last live member). `warm(kind)` MUST serialize with concurrent `acquire(kind)` calls via the kind lock and return `False` without spawning when stopped, already warm, fatally blocked, or in failure backoff.

## 3. In-Process Streamable HTTP MCP

Whenever an ACP runtime advertises `mcpCapabilities.http == true` in its `initialize` response, Looper MUST attach platform tools via the in-process Streamable HTTP MCP endpoint:

```json
{
  "type": "http",
  "name": "looper",
  "url": "http://127.0.0.1:<port>/mcp",
  "headers": [{"name": "Authorization", "value": "Bearer <token>"}]
}
```

- Zero per-session stdio MCP bridge child processes may be spawned on HTTP-MCP-capable ACP sessions.
- Stdio MCP bridge fallback is permitted only for runtimes that do not advertise `mcpCapabilities.http`.

## 4. Static vs. Dynamic Prompt Split and Session Reuse

To maximize prefix KV-cache hit rates and avoid redundant prompt re-transmission:

- **Static vs. dynamic separation:** Static role contracts, safety rules, and tool discipline MUST remain separate from volatile per-turn context (task state, room messages, dynamic guidance).
- **Native `_meta` system prompt append:** When an ACP runtime advertises native system-prompt append support in `initialize` capabilities, `AcpResidentSession` MUST deliver the static `prompt_file` via `_meta` ONLY on `session/new` and MUST NEVER resend it on `session/load` or `session/resume`.
- **Fallback injection:** When native `_meta` append is not advertised, `AcpResidentSession` transparently falls back to prepending the static prompt on Turn 1 only.
- **Same-task worker reuse:** Reusing an existing resident Worker session within the same task sends incremental assignment deltas (such as `<assignment_update>`) rather than re-injecting the full static role contract.

## 5. Sub-Second Streaming and Cancellation

- **Full incremental SSE streaming:** All resident and live transports MUST emit fine-grained canonical events — `thinking_delta`, `assistant_delta`, `tool_start`, `tool_end`, and `steer` — immediately as frames arrive, without dropping subsequent thinking chunks or waiting for full tool input buffers. Hot turn paths MUST NOT rely on periodic polling for live output.
- **Native cancellation and mid-turn steer:** Interrupting an active ACP turn MUST issue the native ACP `session/cancel` notification first (before escalating to process termination on timeout). When a runtime supports mid-turn steer, accepted steers MUST immediately emit a canonical `steer` event.

## 6. Latency SLO Targets and Observability

Every `WarmAcpPool` instance MUST expose structured observability counters (`metrics()`):

- `warm_pool.hits`: warm entries successfully adopted.
- `warm_pool.misses`: cold-start fallbacks when no warm entry was available.
- `warm_pool.primed`: processes successfully initialized and placed into the pool.
- `warm_pool.evicted`: entries removed due to LRU cap, idle TTL, or liveness failure.
- `warm_pool.in_flight`: deduplicated background prime operations currently running.

Target latency and event-loop SLOs:

| Metric / Invariant | Target |
| --- | --- |
| Warm pool adopt (`adopt_initialized`) | `< 10 ms` (synchronous, ~0 ms) |
| Warm `session/new` round-trip | `< 100 ms` (DSH ACP ~33 ms) |
| Main event-loop blocking file I/O in `async def` | `0` new sites (`test_async_file_io_ratchet.py`) |
| New `asyncio.wait_for(...)` calls under `looper/` | `0` new sites (`test_asyncio_wait_for_ratchet.py`; use `async with asyncio.timeout(...)`) |

## 7. Development and Review Checklist

Both PR authors and reviewers MUST verify every applicable item when adding or changing an ACP runtime, warm pool, runner prewarm, or live streaming transport:

- [ ] **ACP-first default:** Any runtime with native ACP v1 stdio support defaults to `AcpResidentSession`; single-turn CLI is restricted to `no_tools` or explicit operator opt-out.
- [ ] **Blank-init invariant:** `WarmAcpPool` executes only `initialize` (never `session/new`, `session/load`, or `session/resume`).
- [ ] **Key hygiene:** `WarmProcessKey` includes `(runtime_name, executable, base_argv, account_key, permission_mode, state_dir)` and excludes `cwd`, `prompt_file`, `mcp_servers`, `model`, and `effort`.
- [ ] **1:1 process isolation:** Adopted processes leave the pool immediately and are never shared across sessions.
- [ ] **Clean teardown:** All eviction, timeout, cancellation, and shutdown paths terminate the full process tree via `proc_tree.end`.
- [ ] **RFC 0001 compliance:** Startup prewarm reads configured profiles dynamically and never hardcodes model or provider names.
- [ ] **HTTP MCP preferred:** Streamable HTTP MCP is attached whenever `mcpCapabilities.http` is advertised; zero stdio bridge processes are spawned on that path.
- [ ] **Prompt split preserved:** Native `_meta` system prompt append runs only on `session/new` and is never resent on `session/load` or `session/resume`.
- [ ] **Streaming & cancellation:** All five canonical events (`thinking_delta`, `assistant_delta`, `tool_start`, `tool_end`, `steer`) stream incrementally; interruption uses native `session/cancel`.
- [ ] **Async discipline:** `tests/test_async_file_io_ratchet.py` and `tests/test_asyncio_wait_for_ratchet.py` pass with zero new violations.
- [ ] **Known Gaps updated:** Any gap closed by the PR is updated in Section 9 in the same PR.

## 8. Enforcement Tests

1. **Async event-loop ratchets (`tests/test_async_file_io_ratchet.py`, `tests/test_asyncio_wait_for_ratchet.py`):**
   - Fail on any new synchronous file I/O inside `async def` or any new `asyncio.wait_for(...)` call under `looper/`.
2. **Warm pool & ACP resident tests (`tests/test_warm_acp_pool.py`, `tests/test_acp_resident.py`, `tests/test_rfc0002_acp_warm_pool.py`):**
   - Verify blank-initialized `WarmProcessKey` isolation, atomic synchronous adoption, deduplicated background replenishment with backoff, LRU/TTL eviction, process-tree cleanup, `metrics()` counters, native `_meta` prompt injection (and non-resend on `session/load`/`session/resume`), HTTP MCP attachment, incremental streaming events, and `session/cancel`.
3. **Runner prewarm tests (`tests/test_runner_supervisor.py`):**
   - Verify `RunnerSupervisor.warm(kind)` prewarms 1 resident member, deduplicates with concurrent `acquire()`, respects stopped/fatal/backoff-exhausted/already-warm states, and preserves single-member keep-alive.
4. **Installed runtime verification (`tests/test_dsh_*_installed.py`):**
   - Verify pinned `@deepseek-ai/dsh` compatibility, plugin composition, guard enforcement, and transport contracts against an isolated DSH installation.

## 9. Known Gaps

When a gap below is resolved, update this table in the same pull request.

| Gap | Impact | Tracking |
| --- | --- | --- |
| **`dsh` default cutover to ACP (`dsh --profile acp`) + `WarmAcpPool`** | `DshAcpRuntime` (`looper/agents/runtimes/dsh_acp.py`), `[runtimes] dsh = "acp"` default, Option-A blank `WarmAcpPool` startup prewarm, and `RunnerSupervisor.warm("dsh")` parity for explicit `dsh = "runner"` are implemented and verified. | Resolved |
| **`grok` (`AcpGrok`) migration onto `WarmAcpPool`** | `AcpGrok` (`looper/agents/runtimes/grok_acp.py`) adopts blank-initialized processes via `WarmAcpPool` (`acp_warm_argv`, `warm_process_key`, post-session `session/set_model` + `session/set_config_option` with cold fallback) and non-blocking startup prewarm (`schedule_startup_grok_prewarm`). | Resolved |
