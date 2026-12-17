"""Unit tests for ``looper.relay.protocol``, ``looper.relay.state`` and ``looper relay`` CLI."""

from __future__ import annotations

import json
import stat
import struct
from pathlib import Path

import pytest

from looper import cli
from looper.relay.protocol import (
    DATA_FLAG_EOS,
    DATA_KIND_REQ_BODY,
    DATA_KIND_RES_BODY,
    JOIN_SECRET_PREFIX,
    MAX_DATA_CHUNK_BYTES,
    PROTOCOL_VERSION,
    RELAY_TOKEN_PREFIX,
    RESERVED_SLUGS,
    ProtocolError,
    decode_control,
    decode_data_frame,
    encode_control,
    encode_data_frame,
    generate_join_secret,
    generate_relay_token,
    hash_secret,
    is_valid_slug,
    make_hello,
    make_req_end,
    make_req_head,
    make_res_end,
    make_res_head,
    make_stream_cancel,
    make_stream_window,
    sanitize_request_headers,
    sanitize_response_headers,
    strip_hop_by_hop_headers,
    validate_slug,
    verify_secret_hash,
)
from looper.relay.server import RelayServerConfig
from looper.relay.state import (
    InvalidJoinSecretError,
    ReadOnlyStateError,
    RelayStateError,
    RelayStateStore,
    SlugNotFoundError,
    SlugTakenError,
)


def test_control_frames_round_trip():
    frames = [
        make_hello(slug="alice-mac", generation=3, public_url="https://alice-mac.example.test"),
        make_req_head(
            stream_id=1,
            method="POST",
            path="/api/v1/tasks?limit=10",
            headers=[("content-type", "application/json")],
            has_body=True,
            client_ip="203.0.113.5",
            forwarded_proto="https",
            forwarded_host="alice-mac.example.test",
        ),
        make_req_end(stream_id=1),
        make_res_head(stream_id=1, status=200, headers=[("content-type", "text/event-stream")], reason="OK"),
        make_res_end(stream_id=1),
        make_stream_cancel(stream_id=1, reason="client_disconnected"),
        make_stream_window(stream_id=1, delta=65536),
    ]
    for frame in frames:
        encoded = encode_control(frame)
        decoded = decode_control(encoded)
        assert decoded == frame
    assert frames[0]["protocol"] == PROTOCOL_VERSION


@pytest.mark.parametrize(
    "bad",
    [
        "not-json",
        "[]",
        '{"type":"unknown"}',
        '{"type":"req_end","stream_id":0}',
        '{"type":"req_end","stream_id":true}',
        '{"type":"stream_window","stream_id":1,"delta":0}',
        '{"type":"stream_window","stream_id":1,"delta":-5}',
        '{"type":"res_head","stream_id":1,"status":99}',
        '{"type":"req_head","stream_id":1,"method":"","path":"/"}',
        '{"type":"req_head","stream_id":1,"method":"GET","path":"no-leading-slash"}',
        '{"type":"req_head","stream_id":1,"method":"GET","path":"/","headers":"bad"}',
        b"\xff\xfe",
    ],
)
def test_decode_control_rejects_malformed_frames(bad):
    with pytest.raises(ProtocolError):
        decode_control(bad)


def test_binary_data_frame_round_trip_and_wire_layout():
    raw = encode_data_frame(DATA_KIND_REQ_BODY, 42, b"hello world", eos=False)
    assert raw[:6] == struct.pack("!BBI", DATA_KIND_REQ_BODY, 0, 42)
    decoded = decode_data_frame(raw)
    assert decoded.kind == DATA_KIND_REQ_BODY
    assert decoded.flags == 0
    assert decoded.eos is False
    assert decoded.stream_id == 42
    assert decoded.payload == b"hello world"

    raw_eos = encode_data_frame(DATA_KIND_RES_BODY, 0xFFFFFFFF, b"", eos=True)
    assert raw_eos == struct.pack("!BBI", DATA_KIND_RES_BODY, DATA_FLAG_EOS, 0xFFFFFFFF)
    decoded_eos = decode_data_frame(raw_eos)
    assert decoded_eos.kind == DATA_KIND_RES_BODY
    assert decoded_eos.eos is True
    assert decoded_eos.stream_id == 0xFFFFFFFF
    assert decoded_eos.payload == b""

    max_frame = encode_data_frame(DATA_KIND_RES_BODY, 7, b"x" * MAX_DATA_CHUNK_BYTES)
    assert len(decode_data_frame(max_frame).payload) == MAX_DATA_CHUNK_BYTES


