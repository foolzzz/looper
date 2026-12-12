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
