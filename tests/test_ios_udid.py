"""Tests for the public iOS UDID help page, Apple OTA Profile Service flow, and macOS USB detector."""

from __future__ import annotations

import asyncio
import json
import plistlib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from looper.agents import ios_udid, operator_auth
from looper.agents.broadcast import Broadcaster
from looper.agents.http_server import AgentHTTPServer


def test_normalize_udid_handles_modern_usb24_classic_and_rejects_invalid() -> None:
    assert ios_udid.normalize_udid("00008130-001a2b3c4d5e6f70") == "00008130-001A2B3C4D5E6F70"
    assert ios_udid.normalize_udid("  00008130001a2b3c4d5e6f70  ") == "00008130-001A2B3C4D5E6F70"
    assert ios_udid.normalize_udid("A" * 40) == "a" * 40
    assert ios_udid.normalize_udid("") is None
    assert ios_udid.normalize_udid("not-a-udid") is None
    assert ios_udid.normalize_udid("00008130-001A2B3C4D5E6F7") is None  # too short
    assert ios_udid.normalize_udid("00008130-001A2B3C4D5E6F7Z") is None  # non-hex


def test_extract_udid_from_pkcs7_wrapped_plist_and_rejects_xxe() -> None:
    xml_plist = plistlib.dumps(
        {"UDID": "00008140-0011223344556677", "PRODUCT": "iPhone17,2", "VERSION": "18.2"},
        fmt=plistlib.FMT_XML,
    )
    # Simulate DER PKCS#7 CMS SignedData binary prefix and signature trailer around XML plist.
    pkcs7_body = b"\x30\x82\x04\x12\x06\x09\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02" + xml_plist + b"\x31\x82\x01\x00\xab\xcd"
    extracted = ios_udid.extract_udid_from_enrollment_body(pkcs7_body)
    assert extracted["udid"] == "00008140-0011223344556677"
    assert extracted["product"] == "iPhone17,2"
    assert extracted["version"] == "18.2"

    # Reject XXE entity declarations before plistlib.loads.
    xxe_body = b"<plist version='1.0'><!ENTITY xxe SYSTEM 'file:///etc/passwd'><dict><key>UDID</key><string>00008140-0011223344556677</string></dict></plist>"
    with pytest.raises(ios_udid.IosUdidError, match="entity"):
        ios_udid.extract_udid_from_enrollment_body(xxe_body)

    # Reject oversized body (> 64 KiB).
    with pytest.raises(ios_udid.IosUdidError, match="64 KiB"):
        ios_udid.extract_udid_from_enrollment_body(b"A" * (ios_udid.MAX_ENROLL_BODY_BYTES + 1))


def test_build_mobileconfig_requests_minimal_device_attributes() -> None:
    raw = ios_udid.build_mobileconfig("https://looper.example.test/ios/udid/enroll?nonce=abc12345")
    parsed = plistlib.loads(raw)
    assert parsed["PayloadType"] == "Profile Service"
    assert parsed["PayloadContent"]["URL"] == "https://looper.example.test/ios/udid/enroll?nonce=abc12345"
    assert parsed["PayloadContent"]["DeviceAttributes"] == ["UDID", "PRODUCT", "VERSION"]
    for forbidden in ("IMEI", "ICCID", "MEID", "SERIAL"):
        assert forbidden not in parsed["PayloadContent"]["DeviceAttributes"]


def test_parse_xctrace_and_system_profiler_usb_devices() -> None:
    xctrace_stdout = """== Devices ==
My MacBook Pro (15.2) (11111111-2222-3333-4444-555555555555)
Alice's iPhone 16 Pro (18.2) (00008140-001234567890ABCD)
== Devices Offline ==
Bob's iPad Air (18.1) (00008120-00ABCDEF01234567)
== Simulators ==
iPhone 16 (18.2) (AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE)
"""
    devices = ios_udid.parse_xctrace_devices(xctrace_stdout)
    assert [d["udid"] for d in devices] == [
        "00008140-001234567890ABCD",
        "00008120-00ABCDEF01234567",
    ]
    assert devices[0]["name"] == "Alice's iPhone 16 Pro"
    assert devices[0]["os_version"] == "18.2"

    sp_json = json.dumps({
        "SPUSBDataType": [
            {
                "_name": "USB31Bus",
                "_items": [
                    {
                        "_name": "iPhone",
                        "serial_num": "00008140001234567890abcd",
                        "product_id": "0x12a8",
                    },
                    {
                        "_name": "USB Hub",
                        "_items": [
                            {
                                "_name": "iPad Pro",
                                "serial_num": "0123456789abcdef0123456789abcdef01234567",
                            }
                        ],
                    },
                ],
            }
        ]
    })
    usb_devices = ios_udid.parse_system_profiler_usb(sp_json)
    assert [d["udid"] for d in usb_devices] == [
        "00008140-001234567890ABCD",
        "0123456789abcdef0123456789abcdef01234567",
    ]


def test_detect_usb_ios_devices_non_darwin_returns_unsupported() -> None:
    res = asyncio.run(ios_udid.detect_usb_ios_devices(platform_name="linux"))
    assert res == {"supported": False, "devices": []}