def test_binary_data_frame_rejects_invalid_inputs():
    with pytest.raises(ProtocolError):
        encode_data_frame(0x03, 1, b"a")
    with pytest.raises(ProtocolError):
        encode_data_frame(DATA_KIND_REQ_BODY, 0, b"a")
    with pytest.raises(ProtocolError):
        encode_data_frame(DATA_KIND_REQ_BODY, 1, b"x" * (MAX_DATA_CHUNK_BYTES + 1))

    with pytest.raises(ProtocolError):
        decode_data_frame(b"\x01\x00\x00")
    with pytest.raises(ProtocolError):
        decode_data_frame(struct.pack("!BBI", 0x99, 0, 1))
    with pytest.raises(ProtocolError):
        decode_data_frame(struct.pack("!BBI", DATA_KIND_REQ_BODY, 0x02, 1))
    with pytest.raises(ProtocolError):
        decode_data_frame(struct.pack("!BBI", DATA_KIND_REQ_BODY, 0, 0))
    with pytest.raises(ProtocolError):
        decode_data_frame(struct.pack("!BBI", DATA_KIND_RES_BODY, 0, 1) + b"z" * (MAX_DATA_CHUNK_BYTES + 1))


@pytest.mark.parametrize("slug", ["a", "0", "alice-mac", "dev-01", "a" * 63])
def test_validate_slug_accepts_valid_labels(slug: str):
    assert validate_slug(slug) == slug
    assert is_valid_slug(slug) is True


@pytest.mark.parametrize(
    "slug",
    [
        "",
        "-abc",
        "abc-",
        "Alice",
        "alice_mac",
        "alice.mac",
        "a" * 64,
        "has space",
        *sorted(RESERVED_SLUGS),
    ],
)
def test_validate_slug_rejects_invalid_and_reserved(slug: str):
    assert is_valid_slug(slug) is False
    with pytest.raises(ValueError):
        validate_slug(slug)


def test_hop_by_hop_and_trusted_forwarded_header_sanitization():
    incoming = [
        ("Host", "alice-mac.example.test"),
        ("Connection", "keep-alive, X-Secret-Hop"),
        ("Keep-Alive", "timeout=5"),
        ("X-Secret-Hop", "drop-me"),
        ("Transfer-Encoding", "chunked"),
        ("Upgrade", "h2c"),
        ("X-Forwarded-For", "1.2.3.4"),
        ("X-Forwarded-Proto", "http"),
        ("X-Forwarded-Host", "evil.example"),
        ("Forwarded", "proto=http;for=1.2.3.4"),
        ("X-Real-IP", "1.2.3.4"),
        ("CF-Connecting-IP", "1.2.3.4"),
        ("Via", "1.1 fake"),
        ("Authorization", "Bearer looper_dev_abc"),
        ("X-Custom", "keep-me"),
    ]
    cleaned = sanitize_request_headers(
        incoming,
        forwarded_proto="https",
        forwarded_for="198.51.100.7",
        forwarded_host="alice-mac.example.test",
    )
    names = [k.lower() for k, _ in cleaned]
    assert "host" not in names
    assert "connection" not in names
    assert "x-secret-hop" not in names
    assert "transfer-encoding" not in names
    assert "forwarded" not in names
    assert "x-real-ip" not in names
    assert "cf-connecting-ip" not in names
    assert "via" not in names
    assert ("Authorization", "Bearer looper_dev_abc") in cleaned
    assert ("X-Custom", "keep-me") in cleaned
    assert ("x-forwarded-proto", "https") in cleaned
    assert ("x-forwarded-for", "198.51.100.7") in cleaned
    assert ("x-forwarded-host", "alice-mac.example.test") in cleaned

    res = sanitize_response_headers([
        (b"Content-Type", b"text/event-stream"),
        (b"Transfer-Encoding", b"chunked"),
        (b"Connection", b"close, X-Hop"),
        (b"X-Hop", b"gone"),
        (b"Cache-Control", b"no-cache"),
    ])
    assert res == [("Content-Type", "text/event-stream"), ("Cache-Control", "no-cache")]
    assert strip_hop_by_hop_headers([("TE", "trailers"), ("Accept", "*/*")]) == [("Accept", "*/*")]


