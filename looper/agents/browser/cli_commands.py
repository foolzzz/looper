"""Unified ``looper browser`` CLI subcommands routed through local Looper ``/api/v1/browser/*``."""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .policy import validate_ref

DEFAULT_SERVER_URL = "http://127.0.0.1:8767"
CLI_HTTP_TIMEOUT_SECONDS = 30.0


def _resolve_server_url(args: argparse.Namespace) -> str:
    explicit = getattr(args, "server", None) or os.environ.get("LOOPER_SERVER_URL")
    if explicit:
        return str(explicit).rstrip("/")
    return DEFAULT_SERVER_URL


def _resolve_operator_token(args: argparse.Namespace) -> str:
    env_tok = os.environ.get("LOOPER_OPERATOR_TOKEN") or os.environ.get("LOOPER_API_TOKEN")
    if env_tok:
        return env_tok.strip()
    root_raw = getattr(args, "runtime_root", None)
    root = Path(root_raw).expanduser() if root_raw else (Path.home() / ".looper")
    token_path = root / "operator-token"
    if token_path.is_file():
        return token_path.read_text(encoding="utf-8").strip()
    return ""


def _post_v1(
    base_url: str,
    path: str,
    payload: Mapping[str, Any],
    *,
    token: str = "",
) -> dict[str, Any]:
    url = base_url.rstrip("/") + path
    body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=CLI_HTTP_TIMEOUT_SECONDS) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else {"status": "ok", "result": {}}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
        return {"status": "error", "error": {"code": f"http_{exc.code}", "message": raw or str(exc)}}
    except Exception as exc:
        return {"status": "error", "error": {"code": "connection_failed", "message": str(exc)}}


def _parse_field_pairs(raw_fields: list[str] | None) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for item in raw_fields or ():
        if "=" not in item:
            raise ValueError(f"invalid --field {item!r}; expected @eN=value")
        raw_ref, value = item.split("=", 1)
        clean_ref = validate_ref(raw_ref.strip())
        out.append({"ref": clean_ref, "value": value})
    return out


