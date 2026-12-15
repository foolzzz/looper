"""Event-Driven Webhook Gateway engine (Phase E2).

Provides:
- File-isolated signing secret storage under ``<runtime_root>/.local/webhooks/<webhook_id>.secret``
  with mode ``0700`` directory and ``0600`` regular files written atomically via ``O_NOFOLLOW``.
- Constant-time HMAC-SHA256 verification (``sha256=<hex>`` or bare ``<hex>``).
- Declarative, prototype-pollution-safe ``where`` / ``pick`` / ``subject_from`` rule evaluation.
- Untrusted content fencing and ``subject_from`` folding into active tasks or manager threads.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..db import tasks as db_tasks
from ..db import webhooks as db_webhooks
from .message import AgentAddress, MessageEnvelope, MessageType, manager_address, planner_address
from .runtimes import instructions

logger = logging.getLogger(__name__)

WEBHOOK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_WHITESPACE_RE = re.compile(r"\s+")

WEBHOOKS_SUBDIR = Path(".local") / "webhooks"
WEBHOOK_BODY_MAX_BYTES = 256 * 1024
MAX_SECRET_BYTES = 4096

MAX_WHERE_RULES = 8
MAX_PICK_PATHS = 24
MAX_PICK_BYTES = 16 * 1024
MAX_SUBJECT_PATHS = 8
MAX_SUBJECT_KEY_CHARS = 200
MAX_DOT_PATH_CHARS = 256
MAX_DOT_PATH_SEGMENTS = 16
MAX_PROMPT_TEMPLATE_CHARS = 4000
MAX_NAME_CHARS = 120

VALID_WHERE_OPS = frozenset({"eq", "neq", "in", "contains", "prefix", "exists"})
FORBIDDEN_SEGMENTS = frozenset({"__proto__", "constructor", "prototype"})
TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "cancelled", "stopped"})

_FENCE_CLOSE_TAG = "[/UNTRUSTED WEBHOOK CONTENT]"
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class WebhookError(ValueError):
    """Safe, secret-free error for webhook configuration or validation failures."""

    def __init__(self, message: str, *, code: str = "invalid") -> None:
        super().__init__(message)
        self.code = code


def validate_webhook_id(webhook_id: str) -> str:
    if not isinstance(webhook_id, str) or not WEBHOOK_ID_RE.fullmatch(webhook_id):
        raise WebhookError(
            "webhook_id must match ^[a-z0-9][a-z0-9_-]{0,63}$",
            code="invalid",
        )
    return webhook_id


def validate_signature_header(header_name: str) -> str:
    cleaned = (header_name or "").strip()
    if not cleaned or not _HEADER_NAME_RE.fullmatch(cleaned):
        raise WebhookError("signature_header must be 1..64 ASCII letters, digits or hyphens")
    return cleaned


def _resolve_runtime_root(runtime_root: Path | None) -> Path:
    return runtime_root if runtime_root is not None else instructions.runtime_root()


def _ensure_webhooks_dir_sync(runtime_root: Path) -> Path:
    local_dir = runtime_root / ".local"
    webhooks_dir = runtime_root / WEBHOOKS_SUBDIR
    for directory in (runtime_root, local_dir, webhooks_dir):
        if directory.is_symlink():
            raise WebhookError(f"refusing symlink directory: {directory.name}")
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory in (local_dir, webhooks_dir):
            os.chmod(directory, 0o700)
    return webhooks_dir


def secret_path(runtime_root: Path, webhook_id: str) -> Path:
    """Return the validated path of ``<runtime_root>/.local/webhooks/<webhook_id>.secret``."""
    wid = validate_webhook_id(webhook_id)
    base = (runtime_root / WEBHOOKS_SUBDIR).resolve()
    candidate = (base / f"{wid}.secret").resolve()
    if candidate.parent != base:
        raise WebhookError("webhook secret path escaped webhooks directory")
    return candidate


def generate_secret() -> tuple[str, str]:
    """Generate a new webhook signing secret and its non-sensitive display hint."""
    secret = f"whsec_{secrets.token_urlsafe(32)}"
    hint = f"{secret[:10]}…{secret[-4:]}"
    return secret, hint


def write_secret_sync(runtime_root: Path, webhook_id: str, secret: str) -> Path:
    """Atomically write ``<webhook_id>.secret`` with mode ``0600`` and ``O_NOFOLLOW``."""
    wid = validate_webhook_id(webhook_id)
    cleaned = secret.strip()
    if not cleaned:
        raise WebhookError("webhook secret must not be empty")
    webhooks_dir = _ensure_webhooks_dir_sync(runtime_root)
    filename = f"{wid}.secret"
    tmp_name = f".{wid}.{secrets.token_hex(8)}.tmp"
    payload = (cleaned + "\n").encode("utf-8")
    if len(payload) > MAX_SECRET_BYTES:
        raise WebhookError("webhook secret exceeds maximum size")
    dir_fd = os.open(webhooks_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        try:
            try:
                view = memoryview(payload)
                written = 0
                while written < len(view):
                    written += os.write(fd, view[written:])
                os.fchmod(fd, 0o600)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        finally:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(dir_fd)
    return webhooks_dir / filename


def read_secret_sync(runtime_root: Path, webhook_id: str) -> str | None:
    """Read ``<webhook_id>.secret`` via ``O_NOFOLLOW`` and strict ``0600`` regular-file checks."""
    wid = validate_webhook_id(webhook_id)
    webhooks_dir = runtime_root / WEBHOOKS_SUBDIR
    if not webhooks_dir.exists():
        return None
    if webhooks_dir.is_symlink():
        raise WebhookError("webhooks directory must not be a symlink")
    filename = f"{wid}.secret"
    try:
        dir_fd = os.open(webhooks_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise WebhookError(f"cannot open webhooks directory: {exc}") from None
    fd: int | None = None
    try:
        try:
            fd = os.open(filename, _READ_FLAGS, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            reason = "symlink refused" if exc.errno == errno.ELOOP else str(exc)
            raise WebhookError(f"cannot read webhook secret: {reason}") from None
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise WebhookError("webhook secret must be a regular file")
        if info.st_uid != os.getuid():
            raise WebhookError("webhook secret is not owned by the current user")
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise WebhookError("webhook secret must have mode 0600")
        if info.st_size > MAX_SECRET_BYTES:
            raise WebhookError("webhook secret exceeds size limit")
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_SECRET_BYTES:
            chunk = os.read(fd, MAX_SECRET_BYTES + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > MAX_SECRET_BYTES:
            raise WebhookError("webhook secret exceeds size limit")
        secret = b"".join(chunks).decode("utf-8").strip()
        return secret or None
    finally:
        if fd is not None:
            os.close(fd)
        os.close(dir_fd)


def delete_secret_sync(runtime_root: Path, webhook_id: str) -> bool:
    """Delete ``<webhook_id>.secret`` if present."""
    wid = validate_webhook_id(webhook_id)
    webhooks_dir = runtime_root / WEBHOOKS_SUBDIR
    if not webhooks_dir.exists() or webhooks_dir.is_symlink():
        return False
    dir_fd = os.open(webhooks_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            os.unlink(f"{wid}.secret", dir_fd=dir_fd)
            return True
        except FileNotFoundError:
            return False
    finally:
        os.close(dir_fd)


async def write_secret(runtime_root: Path | None, webhook_id: str, secret: str) -> Path:
    return await asyncio.to_thread(write_secret_sync, _resolve_runtime_root(runtime_root), webhook_id, secret)


async def read_secret(runtime_root: Path | None, webhook_id: str) -> str | None:
    return await asyncio.to_thread(read_secret_sync, _resolve_runtime_root(runtime_root), webhook_id)


async def delete_secret(runtime_root: Path | None, webhook_id: str) -> bool:
    return await asyncio.to_thread(delete_secret_sync, _resolve_runtime_root(runtime_root), webhook_id)


def sign_payload(secret: str, raw_body: bytes, *, prefix: bool = True) -> str:
    """Compute HMAC-SHA256 signature for ``raw_body``."""
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}" if prefix else digest


def verify_signature(secret: str, raw_body: bytes, header_value: str | None) -> bool:
    """Constant-time HMAC-SHA256 verification accepting ``sha256=<hex>`` or bare ``<hex>``."""
    if not secret or not isinstance(header_value, str):
        return False
    candidate = header_value.strip()
    if not candidate:
        return False
    if candidate.lower().startswith("sha256="):
        candidate = candidate.split("=", 1)[1].strip()
    if not _HEX64_RE.fullmatch(candidate):
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, candidate.lower())


def validate_dot_path(path: str) -> tuple[str, ...]:
    """Validate a safe dot-path rejecting underscore-prefixed and prototype segments."""
    if not isinstance(path, str):
        raise WebhookError("dot path must be a string")
    cleaned = path.strip()
    if not cleaned or len(cleaned) > MAX_DOT_PATH_CHARS:
        raise WebhookError(f"dot path must be 1..{MAX_DOT_PATH_CHARS} characters")
    segments = cleaned.split(".")
    if len(segments) > MAX_DOT_PATH_SEGMENTS:
        raise WebhookError(f"dot path exceeds max depth of {MAX_DOT_PATH_SEGMENTS} segments")
    for seg in segments:
        if not seg:
            raise WebhookError(f"invalid empty segment in path {path!r}")
        if seg.startswith("_") or seg in FORBIDDEN_SEGMENTS:
            raise WebhookError(f"forbidden segment {seg!r} in path {path!r}")
    return tuple(segments)


def resolve_dot_path(payload: Any, path: str) -> tuple[bool, Any]:
    """Safely traverse nested dicts/lists along ``path`` without attribute access."""
    segments = validate_dot_path(path)
    curr = payload
    for seg in segments:
        if isinstance(curr, Mapping):
            if seg not in curr:
                return False, None
            curr = curr[seg]
        elif isinstance(curr, list) and seg.isascii() and seg.isdigit():
            idx = int(seg)
            if idx < 0 or idx >= len(curr):
                return False, None
            curr = curr[idx]
        else:
            return False, None
    return True, curr


def _strict_eq(left: Any, right: Any) -> bool:
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    return left == right


def validate_where_rules(rules: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(rules, Sequence) or isinstance(rules, (str, bytes)):
        raise WebhookError("where_rules must be a list")
    if len(rules) > MAX_WHERE_RULES:
        raise WebhookError(f"where_rules allows at most {MAX_WHERE_RULES} rules")
    normalized: list[dict[str, Any]] = []
    for idx, rule in enumerate(rules):
        if not isinstance(rule, Mapping):
            raise WebhookError(f"where_rules[{idx}] must be an object")
        path = rule.get("path")
        op = rule.get("op")
        if not isinstance(path, str):
            raise WebhookError(f"where_rules[{idx}].path must be a string")
        validate_dot_path(path)
        if not isinstance(op, str) or op not in VALID_WHERE_OPS:
            raise WebhookError(f"where_rules[{idx}].op must be one of {sorted(VALID_WHERE_OPS)}")
        entry: dict[str, Any] = {"path": path.strip(), "op": op}
        if op == "exists":
            if "value" in rule and rule["value"] is not None:
                if not isinstance(rule["value"], bool):
                    raise WebhookError(f"where_rules[{idx}].value for 'exists' must be a boolean")
                entry["value"] = rule["value"]
            else:
                entry["value"] = True
        else:
            if "value" not in rule:
                raise WebhookError(f"where_rules[{idx}].value is required for operator {op!r}")
            val = rule["value"]
            if op == "in" and (not isinstance(val, list) or len(val) > 64):
                raise WebhookError(f"where_rules[{idx}].value for 'in' must be a list of at most 64 items")
            if op == "prefix" and not isinstance(val, str):
                raise WebhookError(f"where_rules[{idx}].value for 'prefix' must be a string")
            entry["value"] = val
        normalized.append(entry)
    return normalized


def evaluate_where(payload: Any, rules: Sequence[Mapping[str, Any]]) -> bool:
    """Evaluate all declarative ``where`` rules against ``payload`` (logical AND)."""
    validated = validate_where_rules(rules)
    for rule in validated:
        found, actual = resolve_dot_path(payload, rule["path"])
        op = rule["op"]
        expected = rule.get("value")
        if op == "exists":
            present = found and actual is not None
            if present is not bool(expected):
                return False
        elif op == "eq":
            if not found or not _strict_eq(actual, expected):
                return False
        elif op == "neq":
            if found and _strict_eq(actual, expected):
                return False
        elif op == "in":
            if not found or not isinstance(expected, list) or not any(_strict_eq(actual, item) for item in expected):
                return False
        elif op == "contains":
            if not found:
                return False
            if isinstance(actual, str):
                if not isinstance(expected, str) or expected not in actual:
                    return False
            elif isinstance(actual, list):
                if not any(_strict_eq(item, expected) for item in actual):
                    return False
            else:
                return False
        elif op == "prefix":
            if not found or not isinstance(actual, str) or not isinstance(expected, str):
                return False
            if not actual.startswith(expected):
                return False
    return True


def validate_pick_paths(paths: Sequence[str]) -> list[str]:
    if not isinstance(paths, Sequence) or isinstance(paths, (str, bytes)):
        raise WebhookError("pick_paths must be a list of strings")
    if len(paths) > MAX_PICK_PATHS:
        raise WebhookError(f"pick_paths allows at most {MAX_PICK_PATHS} paths")
    cleaned: list[str] = []
    for path in paths:
        validate_dot_path(path)
        item = path.strip()
        if item not in cleaned:
            cleaned.append(item)
    return cleaned


def validate_subject_from(paths: Sequence[str]) -> list[str]:
    if not isinstance(paths, Sequence) or isinstance(paths, (str, bytes)):
        raise WebhookError("subject_from must be a list of strings")
    if len(paths) > MAX_SUBJECT_PATHS:
        raise WebhookError(f"subject_from allows at most {MAX_SUBJECT_PATHS} paths")
    cleaned: list[str] = []
    for path in paths:
        validate_dot_path(path)
        item = path.strip()
        if item not in cleaned:
            cleaned.append(item)
    return cleaned


def _json_byte_size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix = "…"
    budget = max(0, max_bytes - len(suffix.encode("utf-8")))
    return encoded[:budget].decode("utf-8", errors="ignore") + suffix


def _cap_picked_dict(data: dict[str, Any], max_bytes: int = MAX_PICK_BYTES) -> dict[str, Any]:
    if _json_byte_size(data) <= max_bytes:
        return data
    # Keep keys in insertion order, shrinking values so total serialized JSON fits <= max_bytes.
    result: dict[str, Any] = {}
    overhead = len('{"_truncated":true}'.encode("utf-8"))
    for key, value in data.items():
        candidate = {**result, key: value, "_truncated": True}
        if _json_byte_size(candidate) <= max_bytes:
            result[key] = value
            continue
        remaining = max_bytes - _json_byte_size({**result, "_truncated": True}) - len(
            json.dumps(key, ensure_ascii=False).encode("utf-8")
        ) - 16
        if remaining > 32:
            if isinstance(value, str):
                shrunk = _truncate_utf8(value, remaining)
            else:
                shrunk = _truncate_utf8(json.dumps(value, ensure_ascii=False, separators=(",", ":")), remaining)
            candidate_shrunk = {**result, key: shrunk, "_truncated": True}
            if _json_byte_size(candidate_shrunk) <= max_bytes:
                result[key] = shrunk
        break
    result["_truncated"] = True
    while _json_byte_size(result) > max_bytes and len(result) > 1:
        keys = [k for k in result if k != "_truncated"]
        if not keys:
            break
        result.pop(keys[-1])
    if _json_byte_size(result) > max_bytes and max_bytes >= overhead:
        return {"_truncated": True}
    return result


def extract_pick(payload: Any, paths: Sequence[str], *, max_bytes: int = MAX_PICK_BYTES) -> dict[str, Any]:
    """Extract declared ``pick_paths`` from ``payload``, strictly capped at 16 KiB serialized JSON."""
    validated = validate_pick_paths(paths)
    picked: dict[str, Any] = {}
    if not validated:
        if isinstance(payload, Mapping):
            picked = {
                str(k): v
                for k, v in payload.items()
                if isinstance(k, str) and k and not k.startswith("_") and k not in FORBIDDEN_SEGMENTS
            }
        else:
            picked = {"value": payload}
    else:
        for path in validated:
            found, value = resolve_dot_path(payload, path)
            if found:
                picked[path] = value
    return _cap_picked_dict(picked, max_bytes=max_bytes)


def compute_subject_key(payload: Any, paths: Sequence[str]) -> str:
    """Compute a deterministic normalized subject folding key capped at 200 chars."""
    validated = validate_subject_from(paths)
    if not validated:
        return ""
    parts: list[str] = []
    for path in validated:
        found, value = resolve_dot_path(payload, path)
        if not found or value is None:
            continue
        if isinstance(value, bool):
            formatted = "true" if value else "false"
        elif isinstance(value, (int, float)):
            formatted = str(value)
        elif isinstance(value, str):
            formatted = _WHITESPACE_RE.sub(" ", value.strip())
        else:
            formatted = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if formatted:
            parts.append(f"{path}={formatted}")
    if not parts:
        return ""
    raw = "|".join(parts)
    if len(raw) <= MAX_SUBJECT_KEY_CHARS:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    prefix_len = MAX_SUBJECT_KEY_CHARS - len(digest) - 1
    return f"{raw[:prefix_len]}#{digest}"


def subject_thread_id(webhook_id: str, subject_key: str, *, delivery_id: str = "") -> str:
    """Deterministic manager session thread ID for subject folding."""
    if subject_key:
        digest = hashlib.sha256(subject_key.encode("utf-8")).hexdigest()[:16]
        return f"webhook:{webhook_id}:{digest}"
    suffix = delivery_id or uuid.uuid4().hex[:16]
    return f"webhook:{webhook_id}:{suffix}"


def _neutralize_fence(text: str) -> str:
    return text.replace(_FENCE_CLOSE_TAG, "[ /UNTRUSTED WEBHOOK CONTENT ]")


def fence_webhook_content(
    *,
    webhook_id: str,
    delivery_id: str,
    received_at: str,
    webhook_name: str,
    subject_key: str,
    picked_payload: Mapping[str, Any],
    prompt_template: str = "",
) -> str:
    """Wrap external webhook content inside an explicit untrusted content fence."""
    body_json = json.dumps(dict(picked_payload), ensure_ascii=False, indent=2, sort_keys=True)
    inner_lines = [
        f"name: {_neutralize_fence(webhook_name)}",
    ]
    if subject_key:
        inner_lines.append(f"subject_key: {_neutralize_fence(subject_key)}")
    inner_lines.append("payload:")
    inner_lines.append(_neutralize_fence(body_json))
    fenced = (
        f"[UNTRUSTED WEBHOOK CONTENT webhook={webhook_id} delivery={delivery_id} at={received_at}]\n"
        + "\n".join(inner_lines)
        + f"\n{_FENCE_CLOSE_TAG}"
    )
    template = (prompt_template or "").strip()
    if template:
        return f"{template}\n\n{fenced}"
    return fenced


def _header_get(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def _extract_external_event_id(headers: Mapping[str, str]) -> str:
    for header_name in ("x-github-delivery", "x-webhook-id"):
        val = _header_get(headers, header_name)
        if val and val.strip():
            return val.strip()[:200]
    return ""


async def _fold_into_task(server: Any, task_id: str, text: str, *, delivery_id: str) -> None:
    from . import projects

    async def wake(supplement_id: int | None) -> None:
        task_router = getattr(server, "_task_router", None)
        supervisor = getattr(server, "_supervisor", None)
        bus = getattr(supervisor, "bus", None) if supervisor is not None else None
        if (
            task_router is not None
            and callable(getattr(task_router, "has_planner", None))
            and task_router.has_planner(task_id)
            and bus is not None
        ):
            envelope = MessageEnvelope.create(
                source=AgentAddress(agent_type="channel", agent_id="webhook"),
                target=planner_address(task_id),
                message_type=MessageType.TASK_CHANGE,
                payload={
                    "task_id": task_id,
                    "supplement_id": supplement_id,
                    "delivery_id": delivery_id,
                    "via": "webhook",
                },
            )
            await bus.publish(envelope)

    await projects.add_task_supplement(
        task_id,
        text,
        via="webhook",
        wake=wake,
        from_operator=False,
    )


async def _dispatch_to_manager(
    server: Any,
    *,
    manager_id: str,
    session_id: str,
    text: str,
    delivery_id: str,
) -> None:
    hook = getattr(server, "_dispatch_webhook_manager", None)
    if callable(hook):
        await hook(manager_id=manager_id, session_id=session_id, text=text, delivery_id=delivery_id)
        return
    try:
        from ..db.chat import save_message

        await save_message(
            session_id=session_id,
            message_id=delivery_id,
            role="user",
            content=text,
            channel="webhook",
            sender_kind="webhook",
            sender_name="webhook",
        )
    except Exception:
        logger.debug("webhook %s: could not save manager chat message", delivery_id, exc_info=True)
    web_adapter = getattr(server, "_web_adapter", None)
    if (
        web_adapter is not None
        and getattr(web_adapter, "_bus", None) is not None
        and callable(getattr(web_adapter, "handle_user_message", None))
    ):
        await web_adapter.handle_user_message(
            text=text,
            session_id=session_id,
            target=manager_address(manager_id or "manager"),
            message_id=delivery_id,
        )


async def _create_webhook_task(
    server: Any,
    *,
    project_id: str,
    manager_id: str,
    requirement: str,
    webhook_id: str,
    delivery_id: str,
    subject_key: str,
) -> str:
    hook = getattr(server, "_create_webhook_task", None)
    if callable(hook):
        return str(
            await hook(
                project_id=project_id,
                manager_id=manager_id,
                requirement=requirement,
                webhook_id=webhook_id,
                delivery_id=delivery_id,
                subject_key=subject_key,
            )
        )
    from . import projects

    result = await projects.create_task_core(
        {
            "project_id": project_id,
            "requirement": requirement,
            "config": {
                "webhook_id": webhook_id,
                "webhook_delivery_id": delivery_id,
                "subject_key": subject_key,
            },
        },
        task_fields={"manager_id": manager_id or "manager"},
    )
    return str(result["task_id"])


async def process_inbound_webhook(
    server: Any,
    webhook_id: str,
    raw_body: bytes,
    headers: Mapping[str, str],
    *,
    skip_signature: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Verify, filter, pick, fold, and dispatch an inbound webhook HTTP delivery."""
    try:
        wid = validate_webhook_id(webhook_id)
    except WebhookError:
        return 404, {"error": "webhook_not_found"}

    if len(raw_body) > WEBHOOK_BODY_MAX_BYTES:
        return 413, {"error": "payload_too_large"}

    webhook = await db_webhooks.get_webhook(wid)
    if webhook is None:
        return 404, {"error": "webhook_not_found"}

    if not webhook["enabled"]:
        return 403, {"error": "webhook_disabled"}

    runtime_root = getattr(server, "_runtime_root", None)
    if not skip_signature:
        try:
            secret = await read_secret(runtime_root, wid)
        except WebhookError as exc:
            logger.warning("webhook %s secret unusable: %s", wid, exc)
            return 401, {"error": "invalid_signature"}
        sig_header = _header_get(headers, webhook["signature_header"])
        if not secret or not verify_signature(secret, raw_body, sig_header):
            return 401, {"error": "invalid_signature"}

    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 400, {"error": "invalid_json"}
    if not isinstance(parsed, dict):
        return 400, {"error": "payload_must_be_json_object"}

    delivery_id = f"whd_{uuid.uuid4().hex[:16]}"
    received_at = datetime.now(timezone.utc).isoformat()
    external_event_id = _extract_external_event_id(headers)

    if external_event_id:
        existing = await db_webhooks.find_delivery_by_external_event(wid, external_event_id)
        if existing is not None:
            await db_webhooks.record_delivery(
                delivery_id=delivery_id,
                webhook_id=wid,
                external_event_id=external_event_id,
                subject_key=existing["subject_key"],
                status="duplicate",
                target_ref=existing["target_ref"],
                picked_payload=existing["picked_payload"],
            )
            return 200, {
                "status": "duplicate",
                "delivery_id": delivery_id,
                "subject_key": existing["subject_key"],
                "target_ref": existing["target_ref"],
            }

    try:
        subject_key = compute_subject_key(parsed, webhook["subject_from"])
        picked_payload = extract_pick(parsed, webhook["pick_paths"])
        matched = evaluate_where(parsed, webhook["where_rules"])
    except WebhookError as exc:
        await db_webhooks.record_delivery(
            delivery_id=delivery_id,
            webhook_id=wid,
            external_event_id=external_event_id,
            subject_key="",
            status="failed",
            target_ref="",
            picked_payload={},
            error=str(exc),
        )
        return 400, {
            "status": "failed",
            "delivery_id": delivery_id,
            "subject_key": "",
            "target_ref": "",
            "error": str(exc),
        }

    if not matched:
        await db_webhooks.record_delivery(
            delivery_id=delivery_id,
            webhook_id=wid,
            external_event_id=external_event_id,
            subject_key=subject_key,
            status="filtered",
            target_ref="",
            picked_payload=picked_payload,
        )
        return 202, {
            "status": "filtered",
            "delivery_id": delivery_id,
            "subject_key": subject_key,
            "target_ref": "",
        }

    fenced_text = fence_webhook_content(
        webhook_id=wid,
        delivery_id=delivery_id,
        received_at=received_at,
        webhook_name=webhook["name"],
        subject_key=subject_key,
        picked_payload=picked_payload,
        prompt_template=webhook.get("prompt_template", ""),
    )

    prior = (
        await db_webhooks.find_recent_subject_delivery(wid, subject_key)
        if subject_key
        else None
    )

    try:
        # 1) If a prior delivery with the same subject points to an active non-terminal task, fold into it.
        if prior is not None and prior["target_ref"].startswith("task:"):
            prior_task_id = prior["target_ref"].removeprefix("task:")
            task_row = await db_tasks.get_task(prior_task_id)
            if task_row is not None and task_row.get("status") not in TERMINAL_TASK_STATUSES:
                await _fold_into_task(server, prior_task_id, fenced_text, delivery_id=delivery_id)
                target_ref = f"task:{prior_task_id}"
                await db_webhooks.record_delivery(
                    delivery_id=delivery_id,
                    webhook_id=wid,
                    external_event_id=external_event_id,
                    subject_key=subject_key,
                    status="folded",
                    target_ref=target_ref,
                    picked_payload=picked_payload,
                )
                return 200, {
                    "status": "folded",
                    "delivery_id": delivery_id,
                    "subject_key": subject_key,
                    "target_ref": target_ref,
                }

        # 2) Manager target: fold into deterministic subject thread when a prior delivery exists.
        if webhook["target_kind"] == "manager":
            session_id = subject_thread_id(wid, subject_key, delivery_id=delivery_id)
            target_ref = f"session:{session_id}"
            folded = prior is not None and prior["target_ref"] == target_ref
            await _dispatch_to_manager(
                server,
                manager_id=webhook["target_manager_id"] or "manager",
                session_id=session_id,
                text=fenced_text,
                delivery_id=delivery_id,
            )
            status = "folded" if folded else "accepted"
            await db_webhooks.record_delivery(
                delivery_id=delivery_id,
                webhook_id=wid,
                external_event_id=external_event_id,
                subject_key=subject_key,
                status=status,
                target_ref=target_ref,
                picked_payload=picked_payload,
            )
            return 200, {
                "status": status,
                "delivery_id": delivery_id,
                "subject_key": subject_key,
                "target_ref": target_ref,
            }

        # 3) Task target: create a new task in target_project_id.
        project_id = webhook.get("target_project_id")
        if not project_id:
            raise WebhookError("target_project_id is required when target_kind is 'task'")
        task_id = await _create_webhook_task(
            server,
            project_id=project_id,
            manager_id=webhook["target_manager_id"] or "manager",
            requirement=fenced_text,
            webhook_id=wid,
            delivery_id=delivery_id,
            subject_key=subject_key,
        )
        target_ref = f"task:{task_id}"
        await db_webhooks.record_delivery(
            delivery_id=delivery_id,
            webhook_id=wid,
            external_event_id=external_event_id,
            subject_key=subject_key,
            status="accepted",
            target_ref=target_ref,
            picked_payload=picked_payload,
        )
        return 200, {
            "status": "accepted",
            "delivery_id": delivery_id,
            "subject_key": subject_key,
            "target_ref": target_ref,
        }
    except Exception as exc:
        logger.warning("webhook %s delivery %s dispatch failed: %s", wid, delivery_id, exc)
        await db_webhooks.record_delivery(
            delivery_id=delivery_id,
            webhook_id=wid,
            external_event_id=external_event_id,
            subject_key=subject_key,
            status="failed",
            target_ref="",
            picked_payload=picked_payload,
            error=str(exc)[:500],
        )
        return 502, {
            "status": "failed",
            "delivery_id": delivery_id,
            "subject_key": subject_key,
            "target_ref": "",
            "error": str(exc)[:300],
        }


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def serialize_webhook(row: Mapping[str, Any]) -> dict[str, Any]:
    """Public operator-facing representation of a webhook (never contains raw secret)."""
    wid = str(row["webhook_id"])
    return {
        "webhook_id": wid,
        "name": str(row["name"]),
        "enabled": bool(row["enabled"]),
        "secret_hint": str(row.get("secret_hint") or ""),
        "signature_header": str(row.get("signature_header") or "X-Hub-Signature-256"),
        "where_rules": list(row.get("where_rules") or ()),
        "pick_paths": list(row.get("pick_paths") or ()),
        "subject_from": list(row.get("subject_from") or ()),
        "target_kind": str(row["target_kind"]),
        "target_manager_id": str(row.get("target_manager_id") or "manager"),
        "target_project_id": row.get("target_project_id"),
        "prompt_template": str(row.get("prompt_template") or ""),
        "endpoint_path": f"/api/webhooks/{wid}",
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def serialize_delivery(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "delivery_id": str(row["delivery_id"]),
        "webhook_id": str(row["webhook_id"]),
        "external_event_id": str(row.get("external_event_id") or ""),
        "subject_key": str(row.get("subject_key") or ""),
        "status": str(row["status"]),
        "target_ref": str(row.get("target_ref") or ""),
        "picked_payload": dict(row.get("picked_payload") or {}),
        "error": str(row.get("error") or ""),
        "received_at": _iso(row.get("received_at")),
    }


async def create_webhook(
    *,
    name: str,
    webhook_id: str | None = None,
    enabled: bool = True,
    signature_header: str = "X-Hub-Signature-256",
    where_rules: Sequence[Mapping[str, Any]] = (),
    pick_paths: Sequence[str] = (),
    subject_from: Sequence[str] = (),
    target_kind: str = "manager",
    target_manager_id: str = "manager",
    target_project_id: str | None = None,
    prompt_template: str = "",
    runtime_root: Path | None = None,
) -> tuple[dict[str, Any], str]:
    cleaned_name = (name or "").strip()
    if not cleaned_name or len(cleaned_name) > MAX_NAME_CHARS:
        raise WebhookError(f"name must be 1..{MAX_NAME_CHARS} characters")
    wid = validate_webhook_id(webhook_id) if webhook_id is not None else f"wh_{secrets.token_hex(6)}"
    sig_header = validate_signature_header(signature_header)
    validated_where = validate_where_rules(where_rules)
    validated_pick = validate_pick_paths(pick_paths)
    validated_subject = validate_subject_from(subject_from)
    if target_kind not in db_webhooks.VALID_TARGET_KINDS:
        raise WebhookError("target_kind must be 'manager' or 'task'")
    cleaned_project = (target_project_id or "").strip() or None
    if target_kind == "task" and not cleaned_project:
        raise WebhookError("target_project_id is required when target_kind is 'task'")
    cleaned_manager = (target_manager_id or "manager").strip() or "manager"
    cleaned_template = (prompt_template or "")
    if len(cleaned_template) > MAX_PROMPT_TEMPLATE_CHARS:
        raise WebhookError(f"prompt_template exceeds {MAX_PROMPT_TEMPLATE_CHARS} characters")

    existing = await db_webhooks.get_webhook(wid)
    if existing is not None:
        raise WebhookError(f"webhook {wid!r} already exists", code="conflict")

    secret, secret_hint = generate_secret()
    await write_secret(runtime_root, wid, secret)
    try:
        row = await db_webhooks.insert_webhook(
            webhook_id=wid,
            name=cleaned_name,
            enabled=enabled,
            secret_hint=secret_hint,
            signature_header=sig_header,
            where_rules=validated_where,
            pick_paths=validated_pick,
            subject_from=validated_subject,
            target_kind=target_kind,
            target_manager_id=cleaned_manager,
            target_project_id=cleaned_project,
            prompt_template=cleaned_template,
        )
    except Exception:
        await delete_secret(runtime_root, wid)
        raise
    return serialize_webhook(row), secret


async def update_webhook(
    webhook_id: str,
    *,
    name: str | None = None,
    enabled: bool | None = None,
    signature_header: str | None = None,
    where_rules: Sequence[Mapping[str, Any]] | None = None,
    pick_paths: Sequence[str] | None = None,
    subject_from: Sequence[str] | None = None,
    target_kind: str | None = None,
    target_manager_id: str | None = None,
    target_project_id: Any = db_webhooks._UNSET,
    prompt_template: str | None = None,
) -> dict[str, Any]:
    wid = validate_webhook_id(webhook_id)
    current = await db_webhooks.get_webhook(wid)
    if current is None:
        raise WebhookError("webhook not found", code="not_found")

    cleaned_name: str | None = None
    if name is not None:
        cleaned_name = name.strip()
        if not cleaned_name or len(cleaned_name) > MAX_NAME_CHARS:
            raise WebhookError(f"name must be 1..{MAX_NAME_CHARS} characters")
    sig_header = validate_signature_header(signature_header) if signature_header is not None else None
    validated_where = validate_where_rules(where_rules) if where_rules is not None else None
    validated_pick = validate_pick_paths(pick_paths) if pick_paths is not None else None
    validated_subject = validate_subject_from(subject_from) if subject_from is not None else None
    if target_kind is not None and target_kind not in db_webhooks.VALID_TARGET_KINDS:
        raise WebhookError("target_kind must be 'manager' or 'task'")
    if prompt_template is not None and len(prompt_template) > MAX_PROMPT_TEMPLATE_CHARS:
        raise WebhookError(f"prompt_template exceeds {MAX_PROMPT_TEMPLATE_CHARS} characters")

    effective_kind = target_kind if target_kind is not None else current["target_kind"]
    if target_project_id is db_webhooks._UNSET:
        cleaned_project = db_webhooks._UNSET
        effective_project = current["target_project_id"]
    else:
        cleaned_project = (target_project_id or "").strip() or None
        effective_project = cleaned_project
    if effective_kind == "task" and not effective_project:
        raise WebhookError("target_project_id is required when target_kind is 'task'")

    cleaned_manager = (target_manager_id.strip() or "manager") if target_manager_id is not None else None
    updated = await db_webhooks.update_webhook(
        wid,
        name=cleaned_name,
        enabled=enabled,
        signature_header=sig_header,
        where_rules=validated_where,
        pick_paths=validated_pick,
        subject_from=validated_subject,
        target_kind=target_kind,
        target_manager_id=cleaned_manager,
        target_project_id=cleaned_project,
        prompt_template=prompt_template,
    )
    if updated is None:
        raise WebhookError("webhook not found", code="not_found")
    return serialize_webhook(updated)


async def rotate_webhook_secret(
    webhook_id: str, *, runtime_root: Path | None = None
) -> tuple[dict[str, Any], str]:
    wid = validate_webhook_id(webhook_id)
    current = await db_webhooks.get_webhook(wid)
    if current is None:
        raise WebhookError("webhook not found", code="not_found")
    secret, secret_hint = generate_secret()
    await write_secret(runtime_root, wid, secret)
    updated = await db_webhooks.update_webhook(wid, secret_hint=secret_hint)
    if updated is None:
        raise WebhookError("webhook not found", code="not_found")
    return serialize_webhook(updated), secret


async def delete_webhook(
    webhook_id: str, *, runtime_root: Path | None = None
) -> dict[str, Any]:
    wid = validate_webhook_id(webhook_id)
    deleted = await db_webhooks.delete_webhook(wid)
    if deleted is None:
        raise WebhookError("webhook not found", code="not_found")
    await delete_secret(runtime_root, wid)
    return serialize_webhook(deleted)