def test_token_generation_and_constant_time_hash_verification():
    rly = generate_relay_token()
    join = generate_join_secret()
    assert rly.startswith(RELAY_TOKEN_PREFIX) and len(rly) > len(RELAY_TOKEN_PREFIX) + 30
    assert join.startswith(JOIN_SECRET_PREFIX) and len(join) > len(JOIN_SECRET_PREFIX) + 30

    digest = hash_secret(rly)
    assert digest.startswith("sha256:") and len(digest) == 7 + 64
    assert verify_secret_hash(rly, digest) is True
    assert verify_secret_hash(rly, digest.upper()) is True
    assert verify_secret_hash(rly + "x", digest) is False
    assert verify_secret_hash("", digest) is False
    assert verify_secret_hash(rly, "md5:1234") is False


def test_volume_state_lifecycle_and_permissions(tmp_path: Path):
    data_dir = tmp_path / "relay-data"
    store = RelayStateStore.open_volume(data_dir)
    assert store.mode == "volume"
    assert store.read_only is False

    # Initial join secret is returned exactly once and never persisted in plaintext.
    join_secret = store.consume_initial_join_secret()
    assert join_secret is not None and join_secret.startswith(JOIN_SECRET_PREFIX)
    assert store.consume_initial_join_secret() is None

    state_file = data_dir / "relay-state.json"
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    raw_text = state_file.read_text(encoding="utf-8")
    assert join_secret not in raw_text
    assert json.loads(raw_text)["join_secret_sha256"] == hash_secret(join_secret)

    # Re-opening existing volume state does not regenerate or reveal join_secret.
    reopened = RelayStateStore.open_volume(data_dir)
    assert reopened.consume_initial_join_secret() is None
    assert reopened.verify_join_secret(join_secret) is True

    # Enroll succeeds once, then rejects collision and wrong secret.
    rec, token = store.enroll("alice-mac", join_secret)
    assert rec.slug == "alice-mac" and rec.enabled is True
    assert token.startswith(RELAY_TOKEN_PREFIX)
    assert token not in state_file.read_text(encoding="utf-8")
    assert store.authenticate_tunnel("alice-mac", token) is True
    assert store.authenticate_tunnel("alice-mac", token + "bad") is False

    with pytest.raises(SlugTakenError):
        store.enroll("alice-mac", join_secret)
    with pytest.raises(InvalidJoinSecretError):
        store.enroll("bob-mac", "looper_join_wrong_secret_1234")

    # TLS allow checks control_host and enabled slugs only.
    assert store.is_tls_allowed("relay.example.test", domain="example.test", control_host="relay.example.test") is True
    assert store.is_tls_allowed("alice-mac.example.test", domain="example.test", control_host="relay.example.test") is True
    assert store.is_tls_allowed("unknown.example.test", domain="example.test", control_host="relay.example.test") is False
    assert store.is_tls_allowed("a.b.example.test", domain="example.test", control_host="relay.example.test") is False

    # Rotate join secret invalidates old join_secret without breaking alice-mac's tunnel token.
    new_join = store.rotate_join_secret()
    assert new_join != join_secret
    assert store.verify_join_secret(join_secret) is False
    assert store.verify_join_secret(new_join) is True
    assert store.authenticate_tunnel("alice-mac", token) is True

    # Revoke disables auth and TLS allow, and keeps slug occupied against re-squatting.
    revoked = store.revoke("alice-mac")
    assert revoked.enabled is False
    assert store.authenticate_tunnel("alice-mac", token) is False
    assert store.is_tls_allowed("alice-mac.example.test", domain="example.test", control_host="relay.example.test") is False
    with pytest.raises(SlugTakenError):
        store.enroll("alice-mac", new_join)
    with pytest.raises(SlugNotFoundError):
        store.revoke("missing-slug")


def test_volume_state_respects_custom_env_join_secret(tmp_path: Path):
    custom = "looper_join_custom_secret_0123456789"
    store = RelayStateStore.open_volume(tmp_path / "env-data", initial_join_secret_env=custom)
    assert store.consume_initial_join_secret() == custom
    assert store.verify_join_secret(custom) is True


