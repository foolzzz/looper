"""Public iOS UDID help page, Apple OTA Profile Service enrollment, and macOS USB detector.

Provides a zero-login, privacy-minimized flow for obtaining an iOS device's UDID
(needed for Apple Developer device registration) without exposing operator credentials
or dashboard data:

- ``GET /ios/udid``: mobile-first bilingual help page (with Safari detection, step-by-step
  instructions, UDID format validator/normalizer, and captured result card).
- ``GET /ios/udid/app.js``: standalone script so strict ``script-src 'self'`` CSP applies.
- ``GET /ios/udid/profile.mobileconfig``: short-lived single-use Apple Over-The-Air
  ``Profile Service`` configuration profile requesting ONLY ``UDID``, ``PRODUCT``, and
  ``VERSION`` (never IMEI/ICCID/SERIAL).
- ``POST /ios/udid/enroll?nonce=...``: parses iOS ``profiled`` PKCS#7 CMS-wrapped XML
  plist (or plain plist), validates the UDID, stores a bounded in-memory result (and
  updates any linked desktop ``watch_id``), and replies with ``HTTP 301 Moved Permanently``
  so iOS automatically opens Safari at ``/ios/udid?result=...``.
- ``POST /ios/udid/report``: optional phone-to-desktop manual sync when ``watch_id`` is active.
- ``detect_usb_ios_devices()``: read-only macOS USB detector (``xcrun xctrace`` with
  ``system_profiler SPUSBDataType -json`` 24-hex -> 25-char UDID fallback).
"""

from __future__ import annotations

import asyncio
import html
import json
import plistlib
import re
import secrets
import sys
import time
import urllib.parse
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

MAX_ENROLL_BODY_BYTES = 64 * 1024
MAX_REGISTRY_ENTRIES = 128
DEFAULT_WATCH_TTL_SECONDS = 900  # 15 minutes
DEFAULT_NONCE_TTL_SECONDS = 600  # 10 minutes
DEFAULT_RESULT_TTL_SECONDS = 900  # 15 minutes
USB_DETECT_TIMEOUT_SECONDS = 4.0

_RE_UDID_MODERN = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}$")
_RE_UDID_USB_24 = re.compile(r"^[0-9A-Fa-f]{24}$")
_RE_UDID_CLASSIC = re.compile(r"^[0-9A-Fa-f]{40}$")
_RE_PLIST_START = re.compile(rb"<plist\b", re.IGNORECASE)
_RE_PLIST_END = re.compile(rb"</plist>", re.IGNORECASE)
_RE_XML_ENTITY = re.compile(rb"<!ENTITY\b", re.IGNORECASE)
_RE_XCTRACE_LINE = re.compile(
    r"^(?P<name>.+?)\s+\((?P<version>[0-9]+(?:\.[0-9]+){1,3})\)\s+\((?P<udid>[0-9A-Fa-f-]{24,40})\)\s*$"
)
_RE_TOKEN_SAFE = re.compile(r"^[A-Za-z0-9_-]{8,96}$")

UDID_PAGE_HEADERS = {
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
}


class IosUdidError(ValueError):
    """Raised when an iOS UDID enrollment or report payload is invalid or expired."""


def normalize_udid(raw: Any) -> str | None:
    """Validate and canonicalize an Apple iOS UDID.

    Accepts:
    - Modern 25-char hyphenated UDID (``XXXXXXXX-XXXXXXXXXXXXXXXX``) -> uppercase hex.
    - 24-char contiguous hex USB serial reported by macOS ``SPUSBDataType`` -> inserts
      the canonical hyphen after character 8 in uppercase hex.
    - Classic 40-char hex UDID -> lowercase hex.
    """
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if _RE_UDID_MODERN.match(cleaned):
        return cleaned.upper()
    if _RE_UDID_USB_24.match(cleaned):
        upper = cleaned.upper()
        return f"{upper[:8]}-{upper[8:]}"
    if _RE_UDID_CLASSIC.match(cleaned):
        return cleaned.lower()
    return None


def _clean_short_text(value: Any, *, max_len: int = 64) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch for ch in value.strip() if 32 <= ord(ch) < 127 or ord(ch) >= 160)
    return cleaned[:max_len]


