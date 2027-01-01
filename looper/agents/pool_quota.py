"""Per-account real-time quota polling for pooled OAuth accounts (Phase E1).

Polls both active and inactive pooled accounts without mutating the operator's
host Keychain or interrupting running sessions:
- ``agy``: stages an isolated temporary ``HOME`` with
  ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`` and executes model-free
  ``agy usage --json`` (with CAS write-back if ``agy`` refreshes an expired
  access token).
- ``claude-code``: calls ``GET https://api.anthropic.com/api/oauth/usage`` with
  the pooled account's ``claudeAiOauth.accessToken``.
- ``codex``: calls ``GET https://chatgpt.com/backend-api/wham/usage`` with the
  pooled account's OAuth ``access_token`` (and falls back to
  ``codex_login.probe_login`` for API-key or offline health checks).
- ``grok``: calls ``GET https://cli-chat-proxy.grok.com/v1/billing?format=credits``
  with the pooled account's xAI OAuth token.

Never uses ``asyncio.wait_for`` (uses ``asyncio.timeout`` where needed).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..db import profile_registry as db_registry
from ..db import provider_limits as db_limits
from ..db import provider_pool as db_pool
from . import account_pool, limit_signals
from .runtimes import agy, agy_usage, codex_login, instructions

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 15 * 60.0
POLL_STAGGER_SECONDS = 1.5
MIN_POLL_INTERVAL_SECONDS = 60.0
CLAUDE_OAUTH_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
GROK_BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
_CLAUDE_USAGE_TIMEOUT_SECONDS = 10.0
_CODEX_USAGE_TIMEOUT_SECONDS = 10.0
_GROK_USAGE_TIMEOUT_SECONDS = 10.0
_AGY_USAGE_TIMEOUT_SECONDS = 15.0

_MIRROR_WARN_INTERVAL_SECONDS = 300.0

_last_polled: dict[str, float] = {}
_last_mirror_warn: dict[str, float] = {}
_in_flight: dict[str, asyncio.Task[dict[str, Any]]] = {}
_tasks: set[asyncio.Task[dict[str, Any]]] = set()


def reset_state() -> None:
    _last_polled.clear()
    _last_mirror_warn.clear()
    for task in tuple(_tasks):
        if not task.done():
            task.cancel()
    _tasks.clear()
    _in_flight.clear()


async def drain() -> None:
    pending = tuple(_tasks)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def _signed_out_stderr(stderr: str) -> bool:
    lowered = (stderr or "").lower()
    return any(
        needle in lowered
        for needle in (
            "please sign in",
            "not logged in",
            "authentication required",
            "invalid_grant",
            "sign in to view",
        )
    )


def _run_isolated_agy_usage(
    executable: str,
    account_dir: Path,
    auth_slot: str,
    probe_root: Path,
) -> tuple[int, str, str, Path]:
    """Run ``agy usage --json`` in an isolated ``HOME`` using the pooled account's file token."""
    probe_root.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(probe_root, 0o700)
    probe_home = Path(tempfile.mkdtemp(prefix="agy-quota-", dir=str(probe_root)))
    os.chmod(probe_home, 0o700)
    gemini_dir = probe_home / ".gemini"
    gemini_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    account_pool.stage_agy_gemini_dir(gemini_dir, account_dir, auth_slot)

    env = agy._base_env()
    for key in list(env):
        if key in ("AGY_ADC_AUTH", "AGY_ACCOUNT") or key.startswith(("AGY_LLM_GATEWAY_", "AGY_ACP_")):
            env.pop(key, None)
    env["HOME"] = str(probe_home)
    env["USERPROFILE"] = str(probe_home)
    env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"

    proc = subprocess.run(
        [executable, "usage", "--json"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=_AGY_USAGE_TIMEOUT_SECONDS,
        check=False,
        env=env,
        cwd=str(probe_home),
    )
    return proc.returncode, proc.stdout or "", proc.stderr or "", probe_home


def _fetch_claude_oauth_usage(access_token: str) -> tuple[int, dict[str, Any] | None]:
    req = urllib.request.Request(
        CLAUDE_OAUTH_USAGE_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "claude-code/2.1.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=_CLAUDE_USAGE_TIMEOUT_SECONDS) as resp:
            body = resp.read(64 * 1024).decode("utf-8", errors="replace")
            data = json.loads(body)
            return resp.status, data if isinstance(data, dict) else None
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (OSError, ValueError):
        return 0, None


def _parse_claude_windows(payload: dict[str, Any], *, now: datetime) -> list[tuple[str, dict[str, Any]]]:
    found: list[tuple[str, dict[str, Any]]] = []
    for key, (window_name, minutes) in (
        ("five_hour", ("claude_5h", 300)),
        ("seven_day", ("claude_weekly", 7 * 24 * 60)),
    ):
        raw = payload.get(key)
        if not isinstance(raw, dict):
            continue
        util_raw = raw.get("utilization")
        if util_raw is None:
            util_raw = raw.get("used_percentage")
        if isinstance(util_raw, bool) or not isinstance(util_raw, (int, float)):
            continue
        util = float(util_raw)
        if util > 1.0:
            util = util / 100.0
        util = max(0.0, min(1.0, util))
        reset = None
        reset_raw = raw.get("resets_at")
        if isinstance(reset_raw, str) and reset_raw.strip():
            try:
                dt = datetime.fromisoformat(reset_raw.replace("Z", "+00:00"))
                if dt.tzinfo is not None and dt.astimezone(timezone.utc) > now:
                    reset = dt.astimezone(timezone.utc)
            except ValueError:
                pass
        fields: dict[str, Any] = {
            "quota_group": "all",
            "status": "rejected" if util >= 1.0 else "warning" if util >= 0.9 else "allowed",
            "utilization": util,
            "window_minutes": minutes,
            "source": "claude_oauth_usage",
            "observed_at": now,
        }
        if reset is not None:
            fields["resets_at"] = reset
        found.append((window_name, fields))
    return found


def _fetch_codex_wham_usage(access_token: str, account_id: str | None = None) -> tuple[int, dict[str, Any] | None]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "User-Agent": "Looper",
        "OpenAI-Beta": "codex-1",
        "originator": "codex_cli_rs",
        "Accept": "application/json",
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id
    req = urllib.request.Request(CODEX_USAGE_URL, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=_CODEX_USAGE_TIMEOUT_SECONDS) as resp:
            body = resp.read(64 * 1024).decode("utf-8", errors="replace")
            data = json.loads(body)
            return resp.status, data if isinstance(data, dict) else None
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (OSError, ValueError):
        return 0, None


def _parse_codex_windows(payload: dict[str, Any], *, now: datetime) -> list[tuple[str, dict[str, Any]]]:
    rate_limit = payload.get("rate_limit")
    container = rate_limit if isinstance(rate_limit, dict) else payload
    limit_reached = container.get("limit_reached") is True
    found: list[tuple[str, dict[str, Any]]] = []
    seen_names: set[str] = set()

    for key, default_minutes in (("primary_window", 300), ("secondary_window", 7 * 24 * 60)):
        raw = container.get(key)
        if not isinstance(raw, dict):
            continue
        util: float | None = None
        used_pct = raw.get("used_percent")
        if used_pct is not None and not isinstance(used_pct, bool) and isinstance(used_pct, (int, float)):
            # `used_percent` is always on a 0..100 scale (1 == 1%, never 100%).
            util = float(used_pct) / 100.0
        else:
            util_raw = raw.get("utilization")
            if util_raw is not None and not isinstance(util_raw, bool) and isinstance(util_raw, (int, float)):
                util = float(util_raw)
                if util > 1.0:
                    util /= 100.0
        if util is None:
            continue
        util = max(0.0, min(1.0, util))

        secs = raw.get("limit_window_seconds")
        if secs is not None and not isinstance(secs, bool) and isinstance(secs, (int, float)) and secs > 0:
            minutes = max(1, int(round(float(secs) / 60.0)))
        else:
            minutes = default_minutes

        if minutes <= 600:
            window_name = "codex_5h"
        elif minutes <= 20160:
            window_name = "codex_weekly"
        else:
            window_name = "codex_monthly"
        if window_name in seen_names:
            continue
        seen_names.add(window_name)

        reset: datetime | None = None
        parsed_reset = account_pool._parse_epoch_expiry(raw.get("reset_at"))
        if parsed_reset is not None and parsed_reset > now:
            reset = parsed_reset
        else:
            after_sec = raw.get("reset_after_seconds")
            if (
                after_sec is not None
                and not isinstance(after_sec, bool)
                and isinstance(after_sec, (int, float))
                and after_sec > 0
            ):
                reset = now + timedelta(seconds=float(after_sec))

        fields: dict[str, Any] = {
            "quota_group": "all",
            "status": "rejected" if util >= 1.0 or (limit_reached and util >= 1.0) else "warning" if util >= 0.9 else "allowed",
            "utilization": util,
            "window_minutes": minutes,
            "source": "codex_wham_usage",
            "observed_at": now,
            "resets_at": reset,
        }
        found.append((window_name, fields))
    return found


def _fetch_grok_billing(access_token: str, user_id: str | None = None) -> tuple[int, dict[str, Any] | None]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "X-XAI-Token-Auth": "xai-grok-cli",
        "Accept": "application/json",
        "User-Agent": "Looper",
    }
    if user_id:
        headers["x-userid"] = user_id
    req = urllib.request.Request(GROK_BILLING_URL, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=_GROK_USAGE_TIMEOUT_SECONDS) as resp:
            body = resp.read(64 * 1024).decode("utf-8", errors="replace")
            data = json.loads(body)
            return resp.status, data if isinstance(data, dict) else None
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (OSError, ValueError):
        return 0, None


def _parse_grok_windows(payload: dict[str, Any], *, now: datetime) -> list[tuple[str, dict[str, Any]]]:
    config = payload.get("config") if isinstance(payload.get("config"), dict) else payload
    current_period = config.get("currentPeriod") if isinstance(config.get("currentPeriod"), dict) else {}

    credit_pct = config.get("creditUsagePercent")
    if credit_pct is not None and not isinstance(credit_pct, bool) and isinstance(credit_pct, (int, float)):
        # `creditUsagePercent` is always on a 0..100 scale (1.0 == 1%, never 100%).
        util = max(0.0, min(1.0, float(credit_pct) / 100.0))
        period_type = str(current_period.get("type") or "").upper()
        if "MONTHLY" in period_type:
            window_name, minutes = "grok_monthly", 30 * 24 * 60
        elif "5H" in period_type or "HOUR" in period_type:
            window_name, minutes = "grok_5h", 300
        else:
            window_name, minutes = "grok_weekly", 7 * 24 * 60
        reset = (
            account_pool._parse_epoch_expiry(current_period.get("end"))
            or account_pool._parse_epoch_expiry(config.get("billingPeriodEnd"))
            or account_pool._parse_epoch_expiry(payload.get("billingPeriodEnd"))
        )
        fields: dict[str, Any] = {
            "quota_group": "all",
            "status": "rejected" if util >= 1.0 else "warning" if util >= 0.9 else "allowed",
            "utilization": util,
            "window_minutes": minutes,
            "source": "grok_billing",
            "observed_at": now,
            "resets_at": reset if (reset is not None and reset > now) else None,
        }
        return [(window_name, fields)]

    monthly_limit = config.get("monthlyLimit") if config.get("monthlyLimit") is not None else payload.get("monthlyLimit")
    used = config.get("used") if config.get("used") is not None else payload.get("used")
    if (
        monthly_limit is not None
        and used is not None
        and not isinstance(monthly_limit, bool)
        and not isinstance(used, bool)
        and isinstance(monthly_limit, (int, float))
        and isinstance(used, (int, float))
        and float(monthly_limit) > 0
    ):
        util = max(0.0, min(1.0, float(used) / float(monthly_limit)))
        reset = (
            account_pool._parse_epoch_expiry(config.get("billingPeriodEnd"))
            or account_pool._parse_epoch_expiry(payload.get("billingPeriodEnd"))
        )
        fields = {
            "quota_group": "all",
            "status": "rejected" if util >= 1.0 else "warning" if util >= 0.9 else "allowed",
            "utilization": util,
            "window_minutes": 30 * 24 * 60,
            "source": "grok_billing",
            "observed_at": now,
            "resets_at": reset if (reset is not None and reset > now) else None,
        }
        return [("grok_monthly", fields)]

    return []


async def _resolve_runtime_executable(runtime_type: str) -> str:
    try:
        runtimes = await db_registry.list_runtimes()
        for rt in runtimes:
            if rt.get("type") == runtime_type and rt.get("executable"):
                return str(rt["executable"])
    except Exception:
        pass
    if runtime_type == "agy":
        return agy.DEFAULT_EXECUTABLE
    return runtime_type


async def _mirror_primary_windows(
    provider_id: str,
    account_id: str,
    windows: list[tuple[str, dict[str, Any]]],
    *,
    record_id: int | None = None,
) -> None:
    """Keep legacy ``provider_limit_windows`` aligned with the pool's healthiest active account per window.

    Using the minimum utilization across active, non-cooling-down pooled accounts prevents
    background admission from flapping between paused and resumed whenever LRU rotates ``active[0]``
    between a near-limit account and a healthy sibling account.
    """
    if not windows:
        return
    try:
        if not await limit_signals.enabled():
            return
        accounts = await db_pool.list_accounts(provider_id)
        active = [row for row in accounts if row["status"] == "active"]
        if not active:
            return
        active_ids = {row["account_id"] for row in active}
        if account_id not in active_ids:
            return
        now = datetime.now(timezone.utc)
        all_windows = await db_pool.list_windows(provider_id=provider_id)
        cooldowns = await db_pool.list_cooldowns(provider_id=provider_id)
        for name, fields in windows:
            qgroup = str(fields.get("quota_group") or "all")
            healthy_ids = {
                aid
                for aid in active_ids
                if not account_pool._is_cooling_down(cooldowns, aid, qgroup, now)
            }
            candidate_ids = healthy_ids or active_ids
            candidates: list[dict[str, Any]] = []
            seen_accts: set[str] = set()
            for row in all_windows:
                aid = row.get("account_id")
                if aid not in candidate_ids or row.get("window_name") != name:
                    continue
                if row.get("resets_at") is not None and row["resets_at"] <= now:
                    continue
                seen_accts.add(aid)
                candidates.append(dict(row))
            if account_id in candidate_ids and account_id not in seen_accts:
                candidates.append({"account_id": account_id, "window_name": name, **fields})
            best_source = (
                min(
                    candidates,
                    key=lambda item: (
                        1 if item.get("status") == "rejected" else 0,
                        float(item["utilization"]) if item.get("utilization") is not None else 0.0,
                    ),
                )
                if candidates
                else fields
            )
            legacy_fields = {
                k: v
                for k, v in best_source.items()
                if k not in ("quota_group", "account_id", "provider_id", "window_name")
            }
            legacy_fields["record_id"] = record_id
            await db_limits.upsert(provider_id, name, legacy_fields)
    except Exception as exc:
        now_mono = time.monotonic()
        last_warn = _last_mirror_warn.get(provider_id)
        if last_warn is None or (now_mono - last_warn) >= _MIRROR_WARN_INTERVAL_SECONDS:
            _last_mirror_warn[provider_id] = now_mono
            logger.warning(
                "could not mirror pooled windows into provider_limit_windows for %s (%s)",
                provider_id,
                type(exc).__name__,
            )
        else:
            logger.debug("could not mirror pooled windows into provider_limit_windows", exc_info=True)


async def poll_account_usage(
    account_id: str,
    *,
    runtime_root: Path | None = None,
    executable: str | None = None,
    record_id: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Poll one pooled account's quota/login health and persist windows."""
    root = runtime_root if runtime_root is not None else instructions.runtime_root()
    row = await db_pool.get_account(account_id)
    if row is None:
        return {"account_id": account_id, "ok": False, "error": "account not found", "windows": []}
    runtime_type = row["runtime_type"]
    provider_id = row["provider_id"]
    current_time = now or datetime.now(timezone.utc)
    account_dir = account_pool.resolve_account_dir(root, row["storage_relpath"])

    if runtime_type == "agy":
        exe = executable or await _resolve_runtime_executable("agy")
        if not exe or not os.path.isabs(exe) or not await asyncio.to_thread(os.path.exists, exe):
            await db_pool.touch_quota_polled(account_id, polled_at=current_time, last_error="agy executable not found")
            return {"account_id": account_id, "ok": False, "error": "agy executable not found", "windows": []}
        probe_root = root.absolute() / ".local" / "agy" / "usage-probes"
        probe_home: Path | None = None
        try:
            rc, stdout, stderr, probe_home = await asyncio.to_thread(
                _run_isolated_agy_usage, exe, account_dir, row["auth_slot"], probe_root
            )
            await account_pool.sync_refreshed_agy_token(
                probe_home / ".gemini",
                account_id,
                auth_slot=row["auth_slot"],
                storage_relpath=row["storage_relpath"],
                runtime_root=root,
            )
            if rc != 0 and _signed_out_stderr(stderr):
                resynced_id = await account_pool.try_resync_provider_from_host(
                    provider_id,
                    "agy",
                    force=True,
                    runtime_root=root,
                    now=current_time,
                )
                if resynced_id == account_id:
                    await db_pool.touch_quota_polled(account_id, polled_at=current_time, last_error="")
                    return {"account_id": account_id, "ok": False, "error": "resynced from host", "windows": []}
                expired_refreshable = await asyncio.to_thread(
                    account_pool._vault_has_expired_refreshable_token,
                    "agy",
                    row["auth_slot"],
                    row["storage_relpath"],
                    root,
                    current_time,
                )
                if expired_refreshable:
                    await db_pool.touch_quota_polled(
                        account_id, polled_at=current_time, last_error="transient auth refresh failed"
                    )
                    return {
                        "account_id": account_id,
                        "ok": False,
                        "error": "transient auth refresh failed",
                        "windows": [],
                    }
                await db_pool.mark_account_status(account_id, "signed_out", last_error="sign-in required")
                await db_pool.touch_quota_polled(account_id, polled_at=current_time)
                return {"account_id": account_id, "ok": False, "error": "sign-in required", "windows": []}
            if rc != 0:
                await db_pool.touch_quota_polled(
                    account_id, polled_at=current_time, last_error=f"agy usage exited {rc}"
                )
                return {"account_id": account_id, "ok": False, "error": f"agy usage exited {rc}", "windows": []}
            parsed = agy_usage.parse(stdout, now=current_time)
            enriched: list[tuple[str, dict[str, Any]]] = []
            for win_name, fields in parsed:
                group = agy_usage.window_quota_group(win_name)
                full_fields = {**fields, "quota_group": group, "record_id": record_id}
                await db_pool.upsert_window(account_id, provider_id, win_name, full_fields)
                enriched.append((win_name, full_fields))
            if row["status"] == "signed_out" and enriched:
                await db_pool.mark_account_status(account_id, "active", last_error="")
            await db_pool.touch_quota_polled(account_id, polled_at=current_time, last_error="")
            await _mirror_primary_windows(provider_id, account_id, enriched, record_id=record_id)
            return {"account_id": account_id, "ok": True, "windows": [name for name, _ in enriched]}
        except Exception as exc:
            err = f"agy usage poll failed: {type(exc).__name__}"
            await db_pool.touch_quota_polled(account_id, polled_at=current_time, last_error=err)
            return {"account_id": account_id, "ok": False, "error": err, "windows": []}
        finally:
            if probe_home is not None:
                await asyncio.to_thread(shutil.rmtree, probe_home, True)

    if runtime_type == "claude-code":
        raw_bytes = account_pool._read_bounded_regular(account_dir / account_pool.CLAUDE_CREDENTIALS_FILE)
        if not raw_bytes:
            await db_pool.mark_account_status(account_id, "signed_out", last_error="credentials missing")
            return {"account_id": account_id, "ok": False, "error": "credentials missing", "windows": []}
        try:
            cred = json.loads(raw_bytes.decode("utf-8"))
            token = ((cred.get("claudeAiOauth") or {}) if isinstance(cred, dict) else {}).get("accessToken")
        except (ValueError, UnicodeDecodeError):
            token = None
        if not isinstance(token, str) or not token.strip():
            await db_pool.mark_account_status(account_id, "signed_out", last_error="accessToken missing")
            return {"account_id": account_id, "ok": False, "error": "accessToken missing", "windows": []}
        status_code, payload = await asyncio.to_thread(_fetch_claude_oauth_usage, token)
        if status_code == 401:
            await db_pool.mark_account_status(account_id, "signed_out", last_error="OAuth token expired (401)")
            await db_pool.touch_quota_polled(account_id, polled_at=current_time)
            return {"account_id": account_id, "ok": False, "error": "OAuth token expired (401)", "windows": []}
        if status_code != 200 or payload is None:
            err = f"claude usage request failed (status {status_code})"
            await db_pool.touch_quota_polled(account_id, polled_at=current_time, last_error=err)
            return {"account_id": account_id, "ok": False, "error": err, "windows": []}
        windows = _parse_claude_windows(payload, now=current_time)
        for win_name, fields in windows:
            await db_pool.upsert_window(account_id, provider_id, win_name, {**fields, "record_id": record_id})
        await db_pool.touch_quota_polled(account_id, polled_at=current_time, last_error="")
        await _mirror_primary_windows(provider_id, account_id, windows, record_id=record_id)
        return {"account_id": account_id, "ok": True, "windows": [name for name, _ in windows]}

    if runtime_type == "codex":
        target = account_dir / account_pool.CODEX_CREDENTIALS_FILE
        raw_bytes = account_pool._read_bounded_regular(target)
        if not raw_bytes:
            await db_pool.mark_account_status(account_id, "signed_out", last_error="credentials missing")
            await db_pool.touch_quota_polled(account_id, polled_at=current_time)
            return {"account_id": account_id, "ok": False, "error": "credentials missing", "windows": []}
        access_token: str | None = None
        acct_claim: str | None = None
        try:
            cred = json.loads(raw_bytes.decode("utf-8"))
            if isinstance(cred, dict):
                tokens = cred.get("tokens")
                token_map = tokens if isinstance(tokens, dict) else cred
                raw_tok = token_map.get("access_token")
                if isinstance(raw_tok, str) and raw_tok.strip():
                    access_token = raw_tok.strip()
                raw_acct = token_map.get("account_id")
                if isinstance(raw_acct, str) and raw_acct.strip():
                    acct_claim = raw_acct.strip()
        except (ValueError, UnicodeDecodeError):
            access_token = None

        usage_err = ""
        if access_token:
            status_code, payload = await asyncio.to_thread(_fetch_codex_wham_usage, access_token, acct_claim)
            if status_code == 401:
                await db_pool.mark_account_status(account_id, "signed_out", last_error="OAuth token expired (401)")
                await db_pool.touch_quota_polled(account_id, polled_at=current_time)
                return {"account_id": account_id, "ok": False, "error": "OAuth token expired (401)", "windows": []}
            if status_code == 200 and payload is not None:
                windows = _parse_codex_windows(payload, now=current_time)
                for win_name, fields in windows:
                    await db_pool.upsert_window(account_id, provider_id, win_name, {**fields, "record_id": record_id})
                if row["status"] == "signed_out":
                    await db_pool.mark_account_status(account_id, "active", last_error="")
                await db_pool.touch_quota_polled(account_id, polled_at=current_time, last_error="")
                await _mirror_primary_windows(provider_id, account_id, windows, record_id=record_id)
                return {
                    "account_id": account_id,
                    "ok": True,
                    "windows": [name for name, _ in windows],
                    "login_state": "chatgpt",
                }
            usage_err = f"codex usage request failed (status {status_code})"

        exe = executable or await _resolve_runtime_executable("codex")
        status = await asyncio.to_thread(codex_login.probe_login, exe, target)
        if status.state is codex_login.LoginState.NOT_LOGGED_IN:
            await db_pool.mark_account_status(account_id, "signed_out", last_error=status.detail)
        elif status.state is codex_login.LoginState.CHATGPT:
            if row["status"] == "signed_out":
                await db_pool.mark_account_status(account_id, "active", last_error="")
        await db_pool.touch_quota_polled(account_id, polled_at=current_time, last_error=usage_err)
        return {"account_id": account_id, "ok": not usage_err, "error": usage_err or None, "windows": [], "login_state": status.state.value}

    if runtime_type == "grok":
        target = account_dir / account_pool.GROK_CREDENTIALS_FILE
        raw_bytes = account_pool._read_bounded_regular(target)
        if not raw_bytes:
            await db_pool.mark_account_status(account_id, "signed_out", last_error="credentials missing")
            await db_pool.touch_quota_polled(account_id, polled_at=current_time)
            return {"account_id": account_id, "ok": False, "error": "credentials missing", "windows": []}
        try:
            raw_text = raw_bytes.decode("utf-8")
            parsed = account_pool.parse_codex_family_credential("grok", raw_text)
            payload_obj = json.loads(raw_text)
            selected_entry = (
                account_pool._select_grok_auth_entry(payload_obj) if isinstance(payload_obj, dict) else None
            )
            is_cursor_session = selected_entry is not None and selected_entry[0] == "cursor::session"
        except (account_pool.AccountPoolError, ValueError, UnicodeDecodeError):
            await db_pool.mark_account_status(account_id, "signed_out", last_error="invalid grok credentials")
            await db_pool.touch_quota_polled(account_id, polled_at=current_time)
            return {"account_id": account_id, "ok": False, "error": "invalid grok credentials", "windows": []}

        status_code, payload = await asyncio.to_thread(
            _fetch_grok_billing, parsed.access_token, parsed.sub or None
        )
        if status_code in (401, 403):
            if is_cursor_session:
                await db_pool.touch_quota_polled(account_id, polled_at=current_time, last_error="")
                return {"account_id": account_id, "ok": True, "windows": []}
            err = f"Grok OAuth token expired ({status_code})"
            await db_pool.mark_account_status(account_id, "signed_out", last_error=err)
            await db_pool.touch_quota_polled(account_id, polled_at=current_time)
            return {"account_id": account_id, "ok": False, "error": err, "windows": []}
        if status_code != 200 or payload is None:
            err = f"grok billing request failed (status {status_code})"
            await db_pool.touch_quota_polled(account_id, polled_at=current_time, last_error=err)
            return {"account_id": account_id, "ok": False, "error": err, "windows": []}
        windows = _parse_grok_windows(payload, now=current_time)
        for win_name, fields in windows:
            await db_pool.upsert_window(account_id, provider_id, win_name, {**fields, "record_id": record_id})
        if row["status"] == "signed_out":
            await db_pool.mark_account_status(account_id, "active", last_error="")
        await db_pool.touch_quota_polled(account_id, polled_at=current_time, last_error="")
        await _mirror_primary_windows(provider_id, account_id, windows, record_id=record_id)
        return {"account_id": account_id, "ok": True, "windows": [name for name, _ in windows]}

    await db_pool.touch_quota_polled(account_id, polled_at=current_time)
    return {"account_id": account_id, "ok": True, "windows": []}


def schedule_poll_account(
    account_id: str,
    *,
    runtime_root: Path | None = None,
    record_id: int | None = None,
    force: bool = False,
) -> asyncio.Task[dict[str, Any]] | None:
    """Schedule a debounced non-blocking background quota poll for one pooled account."""
    now_mono = time.monotonic()
    last = _last_polled.get(account_id)
    if not force and (account_id in _in_flight or (last is not None and (now_mono - last) < MIN_POLL_INTERVAL_SECONDS)):
        return None
    _last_polled[account_id] = now_mono
    task: asyncio.Task[dict[str, Any]] = asyncio.create_task(
        poll_account_usage(account_id, runtime_root=runtime_root, record_id=record_id)
    )
    _tasks.add(task)
    _in_flight[account_id] = task

    def _cleanup(done: asyncio.Task[dict[str, Any]]) -> None:
        _tasks.discard(done)
        if _in_flight.get(account_id) is done:
            _in_flight.pop(account_id, None)
        if not done.cancelled():
            exc = done.exception()
            if exc is not None:
                logger.debug("pool quota background poll failed for %s", account_id, exc_info=exc)

    task.add_done_callback(_cleanup)
    return task


async def poll_provider_accounts(
    *,
    provider_id: str | None = None,
    account_id: str | None = None,
    runtime_root: Path | None = None,
    stagger_seconds: float = 0.0,
) -> list[dict[str, Any]]:
    if account_id is not None:
        return [await poll_account_usage(account_id, runtime_root=runtime_root)]
    accounts = await db_pool.list_accounts(provider_id)
    results: list[dict[str, Any]] = []
    for idx, row in enumerate(accounts):
        if row["status"] == "paused":
            continue
        if idx > 0 and stagger_seconds > 0:
            await asyncio.sleep(stagger_seconds)
        results.append(await poll_account_usage(row["account_id"], runtime_root=runtime_root))
    return results


class PoolQuotaPoller:
    """Periodic background quota poller for pooled OAuth accounts (no-op when pool is empty)."""

    def __init__(
        self,
        *,
        runtime_root: Path | None = None,
        interval_seconds: float = POLL_INTERVAL_SECONDS,
        stagger_seconds: float = POLL_STAGGER_SECONDS,
    ) -> None:
        self._runtime_root = runtime_root
        self._interval = max(30.0, float(interval_seconds))
        self._stagger = max(0.0, float(stagger_seconds))
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="looper-pool-quota-poller")

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                async with asyncio.timeout(5.0):
                    await asyncio.gather(task, return_exceptions=True)
            except TimeoutError:
                pass
        await drain()

    async def _loop(self) -> None:
        # Initial slight delay so startup stays snappy.
        try:
            async with asyncio.timeout(15.0):
                await self._stop_event.wait()
                return
        except TimeoutError:
            pass
        while not self._stop_event.is_set():
            try:
                accounts = await db_pool.list_accounts()
                active = [row for row in accounts if row["status"] == "active"]
                for idx, row in enumerate(active):
                    if self._stop_event.is_set():
                        return
                    if idx > 0 and self._stagger > 0:
                        try:
                            async with asyncio.timeout(self._stagger):
                                await self._stop_event.wait()
                                return
                        except TimeoutError:
                            pass
                    try:
                        async with asyncio.timeout(30.0):
                            await poll_account_usage(row["account_id"], runtime_root=self._runtime_root)
                    except (TimeoutError, Exception):
                        logger.debug("periodic pool quota poll failed for %s", row["account_id"], exc_info=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("periodic pool quota sweep failed", exc_info=True)
            try:
                async with asyncio.timeout(self._interval):
                    await self._stop_event.wait()
                    return
            except TimeoutError:
                pass