def test_static_yaml_state_readonly_and_safe_reload(tmp_path: Path):
    token_a = generate_relay_token()
    token_b = generate_relay_token()
    cfg_path = tmp_path / "relay.yaml"
    cfg_path.write_text(
        f"""
domain: example.test
control_host: relay.example.test
listen: 127.0.0.1:8080
tunnels:
  alice-mac:
    token_sha256: "{hash_secret(token_a)}"
    enabled: true
""",
        encoding="utf-8",
    )
    store = RelayStateStore.open_static_yaml(cfg_path)
    assert store.mode == "static"
    assert store.read_only is True
    assert store.authenticate_tunnel("alice-mac", token_a) is True
    assert store.is_tls_allowed("alice-mac.example.test", domain="example.test", control_host="relay.example.test") is True

    with pytest.raises(ReadOnlyStateError):
        store.enroll("bob-mac", "looper_join_any_secret_value_1234")
    with pytest.raises(ReadOnlyStateError):
        store.revoke("alice-mac")
    with pytest.raises(ReadOnlyStateError):
        store.rotate_join_secret()

    # Invalid YAML on reload raises RelayStateError and preserves last good state.
    cfg_path.write_text("tunnels: [invalid\n", encoding="utf-8")
    with pytest.raises(RelayStateError):
        store.reload()
    assert store.authenticate_tunnel("alice-mac", token_a) is True

    # Valid reload disables alice-mac and adds bob-mac.
    cfg_path.write_text(
        f"""
domain: example.test
tunnels:
  alice-mac:
    token_sha256: "{hash_secret(token_a)}"
    enabled: false
  bob-mac:
    token_sha256: "{hash_secret(token_b)}"
    enabled: true
""",
        encoding="utf-8",
    )
    assert store.reload() is True
    assert store.authenticate_tunnel("alice-mac", token_a) is False
    assert store.authenticate_tunnel("bob-mac", token_b) is True


def test_server_config_forbids_insecure_http_on_non_loopback():
    cfg = RelayServerConfig(domain="example.test", listen_host="127.0.0.1", allow_insecure_http=True)
    assert cfg.allow_insecure_http is True

    for host in ("0.0.0.0", "192.168.1.10", "::"):
        with pytest.raises(ValueError, match="loopback"):
            RelayServerConfig(domain="example.test", listen_host=host, allow_insecure_http=True)