def _sanitize_token(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    return cleaned if _RE_TOKEN_SAFE.match(cleaned) else ""


def extract_udid_from_enrollment_body(raw_body: bytes) -> dict[str, str]:
    """Extract and validate ``{udid, product, version}`` from an iOS Profile Service POST body.

    Works on both DER-encoded PKCS#7 CMS SignedData payloads sent by real iOS ``profiled``
    and plain XML plist bodies.
    """
    if not raw_body:
        raise IosUdidError("empty enrollment payload")
    if len(raw_body) > MAX_ENROLL_BODY_BYTES:
        raise IosUdidError("enrollment payload exceeds 64 KiB limit")

    start_match = _RE_PLIST_START.search(raw_body)
    if start_match is None:
        raise IosUdidError("no plist payload found in enrollment body")
    end_match = _RE_PLIST_END.search(raw_body, pos=start_match.start())
    if end_match is None:
        raise IosUdidError("incomplete plist payload in enrollment body")

    xml_slice = raw_body[start_match.start() : end_match.end()]
    if _RE_XML_ENTITY.search(xml_slice):
        raise IosUdidError("XML entity declarations are not permitted")

    xml_doc = b'<?xml version="1.0" encoding="UTF-8"?>\n' + xml_slice
    try:
        parsed = plistlib.loads(xml_doc, fmt=plistlib.FMT_XML)
    except Exception:
        raise IosUdidError("invalid XML plist payload") from None

    if not isinstance(parsed, Mapping):
        raise IosUdidError("enrollment plist root must be a dict")

    udid = normalize_udid(parsed.get("UDID"))
    if udid is None:
        raise IosUdidError("missing or invalid UDID in enrollment payload")

    return {
        "udid": udid,
        "product": _clean_short_text(parsed.get("PRODUCT"), max_len=64),
        "version": _clean_short_text(parsed.get("VERSION"), max_len=32),
        "device_name": _clean_short_text(parsed.get("DEVICE_NAME"), max_len=80),
    }


def build_mobileconfig(
    enroll_url: str,
    *,
    organization: str = "Looper",
    display_name: str = "Looper iOS UDID 查询（读取后自动移除）",
    description: str = (
        "仅用于读取本机 UDID 以便注册 Apple 开发者测试设备。读取完成后描述文件会自动移除，不会驻留系统。"
    ),
) -> bytes:
    """Build an Apple OTA ``Profile Service`` ``.mobileconfig`` XML plist."""
    parsed = urllib.parse.urlsplit(enroll_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise IosUdidError("enroll_url must be a valid http(s) URL")

    payload = {
        "PayloadContent": {
            "URL": enroll_url.strip(),
            "DeviceAttributes": ["UDID", "PRODUCT", "VERSION"],
        },
        "PayloadOrganization": organization,
        "PayloadDisplayName": display_name,
        "PayloadVersion": 1,
        "PayloadUUID": str(uuid.uuid4()).upper(),
        "PayloadIdentifier": f"com.looper.udid-helper.{secrets.token_hex(6)}",
        "PayloadDescription": description,
        "PayloadType": "Profile Service",
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


@dataclass
class _WatchEntry:
    watch_id: str
    expires_mono: float
    expires_at: str
    captured: dict[str, Any] | None = None


@dataclass
class _NonceEntry:
    nonce: str
    expires_mono: float
    watch_id: str | None = None


@dataclass
class _ResultEntry:
    token: str
    expires_mono: float
    record: dict[str, Any]


class IosUdidRegistry:
    """Bounded in-memory registry for short-lived UDID watch sessions, nonces, and results."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._watches: dict[str, _WatchEntry] = {}
        self._nonces: dict[str, _NonceEntry] = {}
        self._results: dict[str, _ResultEntry] = {}

    def _prune(self, now_mono: float) -> None:
        for store in (self._watches, self._nonces, self._results):
            expired = [key for key, item in store.items() if item.expires_mono <= now_mono]
            for key in expired:
                store.pop(key, None)
            while len(store) > MAX_REGISTRY_ENTRIES:
                oldest = next(iter(store))
                store.pop(oldest, None)

    def create_watch(self, *, ttl_seconds: int = DEFAULT_WATCH_TTL_SECONDS) -> dict[str, Any]:
        ttl = max(60, min(int(ttl_seconds), 3600))
        now_mono = self._clock()
        self._prune(now_mono)
        watch_id = f"udidw_{secrets.token_urlsafe(12)}"
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=ttl)).isoformat()
        self._watches[watch_id] = _WatchEntry(
            watch_id=watch_id,
            expires_mono=now_mono + ttl,
            expires_at=expires_at,
        )
        self._prune(now_mono)
        return {"watch_id": watch_id, "expires_at": expires_at, "ttl_seconds": ttl}

    def has_active_watch(self, watch_id: str) -> bool:
        clean = _sanitize_token(watch_id)
        if not clean:
            return False
        now_mono = self._clock()
        self._prune(now_mono)
        return clean in self._watches

    def poll_watch(self, watch_id: str) -> dict[str, Any]:
        clean = _sanitize_token(watch_id)
        now_mono = self._clock()
        self._prune(now_mono)
        entry = self._watches.get(clean) if clean else None
        if entry is None:
            return {
                "watch_id": clean,
                "active": False,
                "expires_at": None,
                "captured": None,
            }
        return {
            "watch_id": entry.watch_id,
            "active": True,
            "expires_at": entry.expires_at,
            "captured": dict(entry.captured) if entry.captured is not None else None,
        }

    def create_enrollment_profile(
        self,
        base_url: str,
        *,
        watch_id: str | None = None,
        ttl_seconds: int = DEFAULT_NONCE_TTL_SECONDS,
    ) -> tuple[str, bytes]:
        clean_base = base_url.strip().rstrip("/")
        now_mono = self._clock()
        self._prune(now_mono)
        linked_watch = _sanitize_token(watch_id)
        if linked_watch and linked_watch not in self._watches:
            linked_watch = ""
        nonce = f"udidn_{secrets.token_urlsafe(16)}"
        self._nonces[nonce] = _NonceEntry(
            nonce=nonce,
            expires_mono=now_mono + max(60, min(int(ttl_seconds), 1800)),
            watch_id=linked_watch or None,
        )
        self._prune(now_mono)
        enroll_url = f"{clean_base}/ios/udid/enroll?nonce={urllib.parse.quote(nonce, safe='')}"
        return nonce, build_mobileconfig(enroll_url)

    def complete_enrollment(self, nonce: str, raw_body: bytes) -> tuple[str, str | None]:
        clean_nonce = _sanitize_token(nonce)
        now_mono = self._clock()
        self._prune(now_mono)
        entry = self._nonces.pop(clean_nonce, None) if clean_nonce else None
        if entry is None or entry.expires_mono <= now_mono:
            raise IosUdidError("enrollment token is invalid or expired; please re-download the profile")

        info = extract_udid_from_enrollment_body(raw_body)
        record = {
            "udid": info["udid"],
            "product": info["product"],
            "version": info["version"],
            "device_name": info["device_name"],
            "source": "ota_profile",
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "synced_to_desktop": False,
        }

        watch_id = entry.watch_id
        if watch_id and watch_id in self._watches:
            record["synced_to_desktop"] = True
            self._watches[watch_id].captured = dict(record)

        result_token = f"udidr_{secrets.token_urlsafe(16)}"
        self._results[result_token] = _ResultEntry(
            token=result_token,
            expires_mono=now_mono + DEFAULT_RESULT_TTL_SECONDS,
            record=record,
        )
        self._prune(now_mono)
        return result_token, watch_id

    def get_result(self, result_token: str) -> dict[str, Any] | None:
        clean = _sanitize_token(result_token)
        if not clean:
            return None
        now_mono = self._clock()
        self._prune(now_mono)
        entry = self._results.get(clean)
        return dict(entry.record) if entry is not None else None

    def report_manual_udid(
        self,
        watch_id: str,
        raw_udid: str,
        *,
        device_name: str = "",
    ) -> dict[str, Any]:
        clean_watch = _sanitize_token(watch_id)
        now_mono = self._clock()
        self._prune(now_mono)
        entry = self._watches.get(clean_watch) if clean_watch else None
        if entry is None:
            raise IosUdidError("watch session is invalid or expired; please refresh the QR code on desktop")
        udid = normalize_udid(raw_udid)
        if udid is None:
            raise IosUdidError("invalid UDID format (expected 25-char XXXXXXXX-XXXXXXXXXXXXXXXX or 40-char hex)")
        record = {
            "udid": udid,
            "product": "",
            "version": "",
            "device_name": _clean_short_text(device_name, max_len=80),
            "source": "manual_web",
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "synced_to_desktop": True,
        }
        entry.captured = dict(record)
        return record


def parse_xctrace_devices(stdout: str) -> list[dict[str, str]]:
    """Parse physical iOS devices from ``xcrun xctrace list devices`` output (ignoring Simulators)."""
    devices: list[dict[str, str]] = []
    seen: set[str] = set()
    in_devices_section = False
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("=="):
            lower = line.lower()
            if "simulator" in lower:
                break
            in_devices_section = "device" in lower
            continue
        if not in_devices_section:
            continue
        match = _RE_XCTRACE_LINE.match(line)
        if not match:
            continue
        name = _clean_short_text(match.group("name"), max_len=80)
        version = _clean_short_text(match.group("version"), max_len=32)
        udid = normalize_udid(match.group("udid"))
        if not udid or udid in seen:
            continue
        # Exclude macOS hosts (MacBook/Mac Studio/iMac) which also appear under == Devices ==.
        lower_name = name.lower()
        if any(token in lower_name for token in ("macbook", "imac", "mac mini", "mac studio", "mac pro")):
            continue
        seen.add(udid)
        devices.append({
            "udid": udid,
            "name": name or "iOS Device",
            "os_version": version,
            "model": "",
            "source": "xctrace",
        })
    return devices


def parse_system_profiler_usb(raw_json: str) -> list[dict[str, str]]:
    """Parse USB-connected iPhones/iPads from ``system_profiler SPUSBDataType -json``."""
    try:
        parsed = json.loads(raw_json)
    except ValueError:
        return []
    if not isinstance(parsed, Mapping):
        return []

    devices: list[dict[str, str]] = []
    seen: set[str] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for child in node:
                _walk(child)
            return
        if not isinstance(node, Mapping):
            return
        name = str(node.get("_name") or "")
        lower_name = name.lower()
        if "iphone" in lower_name or "ipad" in lower_name:
            udid = normalize_udid(node.get("serial_num"))
            if udid and udid not in seen:
                seen.add(udid)
                devices.append({
                    "udid": udid,
                    "name": _clean_short_text(name, max_len=80) or "iOS Device",
                    "os_version": "",
                    "model": _clean_short_text(str(node.get("product_id") or ""), max_len=64),
                    "source": "system_profiler",
                })
        children = node.get("_items")
        if children is not None:
            _walk(children)

    _walk(parsed.get("SPUSBDataType"))
    return devices


async def _run_command_stdout(argv: list[str], *, timeout_seconds: float = USB_DETECT_TIMEOUT_SECONDS) -> str | None:
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            stdin=asyncio.subprocess.DEVNULL,
        )
        async with asyncio.timeout(timeout_seconds):
            stdout_bytes, _ = await proc.communicate()
        if proc.returncode != 0:
            return None
        return stdout_bytes.decode("utf-8", errors="replace")
    except (FileNotFoundError, OSError, TimeoutError):
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:
                pass
        return None


async def detect_usb_ios_devices(*, platform_name: str | None = None) -> dict[str, Any]:
    """Detect USB-connected iOS devices on macOS using xctrace and system_profiler fallback."""
    plat = platform_name or sys.platform
    if plat != "darwin":
        return {"supported": False, "devices": []}

    found: dict[str, dict[str, str]] = {}

    xctrace_out = await _run_command_stdout(["xcrun", "xctrace", "list", "devices"])
    if xctrace_out:
        for item in parse_xctrace_devices(xctrace_out):
            found[item["udid"]] = item

    sp_out = await _run_command_stdout(["/usr/sbin/system_profiler", "SPUSBDataType", "-json"])
    if sp_out:
        for item in parse_system_profiler_usb(sp_out):
            if item["udid"] not in found:
                found[item["udid"]] = item

    return {"supported": True, "devices": list(found.values())}


def render_help_html(
    *,
    result: Mapping[str, Any] | None = None,
    watch_id: str = "",
    watch_active: bool = False,
    has_tls_cert: bool = False,
    is_https: bool = False,
    error_message: str = "",
) -> bytes:
    """Render the standalone, zero-login mobile-first iOS UDID help page."""
    clean_watch = _sanitize_token(watch_id)
    profile_href = (
        f"/ios/udid/profile.mobileconfig?watch={urllib.parse.quote(clean_watch, safe='')}"
        if clean_watch and watch_active
        else "/ios/udid/profile.mobileconfig"
    )

    result_block = ""
    if result is not None and result.get("udid"):
        udid_esc = html.escape(str(result["udid"]))
        product_esc = html.escape(str(result.get("product") or ""))
        version_esc = html.escape(str(result.get("version") or ""))
        dev_name = str(result.get("device_name") or result.get("product") or "iPhone")
        tsv_line = html.escape(f"{dev_name}\t{result['udid']}")
        synced = bool(result.get("synced_to_desktop"))
        meta_bits = [b for b in (product_esc, f"iOS {version_esc}" if version_esc else "") if b]
        meta_html = (
            f'<div class="meta">{" · ".join(meta_bits)}</div>'
            if meta_bits
            else ""
        )
        synced_html = (
            '<div class="pill ok" data-zh="已自动同步至电脑端 Looper" data-en="Synced to desktop Looper">'
            "已自动同步至电脑端 Looper</div>"
            if synced
            else ""
        )
        result_block = f"""
        <section class="card result-card" id="result-card">
          <div class="card-head">
            <span class="pill ok" data-zh="获取成功" data-en="Captured">获取成功</span>
            {synced_html}
          </div>
          <h2 class="section-title" data-zh="本机 UDID" data-en="Device UDID">本机 UDID</h2>
          <div class="udid-box" id="captured-udid">{udid_esc}</div>
          {meta_html}
          <div class="btn-row">
            <button type="button" class="btn primary" data-copy="{udid_esc}"
              data-zh="一键复制 UDID" data-en="Copy UDID">一键复制 UDID</button>
            <button type="button" class="btn secondary" data-copy="{tsv_line}"
              data-zh="复制 Apple 注册行" data-en="Copy Apple Portal Line">复制 Apple 注册行</button>
          </div>
          <p class="hint small" data-zh="Apple Developer 批量导入格式：设备名 + Tab + UDID"
            data-en="Apple Developer bulk format: Device Name + Tab + UDID">
            Apple Developer 批量导入格式：设备名 + Tab + UDID
          </p>
        </section>
        """

    error_block = (
        f'<section class="banner warn" role="alert">{html.escape(error_message)}</section>'
        if error_message
        else ""
    )

    http_notice = ""
    if not is_https:
        http_notice = """
        <div class="notice info">
          <strong data-zh="关于局域网 HTTP 的说明" data-en="Plain HTTP Note">关于局域网 HTTP 的说明</strong>
          <p data-zh="当前通过 HTTP 访问。部分 iOS 16/17/18 版本在安装描述文件回调时要求 HTTPS；若点击安装后提示连接失败，请使用 HTTPS 地址（开启 Native TLS / Relay / 隧道），或直接使用下方「方法二：Mac 数据线一键读取」。"
             data-en="You are visiting over plain HTTP. Some iOS versions require HTTPS for Profile Service callbacks. If installation fails to return, use an HTTPS URL (Native TLS / Relay / tunnel) or Method 2 (Mac USB cable).">
             当前通过 HTTP 访问。部分 iOS 16/17/18 版本在安装描述文件回调时要求 HTTPS；若点击安装后提示连接失败，请使用 HTTPS 地址（开启 Native TLS / Relay / 隧道），或直接使用下方「方法二：Mac 数据线一键读取」。
          </p>
        </div>
        """

    tls_cert_block = ""
    if has_tls_cert:
        tls_cert_block = """
        <div class="notice subtle">
          <a class="link" href="/ios/udid/tls-cert.cer"
             data-zh="下载本机 TLS 证书（若使用自签 HTTPS，需在 设置 → 关于本机 → 证书信任设置 中启用）"
             data-en="Download TLS certificate (for self-signed HTTPS, enable trust in Settings → About → Certificate Trust Settings)">
             下载本机 TLS 证书（若使用自签 HTTPS，需在 设置 → 关于本机 → 证书信任设置 中启用）
          </a>
        </div>
        """

    watch_sync_block = ""
    if clean_watch and watch_active:
        watch_esc = html.escape(clean_watch)
        watch_sync_block = f"""
        <div class="sync-row" data-watch-id="{watch_esc}">
          <input type="text" id="manual-device-name" class="input" maxlength="80"
            placeholder="设备备注名（可选，如 My iPhone）" />
          <button type="button" class="btn secondary" id="send-to-desktop-btn"
            data-zh="同步到电脑端 Looper" data-en="Send to Desktop Looper">同步到电脑端 Looper</button>
        </div>
        """

    page_html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <title>Looper · iOS UDID 获取助手</title>
  <style>
    :root {{
      --bg: #f6f7f9;
      --card: #ffffff;
      --text: #181c24;
      --muted: #5d6675;
      --border: #e3e7ee;
      --accent: #2563eb;
      --accent-hover: #1d4ed8;
      --ok-bg: #ecfdf3;
      --ok-text: #166534;
      --ok-border: #bbf7d0;
      --warn-bg: #fff7ed;
      --warn-text: #9a3412;
      --warn-border: #fed7aa;
      --info-bg: #eff6ff;
      --info-text: #1e40af;
      --info-border: #bfdbfe;
      --code-bg: #f1f4f8;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #111318;
        --card: #181c23;
        --text: #eef1f6;
        --muted: #98a2b3;
        --border: #2a303c;
        --accent: #3b82f6;
        --accent-hover: #60a5fa;
        --ok-bg: #0f291e;
        --ok-text: #86efac;
        --ok-border: #166534;
        --warn-bg: #2c1a0e;
        --warn-text: #fdba74;
        --warn-border: #9a3412;
        --info-bg: #13213c;
        --info-text: #93c5fd;
        --info-border: #1e40af;
        --code-bg: #101319;
      }}
    }}
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0; padding: 0;
      background: var(--bg); color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Helvetica Neue", sans-serif;
      line-height: 1.55;
      -webkit-font-smoothing: antialiased;
    }}
    main {{
      max-width: 560px;
      margin: 0 auto;
      padding: 20px 16px calc(32px + env(safe-area-inset-bottom));
      display: flex; flex-direction: column; gap: 14px;
    }}
    header {{
      display: flex; align-items: flex-start; justify-content: space-between; gap: 12px;
    }}
    h1 {{ margin: 0; font-size: 20px; font-weight: 650; letter-spacing: -0.01em; }}
    .subtitle {{ margin: 4px 0 0; font-size: 13px; color: var(--muted); }}
    .lang-btn {{
      border: 1px solid var(--border); background: var(--card); color: var(--text);
      border-radius: 999px; padding: 5px 11px; font-size: 12px; cursor: pointer; flex-shrink: 0;
    }}
    .card {{
      background: var(--card); border: 1px solid var(--border);
      border-radius: 14px; padding: 16px;
      display: flex; flex-direction: column; gap: 12px;
      box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
    }}
    .result-card {{ border-color: var(--ok-border); }}
    .card-head {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
    .section-title {{ margin: 0; font-size: 15px; font-weight: 600; }}
    .pill {{
      display: inline-flex; align-items: center; padding: 2px 9px; border-radius: 999px;
      font-size: 11px; font-weight: 600; border: 1px solid var(--border);
    }}
    .pill.ok {{ background: var(--ok-bg); color: var(--ok-text); border-color: var(--ok-border); }}
    .pill.accent {{ background: var(--info-bg); color: var(--info-text); border-color: var(--info-border); }}
    .udid-box {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 15px; font-weight: 600; word-break: break-all;
      background: var(--code-bg); border: 1px solid var(--border);
      border-radius: 10px; padding: 12px; user-select: all; -webkit-user-select: all;
    }}
    .meta {{ font-size: 12px; color: var(--muted); }}
    .btn-row {{ display: flex; flex-wrap: wrap; gap: 8px; }}
    .btn {{
      display: inline-flex; align-items: center; justify-content: center; gap: 6px;
      text-decoration: none; border-radius: 10px; padding: 11px 16px;
      font-size: 14px; font-weight: 600; cursor: pointer; border: 1px solid transparent;
    }}
    .btn.primary {{ background: var(--accent); color: #ffffff; width: 100%; }}
    .btn.primary:hover {{ background: var(--accent-hover); }}
    .btn.secondary {{
      background: var(--card); color: var(--text); border-color: var(--border);
    }}
    .banner, .notice {{
      border-radius: 12px; padding: 12px 14px; font-size: 13px; border: 1px solid var(--border);
    }}
    .banner.warn {{ background: var(--warn-bg); color: var(--warn-text); border-color: var(--warn-border); }}
    .notice.info {{ background: var(--info-bg); color: var(--info-text); border-color: var(--info-border); }}
    .notice.subtle {{ background: var(--code-bg); color: var(--muted); }}
    .notice p {{ margin: 4px 0 0; }}
    .hidden {{ display: none !important; }}
    ol.steps {{ margin: 0; padding-left: 20px; font-size: 13px; display: flex; flex-direction: column; gap: 6px; }}
    .hint {{ margin: 0; font-size: 13px; color: var(--muted); }}
    .hint.small {{ font-size: 12px; }}
    .input {{
      width: 100%; border: 1px solid var(--border); background: var(--code-bg); color: var(--text);
      border-radius: 10px; padding: 10px 12px; font-size: 13px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    }}
    .sync-row {{ display: flex; flex-direction: column; gap: 8px; }}
    .status-line {{ font-size: 12px; min-height: 18px; }}
    .status-line.ok {{ color: var(--ok-text); }}
    .status-line.warn {{ color: var(--warn-text); }}
    .link {{ color: var(--accent); text-decoration: none; font-size: 12px; word-break: break-word; }}
    .link:hover {{ text-decoration: underline; }}
    details summary {{ cursor: pointer; font-weight: 600; font-size: 14px; list-style: none; }}
    details summary::-webkit-details-marker {{ display: none; }}
    .toast {{
      position: fixed; left: 50%; bottom: calc(20px + env(safe-area-inset-bottom));
      transform: translateX(-50%); background: var(--text); color: var(--bg);
      padding: 8px 14px; border-radius: 999px; font-size: 12px; font-weight: 600;
      opacity: 0; pointer-events: none; transition: opacity 0.2s ease;
    }}
    .toast.show {{ opacity: 0.95; }}
  </style>
</head>
<body>
  <main>
    <header>
      <div>
        <h1 data-zh="iOS 设备 UDID 获取助手" data-en="iOS Device UDID Helper">iOS 设备 UDID 获取助手</h1>
        <p class="subtitle"
           data-zh="用于获取 iPhone / iPad 的 UDID 以便注册 Apple Developer 测试设备"
           data-en="Obtain your iPhone / iPad UDID for Apple Developer device registration">
           用于获取 iPhone / iPad 的 UDID 以便注册 Apple Developer 测试设备
        </p>
      </div>
      <button type="button" class="lang-btn" id="lang-toggle">EN</button>
    </header>

    <section class="banner warn hidden" id="webview-warning" role="alert">
      <strong data-zh="请在 Safari 浏览器中打开" data-en="Open in Safari">请在 Safari 浏览器中打开</strong>
      <div data-zh="检测到当前处于应用内置浏览器（微信/飞书等），iOS 仅允许在系统 Safari 中下载描述文件。请点击右上角「···」选择「在 Safari 中打开」。"
           data-en="In-app browser detected. iOS only allows downloading configuration profiles in Safari. Tap the top-right menu and choose Open in Safari.">
           检测到当前处于应用内置浏览器（微信/飞书等），iOS 仅允许在系统 Safari 中下载描述文件。请点击右上角「···」选择「在 Safari 中打开」。
      </div>
    </section>

    <section class="banner warn hidden" id="loopback-warning" role="alert">
      <strong data-zh="当前地址为本机回环地址" data-en="Loopback Address Detected">当前地址为本机回环地址</strong>
      <div data-zh="iPhone 无法直接访问 127.0.0.1 / localhost。请在电脑端 Looper「设置 → Mobile Devices」中开启局域网或远程访问后，使用手机扫描二维码访问。"
           data-en="An iPhone cannot reach 127.0.0.1 / localhost. Enable LAN or Relay access in desktop Looper Settings → Mobile Devices and scan the QR code from your iPhone.">
           iPhone 无法直接访问 127.0.0.1 / localhost。请在电脑端 Looper「设置 → Mobile Devices」中开启局域网或远程访问后，使用手机扫描二维码访问。
      </div>
    </section>

    {error_block}
    {result_block}

    <section class="card">
      <div class="card-head">
        <span class="pill accent" data-zh="方法一 · 推荐" data-en="Method 1 · Recommended">方法一 · 推荐</span>
        <h2 class="section-title" data-zh="Safari 描述文件一键自动获取" data-en="One-Tap Safari Profile">Safari 描述文件一键自动获取</h2>
      </div>
      <a class="btn primary" href="{html.escape(profile_href)}" id="download-profile-btn"
         data-zh="一键获取本机 UDID（下载临时描述文件）"
         data-en="Get This Device's UDID (Download Profile)">
         一键获取本机 UDID（下载临时描述文件）
      </a>
      <ol class="steps">
        <li data-zh="点击上方按钮，在 Safari 弹窗中点击「允许」下载配置描述文件。"
            data-en="Tap the button above and choose Allow in Safari to download the configuration profile.">
            点击上方按钮，在 Safari 弹窗中点击「允许」下载配置描述文件。</li>
        <li data-zh="打开 iPhone「设置」App，点击顶部的「已下载描述文件」（或 通用 → VPN 与设备管理）。"
            data-en="Open iOS Settings and tap Profile Downloaded at the top (or General → VPN & Device Management).">
            打开 iPhone「设置」App，点击顶部的「已下载描述文件」（或 通用 → VPN 与设备管理）。</li>
        <li data-zh="点击右上角「安装」并输入锁屏密码确认（提示“未签名”属正常现象）。系统仅发送 UDID/型号/系统版本，随后会自动销毁该临时描述文件并跳回本页显示 UDID。"
            data-en="Tap Install and enter your passcode (an unsigned warning is normal). iOS sends only UDID, model, and OS version, removes the temporary profile automatically, and returns here.">
            点击右上角「安装」并输入锁屏密码确认（提示“未签名”属正常现象）。系统仅发送 UDID/型号/系统版本，随后会自动销毁该临时描述文件并跳回本页显示 UDID。</li>
      </ol>
      {http_notice}
      {tls_cert_block}
    </section>

    <section class="card">
      <details open>
        <summary data-zh="方法二 · 数据线连接 Mac / Windows 查看（零网络依赖）"
                 data-en="Method 2 · Mac / Windows USB Cable (Offline)">
                 方法二 · 数据线连接 Mac / Windows 查看（零网络依赖）
        </summary>
        <div style="margin-top: 10px; display: flex; flex-direction: column; gap: 8px;">
          <ol class="steps">
            <li data-zh="最快捷：将 iPhone 用数据线连到运行 Looper 的 Mac，打开桌面端「设置 → Mobile Devices」，点击「检测本机 USB 连接的 iOS 设备」即可一键列出并复制 UDID。"
                data-en="Fastest: connect your iPhone to the Mac running Looper, open Settings → Mobile Devices, and click Detect USB iOS Devices.">
                最快捷：将 iPhone 用数据线连到运行 Looper 的 Mac，打开桌面端「设置 → Mobile Devices」，点击「检测本机 USB 连接的 iOS 设备」即可一键列出并复制 UDID。</li>
            <li data-zh="macOS 访达（Finder）：连接后在左侧栏选中 iPhone，连续点击设备名称下方型号/容量那一行文字，即可切换显示 UDID，右键即可复制。"
                data-en="macOS Finder: select your iPhone in the sidebar, click the model/capacity summary line under the device name until UDID appears, then right-click to copy.">
                macOS 访达（Finder）：连接后在左侧栏选中 iPhone，连续点击设备名称下方型号/容量那一行文字，即可切换显示 UDID，右键即可复制。</li>
            <li data-zh="macOS Xcode / Windows：Xcode 打开 Window → Devices and Simulators 查看 Identifier；Windows 打开 Apple Devices / iTunes 点击序列号切换显示 UDID。"
                data-en="Xcode / Windows: check Identifier in Xcode → Window → Devices and Simulators, or click Serial Number in Apple Devices / iTunes on Windows.">
                macOS Xcode / Windows：Xcode 打开 Window → Devices and Simulators 查看 Identifier；Windows 打开 Apple Devices / iTunes 点击序列号切换显示 UDID。</li>
          </ol>
        </div>
      </details>
    </section>

    <section class="card">
      <h2 class="section-title" data-zh="UDID 格式校验与转换" data-en="UDID Validator & Normalizer">UDID 格式校验与转换</h2>
      <p class="hint small"
         data-zh="支持校验 25 位现代 UDID、40 位经典 UDID，以及自动将 macOS 系统信息里的 24 位 USB 序列号补全为标准 25 位 UDID。"
         data-en="Validates 25-char modern UDIDs and 40-char classic UDIDs, and auto-converts 24-char macOS USB serials into canonical 25-char UDIDs.">
         支持校验 25 位现代 UDID、40 位经典 UDID，以及自动将 macOS 系统信息里的 24 位 USB 序列号补全为标准 25 位 UDID。
      </p>
      <input type="text" id="udid-input" class="input" autocomplete="off" spellcheck="false"
        placeholder="00008130-001A2B3C4D5E6F70" />
      <div class="status-line" id="udid-check-status"></div>
      <div class="btn-row">
        <button type="button" class="btn secondary" id="copy-normalized-btn" disabled
          data-zh="复制标准 UDID" data-en="Copy Normalized UDID">复制标准 UDID</button>
      </div>
      {watch_sync_block}
    </section>
  </main>
  <div class="toast" id="toast" role="status" aria-live="polite"></div>
  <script src="/ios/udid/app.js" defer></script>
</body>
</html>
"""
    return page_html.encode("utf-8")


def render_help_js() -> bytes:
    """Return standalone JS for ``/ios/udid`` (no inline script required by CSP)."""
    script = r"""(function () {
  var lang = (navigator.language || "zh").toLowerCase().startsWith("zh") ? "zh" : "en";
  var langBtn = document.getElementById("lang-toggle");
  var toastEl = document.getElementById("toast");
  var toastTimer = null;

  function showToast(msg) {
    if (!toastEl) return;
    toastEl.textContent = msg;
    toastEl.classList.add("show");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toastEl.classList.remove("show"); }, 1800);
  }

  function applyLang(next) {
    lang = next;
    document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
    if (langBtn) langBtn.textContent = lang === "zh" ? "EN" : "中文";
    var nodes = document.querySelectorAll("[data-zh][data-en]");
    for (var i = 0; i < nodes.length; i++) {
      nodes[i].textContent = lang === "zh" ? nodes[i].getAttribute("data-zh") : nodes[i].getAttribute("data-en");
    }
  }

  if (langBtn) {
    langBtn.addEventListener("click", function () {
      applyLang(lang === "zh" ? "en" : "zh");
    });
  }
  applyLang(lang);

  var ua = navigator.userAgent || "";
  var isInApp = /MicroMessenger|Lark|Feishu|DingTalk|QQ\/|Weibo/i.test(ua);
  var webviewWarn = document.getElementById("webview-warning");
  if (isInApp && webviewWarn) {
    webviewWarn.classList.remove("hidden");
  }

  var host = (window.location && window.location.hostname) || "";
  var loopbackWarn = document.getElementById("loopback-warning");
  if ((host === "127.0.0.1" || host === "localhost" || host === "::1") && loopbackWarn) {
    loopbackWarn.classList.remove("hidden");
  }

  function copyText(text) {
    if (!text) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () {
        showToast(lang === "zh" ? "已复制到剪贴板" : "Copied to clipboard");
      }).catch(function () {
        fallbackCopy(text);
      });
    } else {
      fallbackCopy(text);
    }
  }

  function fallbackCopy(text) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    try {
      document.execCommand("copy");
      showToast(lang === "zh" ? "已复制到剪贴板" : "Copied to clipboard");
    } catch (_err) {
      showToast(lang === "zh" ? "请长按上方文字手动复制" : "Please long-press to copy");
    }
    document.body.removeChild(ta);
  }

  var copyButtons = document.querySelectorAll("[data-copy]");
  for (var j = 0; j < copyButtons.length; j++) {
    copyButtons[j].addEventListener("click", function (ev) {
      copyText(ev.currentTarget.getAttribute("data-copy") || "");
    });
  }

  function normalizeUdid(raw) {
    var s = (raw || "").trim();
    if (/^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}$/.test(s)) return s.toUpperCase();
    if (/^[0-9A-Fa-f]{24}$/.test(s)) {
      var u = s.toUpperCase();
      return u.slice(0, 8) + "-" + u.slice(8);
    }
    if (/^[0-9A-Fa-f]{40}$/.test(s)) return s.toLowerCase();
    return null;
  }

  var inputEl = document.getElementById("udid-input");
  var statusEl = document.getElementById("udid-check-status");
  var copyNormBtn = document.getElementById("copy-normalized-btn");
  var sendBtn = document.getElementById("send-to-desktop-btn");
  var nameInput = document.getElementById("manual-device-name");
  var syncRow = document.querySelector("[data-watch-id]");
  var currentNormalized = null;

  function updateValidator() {
    if (!inputEl || !statusEl) return;
    var raw = inputEl.value.trim();
    if (!raw) {
      currentNormalized = null;
      statusEl.textContent = "";
      statusEl.className = "status-line";
      if (copyNormBtn) copyNormBtn.disabled = true;
      return;
    }
    var norm = normalizeUdid(raw);
    currentNormalized = norm;
    if (norm) {
      statusEl.textContent = (lang === "zh" ? "有效 UDID：" : "Valid UDID: ") + norm;
      statusEl.className = "status-line ok";
      if (copyNormBtn) copyNormBtn.disabled = false;
    } else {
      statusEl.textContent = lang === "zh"
        ? "格式无效：请输入 25 位（XXXXXXXX-XXXXXXXXXXXXXXXX）、24 位 USB 序列号或 40 位十六进制 UDID"
        : "Invalid format: expected 25-char XXXXXXXX-XXXXXXXXXXXXXXXX, 24-char USB serial, or 40-char hex UDID";
      statusEl.className = "status-line warn";
      if (copyNormBtn) copyNormBtn.disabled = true;
    }
  }

  if (inputEl) {
    inputEl.addEventListener("input", updateValidator);
  }
  if (copyNormBtn) {
    copyNormBtn.addEventListener("click", function () {
      if (currentNormalized) copyText(currentNormalized);
    });
  }
  if (sendBtn && syncRow) {
    sendBtn.addEventListener("click", function () {
      if (!currentNormalized) {
        updateValidator();
        showToast(lang === "zh" ? "请先输入有效 UDID" : "Enter a valid UDID first");
        return;
      }
      var watchId = syncRow.getAttribute("data-watch-id") || "";
      sendBtn.disabled = true;
      fetch("/ios/udid/report", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          watch_id: watchId,
          udid: currentNormalized,
          device_name: nameInput ? nameInput.value.trim() : ""
        })
      }).then(function (resp) {
        return resp.json().then(function (data) { return { ok: resp.ok, data: data }; });
      }).then(function (res) {
        if (res.ok) {
          showToast(lang === "zh" ? "已同步到电脑端 Looper" : "Sent to desktop Looper");
          if (statusEl) {
            statusEl.textContent = (lang === "zh" ? "已同步到电脑端：" : "Synced to desktop: ") + currentNormalized;
            statusEl.className = "status-line ok";
          }
        } else {
          showToast((res.data && res.data.error) || (lang === "zh" ? "同步失败" : "Sync failed"));
        }
      }).catch(function () {
        showToast(lang === "zh" ? "网络错误，请重试" : "Network error");
      }).finally(function () {
        sendBtn.disabled = false;
      });
    });
  }
})();
"""
    return script.encode("utf-8")
