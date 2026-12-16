"""Fast, path-confined scanner and transcript importer for local coding-agent CLI sessions.

Discovers and imports native local transcripts from:
- ``claude-code`` (``~/.claude/projects/*/*.jsonl``)
- ``codex`` (``~/.codex/sessions/**/*.jsonl`` & ``~/.codex/archived_sessions/*.jsonl``)
- ``agy`` (``~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl``)
- ``pi`` (``~/.pi/agent/sessions/**/*.jsonl``)
- ``grok`` (``~/.grok/sessions/**/*.jsonl``)

All filesystem I/O is synchronous and intended to run inside ``asyncio.to_thread`` so
the server event loop never blocks. Callers pass only validated ``(provider, external_id)``
pairs — never arbitrary paths — and every resolved file is verified with
``Path.resolve().is_relative_to(root)``.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SUPPORTED_PROVIDERS: tuple[str, ...] = ("claude-code", "codex", "agy", "pi", "grok")
PROVIDER_LABELS: dict[str, str] = {
    "claude-code": "Claude Code",
    "codex": "Codex",
    "agy": "Agy",
    "pi": "Pi",
    "grok": "Grok",
}
PROVIDER_CLI_BINARIES: dict[str, str] = {
    "claude-code": "claude",
    "codex": "codex",
    "agy": "agy",
    "pi": "pi",
    "grok": "grok",
}
MAX_CLI_HANDOFF_TURNS = 40
MAX_CLI_HANDOFF_TURN_CHARS = 3_000

HEAD_READ_BYTES = 64 * 1024
TAIL_READ_BYTES = 64 * 1024
MAX_IMPORT_LINE_BYTES = 2 * 1024 * 1024
MAX_IMPORT_MESSAGES = 200
MAX_MESSAGE_CHARS = 24_000
MAX_HANDOFF_CHARS = 6_000
MAX_PREVIEW_CHARS = 180
MAX_SCAN_FILES = 220

_RE_EXTERNAL_ID = re.compile(r"^[A-Za-z0-9._:-]{4,128}$")
_RE_USER_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_RE_ACTIVE_WORKSPACE = re.compile(r"Active Workspaces:\s*\n\s*-\s*(/\S+)")
_RE_CODEX_ROLLOUT_UUID = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")

_EPHEMERAL_TOKENS = (
    "/tmp/",
    "/private/tmp/",
    "/var/folders/",
    "/private/var/folders/",
    "/.looper/",
    "/.loopx/",
    "/pytest-of-",
    "-private-var-folders-",
    "-private-tmp-",
    "-tmp-",
    "--looper-",
    "--loopx-",
)

_SYNTHETIC_PROMPT_PREFIXES = (
    "<local-command-",
    "<command-name>",
    "<command-message>",
    "<environment_context>",
    "<permissions instructions>",
    "<turn_aborted>",
    "<SYSTEM_MESSAGE>",
    "<CONTEXT_SUMMARY>",
    "# AGENTS.md instructions",
    "AGENTS.md instructions",
)


class SessionImportError(ValueError):
    """Raised when an import request is invalid or the session cannot be resolved."""


@dataclass(frozen=True)
class ParsedMessage:
    role: str  # "user" | "assistant"
    content: str
    created_at: datetime


@dataclass(frozen=True)
class ParsedSession:
    provider: str
    external_id: str
    title: str
    cwd: str
    cwd_exists: bool
    git_branch: str
    messages: list[ParsedMessage]
    handoff_brief: str
    last_activity_at: str
    total_turns: int = 0


def validate_provider(provider: str) -> str:
    clean = (provider or "").strip().lower()
    if clean not in SUPPORTED_PROVIDERS:
        raise SessionImportError(f"unsupported provider {provider!r}")
    return clean


def validate_external_id(external_id: str) -> str:
    clean = (external_id or "").strip()
    if not clean or ".." in clean or "/" in clean or "\\" in clean or not _RE_EXTERNAL_ID.match(clean):
        raise SessionImportError("invalid external_id")
    return clean


def _provider_roots(provider: str, home: Path) -> list[Path]:
    if provider == "claude-code":
        return [home / ".claude" / "projects"]
    if provider == "codex":
        return [home / ".codex" / "sessions", home / ".codex" / "archived_sessions"]
    if provider == "agy":
        return [home / ".gemini" / "antigravity-cli" / "brain"]
    if provider == "pi":
        return [home / ".pi" / "agent" / "sessions"]
    if provider == "grok":
        return [home / ".grok" / "sessions"]
    return []


def _is_ephemeral_text(value: str) -> bool:
    if not value:
        return False
    lower = value.lower()
    return any(tok in lower for tok in _EPHEMERAL_TOKENS)


def _collapse_whitespace(text: str, *, max_len: int = MAX_PREVIEW_CHARS) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(1, max_len - 1)].rstrip() + "…"


def _parse_iso_timestamp(value: Any, *, fallback: datetime) -> datetime:
    if isinstance(value, (int, float)) and value > 0:
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, timezone.utc)
        except (OSError, OverflowError, ValueError):
            return fallback
    if isinstance(value, str) and value.strip():
        raw = value.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(raw)
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return fallback
    return fallback


def _is_synthetic_user_text(text: str) -> bool:
    stripped = text.lstrip()
    if not stripped:
        return True
    return any(stripped.startswith(prefix) for prefix in _SYNTHETIC_PROMPT_PREFIXES)


def _extract_claude_content(raw_content: Any) -> tuple[str, list[str]]:
    if isinstance(raw_content, str):
        return raw_content.strip(), []
    if not isinstance(raw_content, list):
        return "", []
    texts: list[str] = []
    tools: list[str] = []
    for block in raw_content:
        if not isinstance(block, Mapping):
            continue
        btype = block.get("type")
        if btype in ("text", "input_text", "output_text"):
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                texts.append(text.strip())
        elif btype == "tool_use":
            name = block.get("name")
            if isinstance(name, str) and name.strip():
                tools.append(name.strip())
    return "\n\n".join(texts).strip(), tools


def _extract_codex_message_content(raw_content: Any) -> str:
    if isinstance(raw_content, str):
        return raw_content.strip()
    if not isinstance(raw_content, list):
        return ""
    texts: list[str] = []
    for block in raw_content:
        if not isinstance(block, Mapping):
            continue
        btype = block.get("type")
        if btype in ("input_text", "output_text", "text"):
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                texts.append(text.strip())
    return "\n\n".join(texts).strip()


def _extract_agy_user_text(raw_content: Any) -> tuple[str, str]:
    if not isinstance(raw_content, str):
        return "", ""
    cwd = ""
    ws_match = _RE_ACTIVE_WORKSPACE.search(raw_content)
    if ws_match:
        cwd = ws_match.group(1).strip()
    req_match = _RE_USER_REQUEST.search(raw_content)
    if req_match:
        return req_match.group(1).strip(), cwd
    stripped = raw_content.strip()
    if _is_synthetic_user_text(stripped):
        return "", cwd
    return stripped, cwd


def _derive_external_id(provider: str, path: Path) -> str:
    if provider == "agy":
        # .../<brain_uuid>/.system_generated/logs/transcript.jsonl
        return path.parents[2].name
    stem = path.stem
    if provider == "codex":
        m = _RE_CODEX_ROLLOUT_UUID.search(stem)
        if m:
            return m.group(1)
    return stem


def _collect_candidate_files(
    provider: str,
    home: Path,
    *,
    include_ephemeral: bool,
) -> list[tuple[float, int, str, Path]]:
    """Collect ``(mtime, size, external_id, path)`` for ``provider`` without reading file contents."""
    found: list[tuple[float, int, str, Path]] = []
    for root in _provider_roots(provider, home):
        if not root.is_dir():
            continue
        try:
            resolved_root = root.resolve()
        except OSError:
            continue

        if provider == "claude-code":
            try:
                with os.scandir(resolved_root) as proj_iter:
                    for proj_entry in proj_iter:
                        if not proj_entry.is_dir(follow_symlinks=False):
                            continue
                        if not include_ephemeral and _is_ephemeral_text(proj_entry.name):
                            continue
                        try:
                            with os.scandir(proj_entry.path) as f_iter:
                                for f_entry in f_iter:
                                    if not f_entry.name.endswith(".jsonl") or not f_entry.is_file(follow_symlinks=False):
                                        continue
                                    st = f_entry.stat(follow_symlinks=False)
                                    if st.st_size <= 0:
                                        continue
                                    fpath = Path(f_entry.path)
                                    found.append((st.st_mtime, st.st_size, _derive_external_id(provider, fpath), fpath))
                        except OSError:
                            continue
            except OSError:
                continue

        elif provider == "agy":
            try:
                with os.scandir(resolved_root) as conv_iter:
                    for conv_entry in conv_iter:
                        if not conv_entry.is_dir(follow_symlinks=False):
                            continue
                        if not _RE_EXTERNAL_ID.match(conv_entry.name):
                            continue
                        tf = Path(conv_entry.path) / ".system_generated" / "logs" / "transcript.jsonl"
                        try:
                            resolved_tf = tf.resolve()
                            if not resolved_tf.is_relative_to(resolved_root):
                                continue
                            st = resolved_tf.stat()
                        except OSError:
                            continue
                        if st.st_size > 0:
                            found.append((st.st_mtime, st.st_size, conv_entry.name, resolved_tf))
            except OSError:
                continue

        else:
            # codex, pi, grok: walk nested year/month/day or flat session directories.
            for dirpath, _dirnames, filenames in os.walk(resolved_root):
                try:
                    rel_dir = str(Path(dirpath).relative_to(resolved_root))
                except ValueError:
                    continue
                if rel_dir != "." and not include_ephemeral and _is_ephemeral_text(rel_dir):
                    continue
                for fname in filenames:
                    if not fname.endswith(".jsonl"):
                        continue
                    fpath = Path(dirpath) / fname
                    try:
                        resolved = fpath.resolve()
                        if not resolved.is_relative_to(resolved_root) or not resolved.is_file():
                            continue
                        st = resolved.stat()
                    except OSError:
                        continue
                    if st.st_size <= 0:
                        continue
                    found.append((st.st_mtime, st.st_size, _derive_external_id(provider, fpath), resolved))

    found.sort(key=lambda item: item[0], reverse=True)
    return found


def _read_head_tail_lines(path: Path, size: int) -> list[str]:
    """Read only the first 64 KiB and last 64 KiB of ``path`` as complete JSONL lines."""
    lines: list[str] = []
    with path.open("rb") as fh:
        head = fh.read(HEAD_READ_BYTES)
        if size <= HEAD_READ_BYTES:
            chunks = [head]
        else:
            tail_offset = max(HEAD_READ_BYTES, size - TAIL_READ_BYTES)
            fh.seek(tail_offset)
            tail = fh.read(TAIL_READ_BYTES)
            # Drop potentially truncated partial line at the start of tail.
            nl = tail.find(b"\n")
            if nl != -1:
                tail = tail[nl + 1 :]
            chunks = [head, tail]
    for idx, chunk in enumerate(chunks):
        text = chunk.decode("utf-8", errors="replace")
        raw_lines = text.splitlines()
        # Drop last line of head chunk if we didn't read the whole file (may be mid-line).
        if idx == 0 and len(chunks) > 1 and raw_lines:
            raw_lines = raw_lines[:-1]
        lines.extend(raw_lines)
    return lines


def _extract_turn_from_record(
    provider: str,
    obj: Mapping[str, Any],
    *,
    fallback_dt: datetime,
) -> tuple[str | None, str, datetime, dict[str, str]]:
    """Parse one JSONL object -> ``(role_or_None, text, dt, meta_updates)``."""
    meta: dict[str, str] = {}
    rec_type = str(obj.get("type") or "")

    if provider == "claude-code":
        if obj.get("isSidechain") is True:
            return None, "", fallback_dt, meta
        if isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
            meta["cwd"] = obj["cwd"].strip()
        if isinstance(obj.get("gitBranch"), str) and obj["gitBranch"].strip():
            meta["git_branch"] = obj["gitBranch"].strip()
        if rec_type == "custom-title" and isinstance(obj.get("customTitle"), str):
            meta["title"] = obj["customTitle"].strip()
            return None, "", fallback_dt, meta
        if rec_type == "summary" and isinstance(obj.get("summary"), str):
            meta["title"] = obj["summary"].strip()
            return None, "", fallback_dt, meta
        if rec_type not in ("user", "assistant"):
            return None, "", fallback_dt, meta
        msg = obj.get("message")
        if not isinstance(msg, Mapping):
            return None, "", fallback_dt, meta
        role = str(msg.get("role") or rec_type)
        if role not in ("user", "assistant"):
            return None, "", fallback_dt, meta
        text, tools = _extract_claude_content(msg.get("content"))
        if role == "user" and _is_synthetic_user_text(text):
            return None, "", fallback_dt, meta
        if role == "assistant" and not text and tools:
            text = f"[工具调用: {', '.join(tools[:6])}]"
        dt = _parse_iso_timestamp(obj.get("timestamp"), fallback=fallback_dt)
        return role, text, dt, meta

    if provider == "codex":
        payload = obj.get("payload") if isinstance(obj.get("payload"), Mapping) else {}
        if rec_type == "session_meta":
            if isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                meta["cwd"] = payload["cwd"].strip()
            git_info = payload.get("git")
            if isinstance(git_info, Mapping) and isinstance(git_info.get("branch"), str):
                meta["git_branch"] = git_info["branch"].strip()
            return None, "", fallback_dt, meta
        if rec_type == "turn_context":
            if isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                meta["cwd"] = payload["cwd"].strip()
            return None, "", fallback_dt, meta
        if rec_type == "response_item" and payload.get("type") == "message":
            role = str(payload.get("role") or "")
            if role not in ("user", "assistant"):
                return None, "", fallback_dt, meta
            text = _extract_codex_message_content(payload.get("content"))
            if role == "user" and _is_synthetic_user_text(text):
                return None, "", fallback_dt, meta
            dt = _parse_iso_timestamp(obj.get("timestamp"), fallback=fallback_dt)
            return role, text, dt, meta
        if rec_type == "event_msg":
            ev_type = str(payload.get("type") or "")
            if ev_type == "user_message" and isinstance(payload.get("message"), str):
                text = payload["message"].strip()
                if not _is_synthetic_user_text(text):
                    dt = _parse_iso_timestamp(obj.get("timestamp"), fallback=fallback_dt)
                    return "user", text, dt, meta
            if ev_type == "agent_message" and isinstance(payload.get("message"), str):
                text = payload["message"].strip()
                if text:
                    dt = _parse_iso_timestamp(obj.get("timestamp"), fallback=fallback_dt)
                    return "assistant", text, dt, meta
        return None, "", fallback_dt, meta

    if provider == "agy":
        dt = _parse_iso_timestamp(obj.get("created_at"), fallback=fallback_dt)
        if rec_type == "USER_INPUT":
            text, cwd = _extract_agy_user_text(obj.get("content"))
            if cwd:
                meta["cwd"] = cwd
            return ("user", text, dt, meta) if text else (None, "", dt, meta)
        if rec_type == "PLANNER_RESPONSE":
            raw_text = obj.get("content")
            text = raw_text.strip() if isinstance(raw_text, str) else ""
            if not text and isinstance(obj.get("tool_calls"), list) and obj["tool_calls"]:
                names = [
                    str(tc.get("name") or "").strip()
                    for tc in obj["tool_calls"]
                    if isinstance(tc, Mapping) and tc.get("name")
                ]
                if names:
                    text = f"[工具调用: {', '.join(names[:6])}]"
            return ("assistant", text, dt, meta) if text else (None, "", dt, meta)
        return None, "", dt, meta

    # Generic JSONL (pi / grok)
    if isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
        meta["cwd"] = obj["cwd"].strip()
    if isinstance(obj.get("gitBranch"), str) and obj["gitBranch"].strip():
        meta["git_branch"] = obj["gitBranch"].strip()
    msg_obj = obj.get("message") if isinstance(obj.get("message"), Mapping) else obj
    role = str(msg_obj.get("role") or "")
    if role not in ("user", "assistant"):
        return None, "", fallback_dt, meta
    text, tools = _extract_claude_content(msg_obj.get("content"))
    if role == "user" and _is_synthetic_user_text(text):
        return None, "", fallback_dt, meta
    if role == "assistant" and not text and tools:
        text = f"[工具调用: {', '.join(tools[:6])}]"
    dt = _parse_iso_timestamp(obj.get("timestamp") or obj.get("created_at"), fallback=fallback_dt)
    return role, text, dt, meta


def _match_project(cwd: str, projects: Sequence[Mapping[str, Any]]) -> tuple[str | None, str | None]:
    if not cwd or not projects:
        return None, None
    norm_cwd = os.path.normpath(cwd)
    best: tuple[int, str, str] | None = None
    for proj in projects:
        work_dir = str(proj.get("work_dir") or "").strip()
        if not work_dir:
            continue
        norm_proj = os.path.normpath(work_dir)
        if norm_cwd == norm_proj or norm_cwd.startswith(norm_proj + os.sep):
            score = len(norm_proj)
            if best is None or score > best[0]:
                best = (score, str(proj.get("id") or ""), str(proj.get("name") or proj.get("id") or ""))
    return (best[1], best[2]) if best is not None else (None, None)


def _cwd_matches_filter(cwd: str, cwd_filter: str) -> bool:
    if not cwd_filter:
        return True
    if not cwd:
        return False
    norm_cwd = os.path.normpath(cwd)
    norm_filter = os.path.normpath(cwd_filter)
    return norm_cwd == norm_filter or norm_cwd.startswith(norm_filter + os.sep)


def _inspect_session_metadata(
    provider: str,
    external_id: str,
    path: Path,
    *,
    mtime: float,
    size: int,
    projects: Sequence[Mapping[str, Any]],
    imported_map: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any] | None:
    fallback_dt = datetime.fromtimestamp(mtime, timezone.utc)
    try:
        raw_lines = _read_head_tail_lines(path, size)
    except OSError:
        return None

    cwd = ""
    git_branch = ""
    explicit_title = ""
    first_prompt = ""
    last_prompt = ""
    msg_count = 0
    latest_dt = fallback_dt

    for line in raw_lines:
        stripped = line.strip()
        if not stripped or not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(obj, Mapping):
            continue
        role, text, dt, meta = _extract_turn_from_record(provider, obj, fallback_dt=fallback_dt)
        if meta.get("cwd") and not cwd:
            cwd = meta["cwd"]
        if meta.get("git_branch") and not git_branch:
            git_branch = meta["git_branch"]
        if meta.get("title"):
            explicit_title = meta["title"]
        if dt > latest_dt:
            latest_dt = dt
        if role and text:
            msg_count += 1
            if role == "user":
                if not first_prompt:
                    first_prompt = _collapse_whitespace(text)
                last_prompt = _collapse_whitespace(text)

    if msg_count == 0 and not explicit_title:
        return None

    title = _collapse_whitespace(explicit_title or first_prompt or f"{PROVIDER_LABELS[provider]} {external_id[:8]}", max_len=90)
    cwd_exists = bool(cwd and os.path.isdir(cwd))
    proj_id, proj_name = _match_project(cwd, projects)
    imp_entry = imported_map.get(f"{provider}:{external_id}")
    imported_sid = str(imp_entry["session_id"]) if isinstance(imp_entry, Mapping) and imp_entry.get("session_id") else None

    return {
        "provider": provider,
        "provider_label": PROVIDER_LABELS[provider],
        "external_id": external_id,
        "title": title,
        "first_prompt_preview": first_prompt,
        "last_prompt_preview": last_prompt,
        "cwd": cwd,
        "cwd_exists": cwd_exists,
        "git_branch": git_branch,
        "matched_project_id": proj_id,
        "matched_project_name": proj_name,
        "estimated_messages": msg_count,
        "last_activity_at": latest_dt.isoformat(),
        "file_size_bytes": size,
        "imported_session_id": imported_sid,
    }


def scan_importable_sessions(
    *,
    providers: Sequence[str] | None = None,
    cwd_filter: str | None = None,
    query: str | None = None,
    include_ephemeral: bool = False,
    limit: int = 50,
    home_dir: Path | None = None,
    projects: Sequence[Mapping[str, Any]] = (),
    imported_map: Mapping[str, Mapping[str, Any]] = {},
) -> dict[str, Any]:
    """Discover recent local CLI sessions across requested providers (sync; run in ``asyncio.to_thread``)."""
    home = (home_dir or Path.home()).resolve()
    chosen_providers = (
        tuple(validate_provider(p) for p in providers) if providers else SUPPORTED_PROVIDERS
    )
    capped_limit = max(1, min(int(limit), 200))
    needle = (query or "").strip().lower()
    norm_cwd_filter = (cwd_filter or "").strip()

    all_candidates: list[tuple[float, int, str, str, Path]] = []
    for prov in chosen_providers:
        for mtime, size, ext_id, fpath in _collect_candidate_files(
            prov, home, include_ephemeral=include_ephemeral
        )[:MAX_SCAN_FILES]:
            all_candidates.append((mtime, size, prov, ext_id, fpath))

    all_candidates.sort(key=lambda item: item[0], reverse=True)

    sessions: list[dict[str, Any]] = []
    provider_counts: dict[str, int] = {p: 0 for p in SUPPORTED_PROVIDERS}
    seen_keys: set[tuple[str, str]] = set()
    inspect_budget = max(capped_limit * 4, 160)
    inspected = 0

    for mtime, size, prov, ext_id, fpath in all_candidates:
        if (prov, ext_id) in seen_keys:
            continue
        if inspected >= inspect_budget and len(sessions) >= capped_limit:
            break
        inspected += 1
        meta = _inspect_session_metadata(
            prov,
            ext_id,
            fpath,
            mtime=mtime,
            size=size,
            projects=projects,
            imported_map=imported_map,
        )
        if meta is None:
            continue
        if not include_ephemeral and _is_ephemeral_text(meta["cwd"]):
            continue
        if norm_cwd_filter and not _cwd_matches_filter(meta["cwd"], norm_cwd_filter):
            continue
        if needle:
            haystack = " ".join([
                meta["title"],
                meta["first_prompt_preview"],
                meta["last_prompt_preview"],
                meta["cwd"],
                meta["git_branch"],
                meta["external_id"],
                meta["provider"],
                meta["matched_project_name"] or "",
            ]).lower()
            if needle not in haystack:
                continue
        seen_keys.add((prov, ext_id))
        provider_counts[prov] = provider_counts.get(prov, 0) + 1
        if len(sessions) < capped_limit:
            sessions.append(meta)

    return {
        "sessions": sessions,
        "provider_counts": provider_counts,
    }


def _resolve_session_file(provider: str, external_id: str, home: Path) -> Path:
    prov = validate_provider(provider)
    ext_id = validate_external_id(external_id)
    for root in _provider_roots(prov, home):
        if not root.is_dir():
            continue
        resolved_root = root.resolve()
        if prov == "agy":
            candidate = (resolved_root / ext_id / ".system_generated" / "logs" / "transcript.jsonl").resolve()
            if candidate.is_relative_to(resolved_root) and candidate.is_file():
                return candidate
        else:
            for _mtime, _size, found_id, fpath in _collect_candidate_files(prov, home, include_ephemeral=True):
                if found_id == ext_id:
                    resolved = fpath.resolve()
                    if resolved.is_relative_to(resolved_root) and resolved.is_file():
                        return resolved
    raise SessionImportError(f"session {prov}:{ext_id} was not found on this host")


def _build_handoff_brief(
    *,
    provider: str,
    external_id: str,
    title: str,
    cwd: str,
    cwd_exists: bool,
    git_branch: str,
    messages: Sequence[ParsedMessage],
    total_turns: int,
) -> str:
    label = PROVIDER_LABELS.get(provider, provider)
    lines = [
        f"## Imported Local CLI Session ({label})",
        f"- Source: `{provider}` · Session ID: `{external_id}`",
        f"- Title: {title}",
    ]
    if cwd:
        status = "exists on disk" if cwd_exists else "no longer exists on disk (worktree cleaned up; proceed in current workspace)"
        lines.append(f"- Original working directory: `{cwd}` ({status})")
    if git_branch:
        lines.append(f"- Git branch: `{git_branch}`")
    lines.append(f"- Imported messages: {len(messages)} (from {total_turns} extracted turns)")

    first_user = next((m for m in messages if m.role == "user"), None)
    if first_user is not None:
        lines.append("")
        lines.append("### Initial Request")
        lines.append(_collapse_whitespace(first_user.content, max_len=600))

    recent = list(messages[-8:])
    if recent:
        lines.append("")
        lines.append("### Recent Conversation Context")
        for msg in recent:
            speaker = "User" if msg.role == "user" else "Assistant"
            snippet = _collapse_whitespace(msg.content, max_len=550)
            lines.append(f"- **{speaker}**: {snippet}")

    brief = "\n".join(lines).strip()
    if len(brief) > MAX_HANDOFF_CHARS:
        brief = brief[: MAX_HANDOFF_CHARS - 20].rstrip() + "\n…(truncated)"
    return brief


def parse_session_for_import(
    provider: str,
    external_id: str,
    *,
    home_dir: Path | None = None,
    max_messages: int = MAX_IMPORT_MESSAGES,
    include_all: bool = False,
) -> ParsedSession:
    """Resolve and stream-parse a local CLI session into normalized turns and a resume brief."""
    home = (home_dir or Path.home()).resolve()
    prov = validate_provider(provider)
    ext_id = validate_external_id(external_id)
    fpath = _resolve_session_file(prov, ext_id, home)

    st = fpath.stat()
    fallback_dt = datetime.fromtimestamp(st.st_mtime, timezone.utc)

    cwd = ""
    git_branch = ""
    explicit_title = ""
    raw_messages: list[ParsedMessage] = []
    latest_dt = fallback_dt

    with fpath.open("rb") as fh:
        for raw_line in fh:
            if len(raw_line) > MAX_IMPORT_LINE_BYTES:
                continue
            stripped = raw_line.strip()
            if not stripped or not stripped.startswith(b"{"):
                continue
            try:
                obj = json.loads(stripped.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(obj, Mapping):
                continue
            role, text, dt, meta = _extract_turn_from_record(prov, obj, fallback_dt=fallback_dt)
            if meta.get("cwd") and not cwd:
                cwd = meta["cwd"]
            if meta.get("git_branch") and not git_branch:
                git_branch = meta["git_branch"]
            if meta.get("title"):
                explicit_title = meta["title"]
            if dt > latest_dt:
                latest_dt = dt
            if not role or not text:
                continue

            bounded_text = text if len(text) <= MAX_MESSAGE_CHARS else (text[: MAX_MESSAGE_CHARS - 16].rstrip() + "\n…(truncated)")
            # Coalesce consecutive assistant tool-only / text chunks into one readable turn.
            if raw_messages and raw_messages[-1].role == "assistant" and role == "assistant":
                prev = raw_messages[-1]
                combined = f"{prev.content}\n\n{bounded_text}"
                if len(combined) > MAX_MESSAGE_CHARS:
                    combined = combined[: MAX_MESSAGE_CHARS - 16].rstrip() + "\n…(truncated)"
                raw_messages[-1] = ParsedMessage(role="assistant", content=combined, created_at=dt)
            else:
                raw_messages.append(ParsedMessage(role=role, content=bounded_text, created_at=dt))

    if not raw_messages:
        raise SessionImportError("selected session contains no importable conversation messages")

    capped = max(1, min(int(max_messages), MAX_IMPORT_MESSAGES))
    kept = list(raw_messages) if include_all else raw_messages[-capped:]
    first_user = next((m.content for m in kept if m.role == "user"), "")
    title = _collapse_whitespace(explicit_title or first_user or f"{PROVIDER_LABELS[prov]} {ext_id[:8]}", max_len=80)
    cwd_exists = bool(cwd and os.path.isdir(cwd))
    handoff = _build_handoff_brief(
        provider=prov,
        external_id=ext_id,
        title=title,
        cwd=cwd,
        cwd_exists=cwd_exists,
        git_branch=git_branch,
        messages=kept[-MAX_IMPORT_MESSAGES:],
        total_turns=len(raw_messages),
    )
    return ParsedSession(
        provider=prov,
        external_id=ext_id,
        title=title,
        cwd=cwd,
        cwd_exists=cwd_exists,
        git_branch=git_branch,
        messages=kept,
        handoff_brief=handoff,
        last_activity_at=latest_dt.isoformat(),
        total_turns=len(raw_messages),
    )


def native_resume_command(provider: str, external_id: str | None = None) -> str:
    """Return the native CLI resume command for ``provider`` (and optional ``external_id``)."""
    prov = validate_provider(provider)
    if prov == "grok":
        return "grok --continue"
    if prov == "pi":
        return "pi --continue"
    if not external_id:
        return PROVIDER_CLI_BINARIES[prov]
    ext = validate_external_id(external_id)
    quoted = shlex.quote(ext)
    if prov == "claude-code":
        return f"claude --resume {quoted}"
    if prov == "codex":
        return f"codex resume {quoted}"
    if prov == "agy":
        return f"agy --conversation={quoted}"
    return PROVIDER_CLI_BINARIES[prov]


def build_cli_handoff_command(
    provider: str,
    *,
    cwd: str,
    external_id: str | None = None,
) -> tuple[str, bool]:
    """Build the shell command to resume or launch ``provider`` inside ``cwd``."""
    prov = validate_provider(provider)
    is_native_resume = bool(external_id)
    cli_cmd = native_resume_command(prov, external_id) if is_native_resume else PROVIDER_CLI_BINARIES[prov]
    clean_cwd = (cwd or "").strip()
    if clean_cwd:
        return f"cd {shlex.quote(clean_cwd)} && {cli_cmd}", is_native_resume
    return cli_cmd, is_native_resume


def inspect_session_link_upstream(
    provider: str,
    external_id: str,
    *,
    fallback_cwd: str = "",
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Inspect a linked local CLI transcript off the event loop for upstream update counts."""
    prov = validate_provider(provider)
    ext_id = validate_external_id(external_id)
    resume_cmd = native_resume_command(prov, ext_id)
    try:
        parsed = parse_session_for_import(prov, ext_id, home_dir=home_dir, include_all=True)
        cwd = parsed.cwd or fallback_cwd
        cwd_exists = bool(cwd and os.path.isdir(cwd))
        return {
            "provider": prov,
            "provider_label": PROVIDER_LABELS[prov],
            "external_id": ext_id,
            "cwd": cwd,
            "cwd_exists": cwd_exists,
            "upstream_total_count": parsed.total_turns,
            "resume_command": resume_cmd,
        }
    except (SessionImportError, OSError):
        cwd = fallback_cwd
        cwd_exists = bool(cwd and os.path.isdir(cwd))
        return {
            "provider": prov,
            "provider_label": PROVIDER_LABELS[prov],
            "external_id": ext_id,
            "cwd": cwd,
            "cwd_exists": cwd_exists,
            "upstream_total_count": 0,
            "resume_command": resume_cmd,
        }