def test_cli_relay_admin_subcommands(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    # token-create
    assert cli.main(["relay", "token-create", "--slug", "alice-mac", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["slug"] == "alice-mac"
    assert out["token"].startswith(RELAY_TOKEN_PREFIX)
    assert verify_secret_hash(out["token"], out["token_sha256"])

    # Prepare volume state and enroll a tunnel
    data_dir = tmp_path / "data"
    store = RelayStateStore.open_volume(data_dir)
    join_secret = store.consume_initial_join_secret()
    assert join_secret is not None
    store.enroll("alice-mac", join_secret)

    # list
    assert cli.main(["relay", "list", "--data-dir", str(data_dir), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["mode"] == "volume"
    assert [t["slug"] for t in listed["tunnels"]] == ["alice-mac"]
    assert listed["tunnels"][0]["enabled"] is True

    # join-command (without --rotate uses placeholder; with --rotate mints a fresh secret)
    assert cli.main(["relay", "join-command", "--data-dir", str(data_dir), "--domain", "example.test", "--json"]) == 0
    jc = json.loads(capsys.readouterr().out)
    assert jc["secret_source"] == "placeholder"
    assert "wss://relay.example.test/v1/tunnel" in jc["join_command"]

    assert (
        cli.main([
            "relay",
            "join-command",
            "--data-dir",
            str(data_dir),
            "--domain",
            "example.test",
            "--slug",
            "bob-mac",
            "--rotate",
            "--json",
        ])
        == 0
    )
    jc_rot = json.loads(capsys.readouterr().out)
    assert jc_rot["secret_source"] == "rotated"
    assert JOIN_SECRET_PREFIX in jc_rot["join_command"]

    # rotate-join-secret
    assert cli.main(["relay", "rotate-join-secret", "--data-dir", str(data_dir), "--domain", "example.test", "--json"]) == 0
    rot = json.loads(capsys.readouterr().out)
    assert rot["join_secret"].startswith(JOIN_SECRET_PREFIX)

    # revoke
    assert cli.main(["relay", "revoke", "--slug", "alice-mac", "--data-dir", str(data_dir), "--json"]) == 0
    rev = json.loads(capsys.readouterr().out)
    assert rev["tunnel"]["enabled"] is False

    # serve rejects --allow-insecure-http on non-loopback
    assert (
        cli.main([
            "relay",
            "serve",
            "--domain",
            "example.test",
            "--listen",
            "0.0.0.0:8080",
            "--data-dir",
            str(data_dir),
            "--allow-insecure-http",
        ])
        == 2
    )
    assert "loopback" in capsys.readouterr().err


def test_http_envelope_codecs_and_path_normalization() -> None:
    from looper.relay.client import _build_enroll_url, normalize_relay_transport
    from looper.relay.protocol import (
        DATA_KIND_RES_BODY,
        HEADER_DEVICE_TOKEN,
        HEADER_RELAY_GENERATION,
        HEADER_RELAY_TOKEN,
        decode_http_envelope,
        encode_http_control_envelope,
        encode_http_data_envelope,
        make_res_head,
        normalize_base_path,
        normalize_endpoint_path,
        sanitize_request_headers,
    )

    ctrl = make_res_head(stream_id=7, status=200, headers=[("content-type", "text/event-stream")])
    encoded_ctrl = encode_http_control_envelope(ctrl)
    kind, decoded_ctrl = decode_http_envelope(encoded_ctrl)
    assert kind == "control"
    assert decoded_ctrl["type"] == "res_head"
    assert decoded_ctrl["stream_id"] == 7

    raw_bytes = b"\x00\x01binary-chunk\xff"
    encoded_data = encode_http_data_envelope(DATA_KIND_RES_BODY, 7, raw_bytes, eos=True)
    dkind, df = decode_http_envelope(encoded_data)
    assert dkind == "data"
    assert df.kind == DATA_KIND_RES_BODY
    assert df.stream_id == 7
    assert df.eos is True
    assert df.payload == raw_bytes

    with pytest.raises(ProtocolError):
        decode_http_envelope('{"f":"b","k":2,"s":1,"e":false,"p":"not-valid-base64!!!"}')

    assert normalize_base_path(None) == ""
    assert normalize_base_path("/") == ""
    assert normalize_base_path("/_apps/looper-relay/") == "/_apps/looper-relay"
    for bad in ("relative/path", "/a//b", "/a/../b", "/a?b=1", "/a#frag"):
        with pytest.raises(ValueError):
            normalize_base_path(bad)
    assert normalize_endpoint_path(None, default="/custom/v1/tunnel") == "/custom/v1/tunnel"
    assert normalize_endpoint_path("/my/tunnel/", default="/v1/tunnel") == "/my/tunnel"

    # _build_enroll_url preserves custom path prefixes
    assert _build_enroll_url("wss://gateway.example.test/_apps/relay/v1/tunnel") == "https://gateway.example.test/_apps/relay/v1/enroll"
    assert _build_enroll_url("https://gateway.example.test/_apps/relay") == "https://gateway.example.test/_apps/relay/v1/enroll"
    assert _build_enroll_url("https://gateway.example.test/_apps/relay/custom/tunnel") == "https://gateway.example.test/_apps/relay/custom/enroll"
    assert _build_enroll_url("https://gateway.example.test") == "https://gateway.example.test/v1/enroll"

    assert normalize_relay_transport("auto") == "auto"
    assert normalize_relay_transport("wss") == "ws"
    assert normalize_relay_transport("https") == "https"
    assert normalize_relay_transport("http") == "https"
    with pytest.raises(ValueError):
        normalize_relay_transport("quic")

    # sanitize_request_headers strips relay-internal headers while preserving X-Looper-Device-Token
    cleaned = dict(
        (k.lower(), v)
        for k, v in sanitize_request_headers(
            [
                (HEADER_RELAY_TOKEN, "looper_rly_secret"),
                (HEADER_RELAY_GENERATION, "3"),
                (HEADER_DEVICE_TOKEN, "looper_dev_abc"),
                ("Authorization", "Bearer gw_token"),
            ],
            forwarded_proto="https",
            forwarded_for="203.0.113.9",
            forwarded_host="gateway.example.test",
        )
    )
    assert HEADER_RELAY_TOKEN not in cleaned
    assert HEADER_RELAY_GENERATION not in cleaned
    assert cleaned[HEADER_DEVICE_TOKEN] == "looper_dev_abc"
    assert cleaned["authorization"] == "Bearer gw_token"
