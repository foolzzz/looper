"""Unit & DB tests for direct Apple APNs HTTP/2 push (ES256 JWT, .p8 checks, 410 cleanup, privacy payload)."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from looper.agents import mobile_push
from looper.db import mobile_devices as db_mobile
from tests.db_support import DSN, run_db


def _make_p8(path: Path, *, mode: int = 0o600) -> tuple[ec.EllipticCurvePrivateKey, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pem)
    os.chmod(path, mode)
    return key, pem


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + pad)


def test_es256_jwt_signature_verifies_and_caches_45_minutes(tmp_path: Path):
    mobile_push.clear_jwt_cache()
    key, pem = _make_p8(tmp_path / "AuthKey_TEST123456.p8")

    now = [1_700_000_000.0]
    tok1 = mobile_push.sign_apns_jwt(team_id="TEAM123456", key_id="KEY1234567", p8_pem=pem, clock=lambda: now[0])

    # Verify JWT structure & cryptographic ES256 signature.
    header_b64, claims_b64, sig_b64 = tok1.split(".")
    header = json.loads(_b64url_decode(header_b64))
    claims = json.loads(_b64url_decode(claims_b64))
    assert header == {"alg": "ES256", "kid": "KEY1234567"}
    assert claims == {"iss": "TEAM123456", "iat": 1_700_000_000}

    raw_sig = _b64url_decode(sig_b64)
    assert len(raw_sig) == 64
    r = int.from_bytes(raw_sig[:32], "big")
    s = int.from_bytes(raw_sig[32:], "big")
    der_sig = encode_dss_signature(r, s)
    key.public_key().verify(der_sig, f"{header_b64}.{claims_b64}".encode("ascii"), ec.ECDSA(hashes.SHA256()))

    # Cached within 45 minutes.
    now[0] += 44 * 60
    tok2 = mobile_push.sign_apns_jwt(team_id="TEAM123456", key_id="KEY1234567", p8_pem=pem, clock=lambda: now[0])
    assert tok2 == tok1

    # Rotates after 45 minutes.
    now[0] += 2 * 60
    tok3 = mobile_push.sign_apns_jwt(team_id="TEAM123456", key_id="KEY1234567", p8_pem=pem, clock=lambda: now[0])
    assert tok3 != tok1


def test_p8_validation_enforces_runtime_root_and_0600_mode(tmp_path: Path):
    runtime_root = tmp_path / "rt"
    runtime_root.mkdir()
    outside = tmp_path / "outside.p8"
    _make_p8(outside, mode=0o600)

    inside_world = runtime_root / "apns" / "world.p8"
    _make_p8(inside_world, mode=0o644)

    inside_good = runtime_root / "apns" / "good.p8"
    _make_p8(inside_good, mode=0o600)

    symlink_p8 = runtime_root / "apns" / "link.p8"
    symlink_p8.symlink_to(inside_good)

    async def run():
        with pytest.raises(mobile_push.PushConfigError, match="runtime root"):
            await mobile_push.validate_p8_key(str(outside), runtime_root)
        with pytest.raises(mobile_push.PushConfigError, match="chmod 600"):
            await mobile_push.validate_p8_key("apns/world.p8", runtime_root)
        with pytest.raises(mobile_push.PushConfigError, match="symbolic link"):
            await mobile_push.validate_p8_key("apns/link.p8", runtime_root)
        pem, rel = await mobile_push.validate_p8_key("apns/good.p8", runtime_root)
        assert b"BEGIN PRIVATE KEY" in pem and rel == "apns/good.p8"

    import asyncio
    asyncio.run(run())


def test_build_apns_payload_includes_multi_looper_metadata():
    payload = mobile_push.build_apns_payload(
        device_id="dev-aabbccddeeff",
        event_kind="gate_opened",
        entity_id="42",
        title="Gate 待批 · step-1",
        body="Approve deployment?\nsecret-line",
    )
    assert payload["aps"]["alert"]["title"] == "Gate 待批 · step-1"
    assert "\n" not in payload["aps"]["alert"]["body"]
    assert payload["looper"] == {
        "device_id": "dev-aabbccddeeff",
        "event_kind": "gate_opened",
        "entity_id": "42",
    }


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_apns_delivery_dedup_and_410_400_token_cleanup(monkeypatch, tmp_path: Path):
    mobile_push.clear_jwt_cache()
    p8_path = tmp_path / "apns" / "AuthKey.p8"
    _make_p8(p8_path, mode=0o600)

    async def check(pool):
        # Configure APNs push safely; status must never return private key content.
        cfg = await mobile_push.configure(
            {
                "enabled": True,
                "team_id": "TEAM123456",
                "key_id": "KEY1234567",
                "bundle_id": "com.example.looper",
                "p8_key_path": "apns/AuthKey.p8",
                "environment": "production",
                "cooldown_seconds": 300,
            },
            runtime_root=tmp_path,
            pool=pool,
        )
        assert cfg["configured"] is True and cfg["p8_key_valid"] is True
        assert "BEGIN PRIVATE KEY" not in json.dumps(cfg)

        # Pair two devices with APNs tokens.
        c1 = await db_mobile.create_pairing_code(scope="full", pool=pool)
        dev1, _ = await db_mobile.exchange_pairing_code(
            c1["code"], name="Phone 1", platform="ios", push_provider="apns", push_token="tok-ok-111", pool=pool
        )
        c2 = await db_mobile.create_pairing_code(scope="full", pool=pool)
        dev2, _ = await db_mobile.exchange_pairing_code(
            c2["code"], name="Phone 2", platform="ios", push_provider="apns_sandbox", push_token="tok-gone-222", pool=pool
        )

        seen_requests: list[tuple[str, dict, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_requests.append((str(request.url), dict(request.headers), body))
            if str(request.url).endswith("/tok-gone-222"):
                return httpx.Response(410, json={"reason": "Unregistered"})
            return httpx.Response(200)

        transport = httpx.MockTransport(handler)
        res = await mobile_push.send_event(
            "gate_opened",
            "gate-7",
            title="Gate 待批",
            body="Need approval",
            runtime_root=tmp_path,
            pool=pool,
            transport=transport,
        )
        assert res["sent"] == 1 and res["failed"] == 1 and res["attempted"] == 2
        assert len(seen_requests) == 2

        # Verify APNs headers & multi-Looper payload contract.
        url1, hdrs1, body1 = next(r for r in seen_requests if r[0].endswith("/tok-ok-111"))
        assert url1 == "https://api.push.apple.com/3/device/tok-ok-111"
        assert hdrs1["apns-topic"] == "com.example.looper"
        assert hdrs1["authorization"].startswith("bearer ")
        assert body1["looper"] == {"device_id": dev1["device_id"], "event_kind": "gate_opened", "entity_id": "gate-7"}

        url2, _, _ = next(r for r in seen_requests if r[0].endswith("/tok-gone-222"))
        assert url2 == "https://api.sandbox.push.apple.com/3/device/tok-gone-222"

        # 410 Unregistered automatically cleared Phone 2's push_token!
        d2_after = await db_mobile.get_device(dev2["device_id"], include_push_token=True, pool=pool)
        assert d2_after is not None and d2_after["push_token"] is None and d2_after["has_push_token"] is False

        # Cooldown dedup skips Phone 1 on immediate repeat of same (device, event_kind, entity_id).
        seen_requests.clear()
        res_dup = await mobile_push.send_event(
            "gate_opened",
            "gate-7",
            title="Gate 待批",
            body="Need approval",
            runtime_root=tmp_path,
            pool=pool,
            transport=transport,
        )
        assert res_dup["sent"] == 0 and res_dup["skipped"] == 1 and len(seen_requests) == 0

        # 400 BadDeviceToken also auto-clears push_token.
        def bad_token_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"reason": "BadDeviceToken"})

        res_bad = await mobile_push.send_event(
            "test",
            "test",
            title="Test",
            body="Check",
            device_id=dev1["device_id"],
            runtime_root=tmp_path,
            pool=pool,
            transport=httpx.MockTransport(bad_token_handler),
        )
        assert res_bad["failed"] == 1 and res_bad["results"][0]["token_cleared"] is True
        d1_after = await db_mobile.get_device(dev1["device_id"], include_push_token=True, pool=pool)
        assert d1_after is not None and d1_after["push_token"] is None

    run_db(check, monkeypatch)


def test_desktop_approval_gate_opened_and_silent_dismiss_payloads():
    # 1. desktop_approval is enabled in CONFIGURABLE_EVENTS & builds privacy-safe payload.
    assert "desktop_approval" in mobile_push.CONFIGURABLE_EVENTS
    assert mobile_push.DEFAULT_EVENTS["desktop_approval"] is True
    desktop = mobile_push.build_desktop_approval_payload(
        device_id="dev-112233",
        entity_id="dc-99",
        bundle_id="com.apple.Safari",
        action_kind="click",
        requires_foreground=True,
    )
    assert desktop["aps"]["category"] == "desktop_approval"
    assert desktop["aps"]["sound"] == "default"
    assert desktop["looper"]["event_kind"] == "desktop_approval"
    assert desktop["looper"]["entity_id"] == "dc-99"
    assert desktop["looper"]["bundle_id"] == "com.apple.Safari"
    assert desktop["looper"]["action_kind"] == "click"
    assert desktop["looper"]["requires_foreground"] is True
    assert desktop["looper"]["apns-collapse-id"] == "desktop:dc-99"

    # 2. gate_opened includes task_id, step_key, and deterministic apns-collapse-id.
    gate = mobile_push.build_gate_opened_payload(
        device_id="dev-112233",
        entity_id="42",
        task_id="task-77",
        step_key="release-approval",
        title="Gate 待批 · release-approval",
        body="Ship v2.16?",
    )
    assert gate["aps"]["category"] == "gate_opened"
    assert gate["looper"]["task_id"] == "task-77"
    assert gate["looper"]["step_key"] == "release-approval"
    assert gate["looper"]["apns-collapse-id"] == "gate:task-77:release-approval"

    # 3. Silent cross-device dismissal payload uses content-available: 1 and dismiss_entity_id.
    dismiss = mobile_push.build_silent_dismiss_payload(
        device_id="dev-112233",
        dismiss_entity_id="42",
        event_kind="gate_opened",
        collapse_id="gate:task-77:release-approval",
    )
    assert dismiss["aps"] == {"content-available": 1}
    assert dismiss["looper"]["event_kind"] == "dismiss"
    assert dismiss["looper"]["dismiss_entity_id"] == "42"
    assert dismiss["looper"]["source_event_kind"] == "gate_opened"
    assert dismiss["looper"]["apns-collapse-id"] == "gate:task-77:release-approval"


def test_mobile_devices_test_push_registered_and_read_only_denied():
    from looper.agents import api_v1, mobile_auth

    op = api_v1.find("POST", "/api/v1/mobile_devices/test_push")
    assert op is not None
    assert op.operation_id == "mobile_devices.test_push"
    assert op.operator_only is True
    assert op.risk == "write"
    assert mobile_auth.is_read_only_allowed(op) is False

    # Verify explicit read-only denials for Mode C desktop & manager session mutations.
    for denied in (
        "browser.desktop_approve_once",
        "browser.desktop_approve_session",
        "browser.desktop_deny",
        "browser.desktop_grant_decide",
        "browser.desktop_confirm",
        "manager_sessions.create",
        "manager_sessions.rename",
        "manager_sessions.archive",
        "manager_sessions.restore",
        "manager_sessions.reset",
        "mobile_devices.test_push",
    ):
        assert denied in mobile_auth._READ_ONLY_DENIED_OPS

    for existing_op_id in (
        "manager_sessions.create",
        "manager_sessions.rename",
        "manager_sessions.archive",
        "manager_sessions.restore",
        "manager_sessions.reset",
    ):
        existing_op = next(o for o in api_v1.operations() if o.operation_id == existing_op_id)
        assert mobile_auth.is_read_only_allowed(existing_op) is False


def test_send_event_and_silent_dismiss_headers_with_mock_transport(monkeypatch, tmp_path: Path):
    import asyncio

    mobile_push.clear_jwt_cache()
    p8_path = tmp_path / "apns" / "AuthKey.p8"
    _make_p8(p8_path, mode=0o600)

    cfg = {
        "enabled": True,
        "team_id": "TEAM123456",
        "key_id": "KEY1234567",
        "bundle_id": "dev.looper.ios",
        "p8_key_path": "apns/AuthKey.p8",
        "environment": "production",
        "events": dict(mobile_push.DEFAULT_EVENTS),
        "cooldown_seconds": 300,
    }
    devices = [
        {"device_id": "dev-a", "push_provider": "apns", "push_token": "tok-a"},
        {"device_id": "dev-b", "push_provider": "apns_sandbox", "push_token": "tok-b"},
    ]

    async def fake_load_config(*, pool=None):
        return cfg

    async def fake_list_push_targets(*, device_id=None, pool=None):
        if device_id:
            return [d for d in devices if d["device_id"] == device_id]
        return list(devices)

    async def fake_was_sent(*args, **kwargs):
        return False

    async def fake_record(*args, **kwargs):
        return None

    monkeypatch.setattr(mobile_push, "load_config", fake_load_config)
    monkeypatch.setattr(db_mobile, "list_push_targets", fake_list_push_targets)
    monkeypatch.setattr(db_mobile, "was_push_sent_recently", fake_was_sent)
    monkeypatch.setattr(db_mobile, "record_push_delivery", fake_record)

    captured: list[tuple[str, dict[str, str], dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((str(request.url), dict(request.headers), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200)

    transport = httpx.MockTransport(handler)

    async def run():
        res_gate = await mobile_push.send_event(
            "gate_opened",
            "g-9",
            title="Gate 待批",
            body="Approve?",
            task_id="t-1",
            step_key="ship",
            device_id="dev-a",
            runtime_root=tmp_path,
            transport=transport,
        )
        assert res_gate["sent"] == 1
        assert len(captured) == 1
        _, hdrs, body = captured[0]
        assert hdrs["apns-collapse-id"] == "gate:t-1:ship"
        assert hdrs["apns-push-type"] == "alert"
        assert body["looper"]["task_id"] == "t-1"
        assert body["looper"]["step_key"] == "ship"

        captured.clear()
        res_dismiss = await mobile_push.send_silent_dismiss(
            "g-9",
            event_kind="gate_opened",
            collapse_id="gate:t-1:ship",
            exclude_device_id="dev-a",
            runtime_root=tmp_path,
            transport=transport,
        )
        assert res_dismiss["sent"] == 1
        assert len(captured) == 1
        url, dhdrs, dbody = captured[0]
        assert url.endswith("/tok-b")
        assert dhdrs["apns-push-type"] == "background"
        assert dhdrs["apns-priority"] == "5"
        assert dhdrs["apns-collapse-id"] == "gate:t-1:ship"
        assert dbody["aps"] == {"content-available": 1}
        assert dbody["looper"]["dismiss_entity_id"] == "g-9"

    asyncio.run(run())


def test_build_live_activity_payload_and_headers():
    headers = mobile_push.liveactivity_headers("dev.looper.ios", timestamp=1_700_000_000)
    assert headers == {
        "apns-push-type": "liveactivity",
        "apns-topic": "dev.looper.ios.push-type.liveactivity",
        "apns-priority": "10",
        "apns-expiration": "1700003600",
    }
    # Passing an already-suffixed topic must not double-append.
    headers_suffixed = mobile_push.liveactivity_headers(
        "dev.looper.ios.push-type.liveactivity", timestamp=1_700_000_100
    )
    assert headers_suffixed["apns-topic"] == "dev.looper.ios.push-type.liveactivity"
    assert headers_suffixed["apns-expiration"] == "1700003700"

    with pytest.raises(ValueError, match="topic"):
        mobile_push.liveactivity_headers("   ", timestamp=1_700_000_000)

    update_payload = mobile_push.build_live_activity_payload(
        task_id="task-42",
        task_name="Ship M5\nBuild",
        step_label="Running Xcode tests",
        progress=1.4,
        needs_you=True,
        event_type="update",
        timestamp=1_700_000_050,
    )
    assert update_payload["aps"]["timestamp"] == 1_700_000_050
    assert update_payload["aps"]["event"] == "update"
    assert "dismissal-date" not in update_payload["aps"]
    state = update_payload["aps"]["content-state"]
    assert state == {
        "stepLabel": "Running Xcode tests",
        "progress": 1.0,
        "statusText": "Needs You",
        "needsYou": True,
        "updatedAt": 1_700_000_050,
    }
    assert update_payload["looper"] == {
        "task_id": "task-42",
        "task_name": "Ship M5 Build",
        "event_kind": "live_activity",
    }

    end_payload = mobile_push.build_live_activity_payload(
        "task-42",
        "Ship M5",
        "Done",
        -0.5,
        False,
        event_type="end",
        timestamp=1_700_000_200,
    )
    assert end_payload["aps"]["event"] == "end"
    assert end_payload["aps"]["dismissal-date"] == 1_700_000_500
    assert end_payload["aps"]["content-state"]["progress"] == 0.0
    assert end_payload["aps"]["content-state"]["statusText"] == "Completed"
    assert end_payload["aps"]["content-state"]["needsYou"] is False

    with pytest.raises(ValueError, match="event_type"):
        mobile_push.build_live_activity_payload("t1", "Name", "Step", 0.5, False, event_type="invalid")


def test_send_live_activity_update_uses_live_activity_tokens(monkeypatch, tmp_path: Path):
    import asyncio

    mobile_push.clear_jwt_cache()
    p8_path = tmp_path / "apns" / "AuthKey.p8"
    _make_p8(p8_path, mode=0o600)

    cfg = {
        "enabled": True,
        "team_id": "TEAM123456",
        "key_id": "KEY1234567",
        "bundle_id": "dev.looper.ios",
        "p8_key_path": "apns/AuthKey.p8",
        "environment": "production",
        "events": dict(mobile_push.DEFAULT_EVENTS),
        "cooldown_seconds": 300,
    }
    devices = [
        {
            "device_id": "dev-la-1",
            "push_provider": "apns",
            "push_token": "tok-alert-1",
            "live_activity_tokens": {"task-99": "la-tok-999"},
        },
        {
            "device_id": "dev-la-2",
            "push_provider": "apns_sandbox",
            "push_token": "tok-alert-2",
            "live_activity_tokens": {"other-task": "la-tok-other"},
        },
    ]

    async def fake_load_config(*, pool=None):
        return cfg

    async def fake_list_push_targets(*, device_id=None, pool=None):
        return list(devices)

    monkeypatch.setattr(mobile_push, "load_config", fake_load_config)
    monkeypatch.setattr(db_mobile, "list_push_targets", fake_list_push_targets)

    captured: list[tuple[str, dict[str, str], dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((str(request.url), dict(request.headers), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200)

    res = asyncio.run(
        mobile_push.send_live_activity_update(
            "task-99",
            "Build iOS M5",
            "Testing Widget",
            0.75,
            needs_you=True,
            event_type="update",
            timestamp=1_700_000_900,
            runtime_root=tmp_path,
            transport=httpx.MockTransport(handler),
        )
    )
    assert res["attempted"] == 1 and res["sent"] == 1 and res["failed"] == 0
    assert len(captured) == 1
    url, hdrs, body = captured[0]
    assert url == "https://api.push.apple.com/3/device/la-tok-999"
    assert hdrs["apns-push-type"] == "liveactivity"
    assert hdrs["apns-topic"] == "dev.looper.ios.push-type.liveactivity"
    assert body["aps"]["event"] == "update"
    assert body["aps"]["content-state"]["stepLabel"] == "Testing Widget"
    assert body["aps"]["content-state"]["progress"] == 0.75
    assert body["aps"]["content-state"]["needsYou"] is True