def sanitize_session_id_for_filename(session_id: str) -> str:
    """Return a path-safe filename stem for a Looper session ID."""
    raw = (session_id or "").strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).lstrip("._-")
    cleaned = cleaned[:96]
    if not cleaned or cleaned in (".", ".."):
        raise SessionImportError("invalid session_id for handoff filename")
    return cleaned


def build_cli_handoff_markdown(
    *,
    session_id: str,
    title: str | None,
    provider: str,
    cwd: str,
    cwd_exists: bool,
    messages: Sequence[Mapping[str, Any]],
    external_id: str | None = None,
) -> str:
    """Render a self-contained UTF-8 Markdown handoff brief for continuing a Looper session in a local CLI."""
    prov = validate_provider(provider)
    label = PROVIDER_LABELS.get(prov, prov)
    recent = list(messages[-MAX_CLI_HANDOFF_TURNS:])
    generated_at = datetime.now(timezone.utc).isoformat()
    cwd_status = "exists on disk" if cwd_exists else "directory not found on disk"

    lines = [
        "# Looper Session Handoff",
        "",
        f"- Looper Session ID: `{session_id}`",
    ]
    if title:
        lines.append(f"- Session Title: {title}")
    lines.append(f"- Target CLI: {label} (`{prov}`)")
    if external_id:
        lines.append(f"- Linked Upstream CLI Session: `{external_id}`")
    lines.append(f"- Working Directory: `{cwd}` ({cwd_status})")
    lines.append(f"- Included Turns: {len(recent)}")
    lines.append(f"- Generated At: `{generated_at}`")
    lines.append("")
    lines.append("## Continuation Instructions")
    lines.append(
        "Review the recent conversation turns below, inspect the current workspace state, "
        "and continue assisting from the latest user request without repeating completed steps."
    )
    lines.append("")
    lines.append("## Recent Conversation Turns")
    lines.append("")

    if not recent:
        lines.append("_No prior messages were recorded in this Looper session yet._")
    else:
        for idx, msg in enumerate(recent, start=1):
            role = str(msg.get("role") or "user").strip().lower()
            speaker = "User" if role == "user" else "Assistant"
            body = str(msg.get("content") or "").strip()
            if len(body) > MAX_CLI_HANDOFF_TURN_CHARS:
                body = body[: MAX_CLI_HANDOFF_TURN_CHARS - 16].rstrip() + "\n…(truncated)"
            created = msg.get("created_at")
            ts_suffix = f" ({created.isoformat() if isinstance(created, datetime) else created})" if created else ""
            lines.append(f"### Turn {idx} · {speaker}{ts_suffix}")
            lines.append("")
            lines.append(body or "_(empty)_")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def build_cli_handoff_prompt(handoff_path: str, *, cwd: str, is_native_resume: bool) -> str:
    """Return a concise ready-to-paste prompt pointing the local CLI at ``handoff_path``."""
    if is_native_resume:
        return (
            f"Read the updated Looper handoff brief at {handoff_path} to catch up on messages "
            f"sent inside Looper, then continue working in {cwd}."
        )
    return (
        f"Read the Looper session handoff brief at {handoff_path} first, verify the workspace "
        f"in {cwd}, and continue from the latest request."
    )