def _print_result(data: Mapping[str, Any], *, as_json: bool) -> int:
    ok = data.get("status") == "ok" or data.get("ok") is True
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    if not ok:
        err = data.get("error") if isinstance(data.get("error"), Mapping) else data
        code = err.get("code", "error")
        msg = err.get("message", "browser command failed")
        print(f"error ({code}): {msg}", file=sys.stderr)
        return 1
    result = data.get("result") if isinstance(data.get("result"), Mapping) else data
    if "fenced_content" in result:
        print(result["fenced_content"])
    elif "fenced_snapshot" in result:
        print(f"verdict={result.get('verdict')} run_id={result.get('run_id')} evidence={result.get('evidence_dir')}")
        if result.get("failed_reasons"):
            print("failed_reasons:", ", ".join(result["failed_reasons"]))
    elif "tabs" in result:
        for tab in result["tabs"]:
            print(f"{tab.get('tab_id')} [{tab.get('state')}] ({tab.get('backend_kind')}) {tab.get('current_url')}")
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def build_request_from_args(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    """Translate parsed ``looper browser`` CLI args into ``(api_path, payload)``."""
    cmd = args.browser_command
    if cmd == "open":
        payload: dict[str, Any] = {
            "worktree_key": getattr(args, "worktree", None) or "default",
            "url": args.url,
            "profile_id": getattr(args, "profile", None) or "default",
        }
        return "/api/v1/browser/embedded_tab_open", payload
    if cmd == "tabs":
        payload = {}
        if getattr(args, "worktree", None):
            payload["worktree_key"] = args.worktree
        return "/api/v1/browser/embedded_tabs_list", payload
    if cmd == "console":
        payload = {
            "tab_id": args.tab,
            "level": getattr(args, "level", None) or "all",
            "since_seq": int(getattr(args, "since", 0) or 0),
        }
        return "/api/v1/browser/console_list", payload
    if cmd == "network":
        payload = {
            "tab_id": args.tab,
            "since_seq": int(getattr(args, "since", 0) or 0),
        }
        if getattr(args, "status_gte", None) is not None:
            payload["status_gte"] = int(args.status_gte)
        if getattr(args, "url_contains", None):
            payload["url_contains"] = args.url_contains
        return "/api/v1/browser/network_list", payload
    if cmd == "screenshot":
        payload = {
            "tab_id": args.tab,
            "full_page": bool(getattr(args, "full_page", False)),
        }
        return "/api/v1/browser/embedded_frame", payload
    if cmd == "intercept":
        sub = args.intercept_command
        if sub == "add":
            payload = {
                "tab_id": args.tab,
                "url_pattern": args.url_pattern,
                "action": args.action,
            }
            if getattr(args, "method", None):
                payload["method_filter"] = args.method
            if getattr(args, "status", None) is not None:
                payload["status_code"] = int(args.status)
            if getattr(args, "content_type", None):
                payload["content_type"] = args.content_type
            if getattr(args, "body", None) is not None:
                payload["response_body"] = args.body
            if getattr(args, "delay_ms", None) is not None:
                payload["delay_ms"] = int(args.delay_ms)
            return "/api/v1/browser/intercept_set", payload
        if sub == "remove":
            payload = {"tab_id": args.tab}
            if getattr(args, "rule_id", None):
                payload["rule_id"] = args.rule_id
            return "/api/v1/browser/intercept_remove", payload
        if sub == "list":
            return "/api/v1/browser/embedded_tabs_list", {}
    if cmd == "verify":
        payload = {
            "tab_id": args.tab,
            "url": args.url,
            "expect_no_console_errors": bool(getattr(args, "expect_no_console_errors", True)),
            "expect_no_5xx": bool(getattr(args, "expect_no_5xx", True)),
            "full_page": bool(getattr(args, "full_page", False)),
        }
        assert_texts = [str(t) for t in (getattr(args, "assert_text", None) or ()) if str(t)]
        if assert_texts:
            payload["assertions"] = [{"kind": "text_present", "value": text} for text in assert_texts]
        attach_pkg = getattr(args, "attach_package", None)
        if attach_pkg:
            payload["attach_package_id"] = str(attach_pkg).strip()
        return "/api/v1/browser/verify_run", payload
    if cmd == "cookies":
        if args.cookies_command == "import-chrome":
            return "/api/v1/browser/cookie_import_chrome", {
                "profile_id": getattr(args, "profile", None) or "default",
                "allowed_domains": list(args.domain or ()),
                "chrome_profile": getattr(args, "chrome_profile", None),
            }
    if cmd == "snapshot":
        payload = {"tab": args.tab, "delta": bool(getattr(args, "delta", False))}
        if getattr(args, "max_chars", None) is not None:
            payload["max_chars"] = int(args.max_chars)
        return "/api/v1/browser/snapshot", payload
    if cmd == "click":
        clean_ref = validate_ref(args.ref)
        payload = {"tab": args.tab, "ref": clean_ref}
        if getattr(args, "expect_url", None):
            payload["expect_url"] = args.expect_url
        if getattr(args, "purpose", None):
            payload["purpose"] = args.purpose
        return "/api/v1/browser/click", payload
    if cmd == "fill":
        fields = _parse_field_pairs(getattr(args, "field", None))
        payload = {"tab": args.tab, "fields": fields}
        if getattr(args, "submit", None):
            payload["submit"] = validate_ref(args.submit)
        if getattr(args, "expect_url", None):
            payload["expect_url"] = args.expect_url
        return "/api/v1/browser/fill", payload
    raise ValueError(f"unsupported browser subcommand: {cmd!r}")


def run(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        path, payload = build_request_from_args(args)
    except ValueError as exc:
        return _print_result({"status": "error", "error": {"code": "invalid", "message": str(exc)}}, as_json=as_json)

    base_url = _resolve_server_url(args)
    token = _resolve_operator_token(args)
    response = _post_v1(base_url, path, payload, token=token)

    if (
        args.browser_command == "screenshot"
        and getattr(args, "out", None)
        and response.get("status") == "ok"
        and isinstance(response.get("result"), Mapping)
        and response["result"].get("image_base64")
    ):
        out_path = Path(args.out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        raw_png = base64.b64decode(response["result"]["image_base64"])
        out_path.write_bytes(raw_png)
        response = {
            "status": "ok",
            "result": {
                "tab_id": response["result"].get("tab_id"),
                "url": response["result"].get("url"),
                "saved_to": str(out_path),
                "bytes": len(raw_png),
            },
        }
    return _print_result(response, as_json=as_json)