def test_operator_auth_routes_ios_udid_to_mobile_access() -> None:
    assert operator_auth.access("/ios/udid") is operator_auth.Access.MOBILE
    assert operator_auth.access("/ios/udid/app.js") is operator_auth.Access.MOBILE
    assert operator_auth.access("/ios/udid/profile.mobileconfig") is operator_auth.Access.MOBILE
    assert operator_auth.access("/ios/udid/enroll") is operator_auth.Access.MOBILE
    assert operator_auth.access("/ios/udid-other") is operator_auth.Access.DASHBOARD


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_call(
    url: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def test_http_ios_udid_end_to_end_ota_and_manual_report(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = AgentHTTPServer(
            broadcaster=Broadcaster(),
            web_adapter=MagicMock(),
            task_router=MagicMock(),
            supervisor=MagicMock(),
            host="127.0.0.1",
            port=0,
            static_dir=tmp_path,
            runtime_root=tmp_path,
            operator_token="op_test_token_1234567890",
        )
        await server.start()
        try:
            base = f"http://127.0.0.1:{server._port}"

            # 1. Public unauthenticated access to /ios/udid and /ios/udid/app.js (no operator token).
            status, hdrs, html_bytes = await asyncio.to_thread(_http_call, f"{base}/ios/udid")
            assert status == 200
            assert "script-src 'self'" in hdrs.get("content-security-policy", "")
            assert "unsafe-inline" not in hdrs.get("content-security-policy", "").split("script-src")[1].split(";")[0]
            assert b"iOS" in html_bytes and b"/ios/udid/profile.mobileconfig" in html_bytes

            js_status, js_hdrs, js_bytes = await asyncio.to_thread(_http_call, f"{base}/ios/udid/app.js")
            assert js_status == 200
            assert "javascript" in js_hdrs.get("content-type", "")
            assert b"normalizeUdid" in js_bytes

            # 2. Desktop creates a watch session; iPhone downloads .mobileconfig linked to that watch.
            watch = server._ios_udid.create_watch()
            watch_id = watch["watch_id"]
            mc_status, mc_hdrs, mc_bytes = await asyncio.to_thread(
                _http_call, f"{base}/ios/udid/profile.mobileconfig?watch={watch_id}"
            )
            assert mc_status == 200
            assert "application/x-apple-aspen-config" in mc_hdrs.get("content-type", "")
            parsed_mc = plistlib.loads(mc_bytes)
            enroll_url = parsed_mc["PayloadContent"]["URL"]
            assert enroll_url.startswith(f"{base}/ios/udid/enroll?nonce=")

            # 3. iOS profiled POSTs PKCS#7-wrapped plist -> must return 301 Moved Permanently.
            device_plist = plistlib.dumps(
                {"UDID": "00008140-0011223344556677", "PRODUCT": "iPhone17,1", "VERSION": "18.2"},
                fmt=plistlib.FMT_XML,
            )
            wrapped = b"\x30\x82\x02\x00" + device_plist + b"\x00\x01\x02"
            e_status, e_hdrs, _ = await asyncio.to_thread(
                _http_call,
                enroll_url,
                method="POST",
                body=wrapped,
                headers={"Content-Type": "application/pkcs7-signature"},
            )
            assert e_status == 301
            location = e_hdrs.get("location", "")
            assert location.startswith(f"{base}/ios/udid?result=")
            assert f"watch={watch_id}" in location

            # 4. Replay of the same one-time nonce must fail with 400.
            replay_status, _, _ = await asyncio.to_thread(
                _http_call, enroll_url, method="POST", body=wrapped
            )
            assert replay_status == 400

            # 5. Safari opens the 301 Location URL and sees the captured UDID + desktop watch has it!
            r_status, _, r_html = await asyncio.to_thread(_http_call, location)
            assert r_status == 200
            assert b"00008140-0011223344556677" in r_html
            assert b"iPhone17,1" in r_html

            polled = server._ios_udid.poll_watch(watch_id)
            assert polled["active"] is True
            assert polled["captured"] is not None
            assert polled["captured"]["udid"] == "00008140-0011223344556677"
            assert polled["captured"]["source"] == "ota_profile"

            # 6. Manual phone-to-desktop relay normalizes 24-char USB serial and syncs to a watch session.
            watch2 = server._ios_udid.create_watch()
            rep_status, _, rep_body = await asyncio.to_thread(
                _http_call,
                f"{base}/ios/udid/report",
                method="POST",
                body=json.dumps({
                    "watch_id": watch2["watch_id"],
                    "udid": "0000813000aabbccddeeff11",
                    "device_name": "Test Phone",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            assert rep_status == 200
            rep_data = json.loads(rep_body.decode("utf-8"))
            assert rep_data["captured"]["udid"] == "00008130-00AABBCCDDEEFF11"
            assert server._ios_udid.poll_watch(watch2["watch_id"])["captured"]["device_name"] == "Test Phone"
        finally:
            await server.stop()

    asyncio.run(scenario())
