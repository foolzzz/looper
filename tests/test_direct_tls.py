"""Unit and real-TLS handshake tests for mobile_auth private LAN gate, direct_tls and Bonjour."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import os
import ssl
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from looper.agents import bonjour, direct_tls, mobile_auth
from looper.agents.http_server import AgentHTTPServer
from looper.db import mobile_devices as db_mobile_devices
from tests.test_operator_auth import TOKEN, ManagerOps


@pytest.mark.parametrize(
    "host,expected",
    [
        ("10.0.0.1", True),
        ("10.255.255.254", True),
        ("172.16.0.1", True),
        ("172.31.255.254", True),
        ("192.168.0.1", True),
        ("192.168.1.50", True),
        ("100.64.0.1", True),
        ("100.127.255.254", True),
        ("fc00::1", True),
        ("fd12:3456:789a::1", True),
        ("fe80::1", True),
        ("fe80::1%en0", True),
        ("::ffff:192.168.1.50", True),
        # Excluded: loopback, public, link-local IPv4, unspecified, multicast, names
        ("127.0.0.1", False),
        ("127.1.2.3", False),
        ("::1", False),
        ("localhost", False),
        ("0.0.0.0", False),
        ("::", False),
        ("169.254.1.1", False),
        ("172.15.255.255", False),
        ("172.32.0.1", False),
        ("100.63.255.255", False),
        ("100.128.0.1", False),
        ("8.8.8.8", False),
        ("198.51.100.7", False),
        ("203.0.113.10", False),
        ("2001:db8::1", False),
        ("224.0.0.1", False),
        ("my-mac.local", False),
        ("", False),
        (None, False),
    ],
)
def test_is_private_lan_ip_matrix(host: str | None, expected: bool) -> None:
    assert mobile_auth.is_private_lan_ip(host) is expected


def test_mobile_transport_allowed_direct_tls_and_private_lan_matrix() -> None:
    # Loopback direct -> allowed
    assert mobile_auth.is_mobile_transport_allowed({}, peer_host="127.0.0.1") is True
    assert mobile_auth.is_mobile_transport_allowed({}, peer_host="::1") is True

    # Loopback proxied with https -> allowed; with http or missing -> rejected
    assert mobile_auth.is_mobile_transport_allowed(
        {"x-forwarded-proto": "https", "x-forwarded-for": "198.51.100.7"}, peer_host="127.0.0.1"
    ) is True
    assert mobile_auth.is_mobile_transport_allowed(
        {"x-forwarded-proto": "http", "x-forwarded-for": "198.51.100.7"}, peer_host="127.0.0.1"
    ) is False
    assert mobile_auth.is_mobile_transport_allowed(
        {"x-forwarded-for": "198.51.100.7"}, peer_host="127.0.0.1"
    ) is False

    # Native TLS (is_tls=True) -> allowed regardless of LAN / public / loopback peer
    assert mobile_auth.is_mobile_transport_allowed({}, peer_host="192.168.1.50", is_tls=True) is True
    assert mobile_auth.is_mobile_transport_allowed({}, peer_host="198.51.100.7", is_tls=True) is True
    assert mobile_auth.is_mobile_transport_allowed({}, peer_host="127.0.0.1", is_tls=True) is True

    # Private LAN plaintext HTTP: denied by default with private_lan_http_disabled
    assert mobile_auth.is_mobile_transport_allowed({}, peer_host="192.168.1.50") is False
    assert (
        mobile_auth.mobile_transport_rejection_reason({}, peer_host="192.168.1.50")
        == "private_lan_http_disabled"
    )

    # Private LAN plaintext HTTP: allowed ONLY when allow_private_lan_http=True and NO proxy headers
    assert mobile_auth.is_mobile_transport_allowed(
        {}, peer_host="192.168.1.50", allow_private_lan_http=True
    ) is True
    assert mobile_auth.is_mobile_transport_allowed(
        {}, peer_host="100.64.10.20", allow_private_lan_http=True
    ) is True
    assert mobile_auth.is_mobile_transport_allowed(
        {"x-forwarded-for": "198.51.100.7"}, peer_host="192.168.1.50", allow_private_lan_http=True
    ) is False
    assert mobile_auth.is_mobile_transport_allowed(
        {"x-forwarded-proto": "https"}, peer_host="192.168.1.50", allow_private_lan_http=True
    ) is False

    # Public plaintext HTTP: ALWAYS denied even when allow_private_lan_http=True
    assert mobile_auth.is_mobile_transport_allowed(
        {}, peer_host="198.51.100.7", allow_private_lan_http=True
    ) is False
    assert (
        mobile_auth.mobile_transport_rejection_reason(
            {}, peer_host="198.51.100.7", allow_private_lan_http=True
        )
        == "public_plaintext_denied"
    )


def test_self_signed_cert_generation_permissions_sans_and_reuse(tmp_path: Path) -> None:
    cert_path, key_path = direct_tls.ensure_self_signed_cert(
        tmp_path, extra_ips=["192.168.88.10"], extra_dns=["studio.local"]
    )
    assert cert_path == tmp_path / "tls" / "cert.pem"
    assert key_path == tmp_path / "tls" / "key.pem"
    assert stat.S_IMODE(os.stat(key_path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(cert_path).st_mode) == 0o600

    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    pub = cert.public_key()
    assert isinstance(pub, ec.EllipticCurvePublicKey)
    assert isinstance(pub.curve, ec.SECP256R1)

    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    dns_names = set(san.get_values_for_type(x509.DNSName))
    ip_addrs = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
    assert "localhost" in dns_names
    assert "studio.local" in dns_names
    assert "127.0.0.1" in ip_addrs
    assert "::1" in ip_addrs
    assert "192.168.88.10" in ip_addrs

    fp = direct_tls.cert_sha256_fingerprint(cert_path)
    expected_fp = hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest().lower()
    assert len(fp) == 64
    assert fp == expected_fp
    assert fp == fp.lower()

    # Second call reuses the exact same certificate (fingerprint unchanged).
    cert_path_2, key_path_2 = direct_tls.ensure_self_signed_cert(tmp_path)
    assert (cert_path_2, key_path_2) == (cert_path, key_path)
    assert direct_tls.cert_sha256_fingerprint(cert_path_2) == fp


def test_self_signed_cert_regenerates_when_expired(tmp_path: Path) -> None:
    tls_dir = tmp_path / "tls"
    tls_dir.mkdir(mode=0o700)
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    expired = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "old.local")]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "old.local")]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=30))
        .not_valid_after(now - dt.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    cert_path = tls_dir / "cert.pem"
    key_path = tls_dir / "key.pem"
    cert_path.write_bytes(expired.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    old_fp = direct_tls.cert_sha256_fingerprint(cert_path)

    new_cert, _ = direct_tls.ensure_self_signed_cert(tmp_path)
    assert direct_tls.cert_sha256_fingerprint(new_cert) != old_fp


def test_self_signed_cert_regenerates_when_lan_subnet_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    current_ips = ["192.168.1.50"]
    monkeypatch.setattr(direct_tls, "discover_lan_ipv4_addresses", lambda: list(current_ips))

    cert_path, _ = direct_tls.ensure_self_signed_cert(tmp_path)
    fp_old = direct_tls.cert_sha256_fingerprint(cert_path)

    # Same subnet -> reused.
    cert_path_same, _ = direct_tls.ensure_self_signed_cert(tmp_path)
    assert direct_tls.cert_sha256_fingerprint(cert_path_same) == fp_old

    # Host moves to a new Wi-Fi subnet -> SAN missing new IP -> cert regenerates automatically.
    current_ips[:] = ["192.168.99.42"]
    cert_path_new, _ = direct_tls.ensure_self_signed_cert(tmp_path)
    fp_new = direct_tls.cert_sha256_fingerprint(cert_path_new)
    assert fp_new != fp_old

    cert = x509.load_pem_x509_certificate(cert_path_new.read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    ip_addrs = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
    assert "192.168.99.42" in ip_addrs


def test_discover_lan_ipv4_prefers_physical_en0_over_vpn_utun_and_probes_public_route_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ifconfig_out = """\
lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
awdl0: flags=8843<UP,BROADCAST,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 192.168.250.1 netmask 0xffffff00
utun4: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1380
\tinet 10.200.5.10 --> 10.200.5.1 netmask 0xffff0000
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 192.168.1.238 netmask 0xffffff00 broadcast 192.168.1.255
"""
    parsed = direct_tls._parse_ifconfig_ipv4(ifconfig_out)
    assert parsed == [
        ("awdl0", "192.168.250.1"),
        ("utun4", "10.200.5.10"),
        ("en0", "192.168.1.238"),
    ]

    probe_order: list[tuple[str, int]] = []

    class FakeSocket:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self._ip = "10.200.5.10"

        def connect(self, target: tuple[str, int]) -> None:
            probe_order.append(target)
            if target[0] == "192.0.2.1":
                self._ip = "10.200.5.10"  # VPN default route
            elif target[0] == "10.255.255.255":
                self._ip = "10.200.5.10"
            else:
                raise OSError("unreachable")

        def getsockname(self) -> tuple[str, int]:
            return (self._ip, 0)

        def close(self) -> None:
            pass

    monkeypatch.setattr(direct_tls, "_discover_interface_ipv4s", lambda: parsed)
    monkeypatch.setattr(direct_tls.socket, "socket", lambda *a, **k: FakeSocket(*a, **k))
    monkeypatch.setattr(direct_tls.socket, "getaddrinfo", lambda *a, **k: [])

    ips = direct_tls.discover_lan_ipv4_addresses()
    # Physical en0 MUST rank first ahead of utun4 VPN 10.200.x.x, and awdl0 is excluded.
    assert ips == ["192.168.1.238", "10.200.5.10"]
    assert probe_order[0] == ("192.0.2.1", 80)
    assert probe_order[1] == ("10.255.255.255", 1)

    # Linux `ip -4 -o addr show up` parser also extracts physical eth/wlan interfaces cleanly.
    ip_out = "2: eth0    inet 192.168.10.20/24 brd 192.168.10.255 scope global eth0\n3: tun0    inet 10.8.0.2/24 scope global tun0\n"
    assert direct_tls._parse_ip_addr_ipv4(ip_out) == [("eth0", "192.168.10.20"), ("tun0", "10.8.0.2")]


def test_prepare_tls_flag_validation(tmp_path: Path) -> None:
    assert direct_tls.prepare_tls(runtime_root=tmp_path).mode == "off"

    with pytest.raises(direct_tls.DirectTLSError, match="together"):
        direct_tls.prepare_tls(runtime_root=tmp_path, tls_cert=tmp_path / "cert.pem")
    with pytest.raises(direct_tls.DirectTLSError, match="together"):
        direct_tls.prepare_tls(runtime_root=tmp_path, tls_key=tmp_path / "key.pem")
    with pytest.raises(direct_tls.DirectTLSError, match="cannot be combined"):
        direct_tls.prepare_tls(
            runtime_root=tmp_path,
            tls_cert=tmp_path / "cert.pem",
            tls_key=tmp_path / "key.pem",
            tls_self_signed=True,
        )


def test_real_tls_handshake_fingerprint_and_device_auth(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    device_token = "looper_dev_" + "d" * 40
    fake_device = {"device_id": "dev-tls123456789", "scope": "full", "name": "iPhone"}

    async def fake_lookup(token: str, *, ip_hint: str = "", pool: Any = None) -> tuple[dict[str, Any] | None, str | None]:
        if token == device_token:
            return fake_device, None
        return None, "invalid"

    monkeypatch.setattr(db_mobile_devices, "lookup_device_token", fake_lookup)

    async def scenario() -> None:
        (tmp_path / "index.html").write_text("<html>dashboard</html>", encoding="utf-8")
        tls_cfg = direct_tls.prepare_tls(runtime_root=tmp_path, tls_self_signed=True)
        assert tls_cfg.mode == "self_signed"
        assert tls_cfg.cert_sha256 is not None and len(tls_cfg.cert_sha256) == 64
        assert tls_cfg.ssl_context is not None

        server = AgentHTTPServer(
            host="127.0.0.1",
            port=0,
            operator_token=TOKEN,
            static_dir=tmp_path,
            runtime_root=tmp_path,
            web_adapter=SimpleNamespace(),
            task_router=SimpleNamespace(),
            supervisor=SimpleNamespace(),
            manager_ops=ManagerOps(),
            tls_config=tls_cfg,
        )
        await server.start()
        try:
            client_ctx = ssl.create_default_context(cafile=str(tls_cfg.cert_path))
            reader, writer = await asyncio.open_connection("127.0.0.1", server._port, ssl=client_ctx)
            try:
                ssl_obj = writer.get_extra_info("ssl_object")
                assert ssl_obj is not None
                der = ssl_obj.getpeercert(binary_form=True)
                assert der is not None
                assert hashlib.sha256(der).hexdigest().lower() == tls_cfg.cert_sha256

                req = (
                    f"GET /api/v1/whoami HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{server._port}\r\n"
                    f"Authorization: Bearer {device_token}\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("utf-8")
                writer.write(req)
                await writer.drain()
                async with asyncio.timeout(5.0):
                    raw = await reader.read()
                head, _, body = raw.decode("utf-8").partition("\r\n\r\n")
                assert "200 OK" in head
                payload = json.loads(body)
                assert payload["status"] == "ok"
                assert payload["result"]["principal"] == "operator"
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_bonjour_command_building_and_silent_degradation() -> None:
    fp = "a1b2c3d4e5f60718" + "0" * 48
    mac = bonjour.build_advertise_command(
        service_name="Alice Mac",
        port=8767,
        scheme="https",
        version="2.15.80",
        host="alice-mac.local.local",
        cert_sha256=fp,
        platform="darwin",
        which=lambda name: "/usr/bin/dns-sd" if name == "dns-sd" else None,
    )
    assert mac == (
        "dns-sd",
        [
            "/usr/bin/dns-sd",
            "-R",
            "Alice Mac",
            "_looper._tcp",
            "local",
            "8767",
            "scheme=https",
            "version=2.15.80",
            "port=8767",
            "host=alice-mac.local",
            f"fp={fp}",
        ],
    )
    # Full 64-char hex fingerprint and never ".local.local".
    assert len(fp) == 64
    assert "host=alice-mac.local.local" not in mac[1]

    linux = bonjour.build_advertise_command(
        service_name="Linux Box",
        port=8767,
        scheme="http",
        version="2.15.80",
        host="linux-box",
        cert_sha256=None,
        platform="linux",
        which=lambda name: "/usr/bin/avahi-publish-service" if name == "avahi-publish-service" else None,
    )
    assert linux == (
        "avahi-publish-service",
        [
            "/usr/bin/avahi-publish-service",
            "Linux Box",
            "_looper._tcp",
            "8767",
            "scheme=http",
            "version=2.15.80",
            "port=8767",
            "host=linux-box.local",
        ],
    )

    # Missing tool degrades silently without raising.
    async def check_missing() -> None:
        broadcaster = bonjour.BonjourBroadcaster(platform="linux", which=lambda _name: None)
        started = await broadcaster.start(service_name="Test", port=8767, scheme="https", cert_sha256=fp)
        assert started is False
        assert broadcaster.active is False
        await broadcaster.stop()

    asyncio.run(check_missing())


def test_server_address_tls_flag_and_service_https_probe(tmp_path: Path) -> None:
    from looper.agents import server_address, service

    # Plain HTTP omits "tls" in server-address.json while read_with_tls returns False.
    http_root = tmp_path / "http-root"
    http_root.mkdir()
    pub_http = server_address.Publication(http_root, "127.0.0.1", 18767)
    try:
        raw_http = json.loads((http_root / server_address.FILE).read_text(encoding="utf-8"))
        assert raw_http == {"host": "127.0.0.1", "port": 18767}
        assert server_address.read(http_root) == ("127.0.0.1", 18767)
        assert server_address.read_with_tls(http_root) == ("127.0.0.1", 18767, False)
        assert service._server_tls(http_root) is False
    finally:
        pub_http.close()

    # build_spec includes --tls-self-signed when enabled.
    fake_host = service.Host(
        system="Darwin",
        home=tmp_path,
        uid=501,
        environ={"PATH": "/usr/bin:/bin"},
        executable="/usr/bin/python3",
        cwd=tmp_path,
        run=lambda *_a, **_k: None,  # type: ignore[arg-type,return-value]
    )
    spec_tls = service.build_spec(
        fake_host,
        label="com.looper.test",
        port=None,
        runtime_root=tmp_path,
        config=tmp_path / "ops" / "server.toml",
        tls_self_signed=True,
    )
    assert "--tls-self-signed" in spec_tls.argv

    # Real self-signed TLS AgentHTTPServer writes "tls": true in server-address.json and
    # service._get_status probes it over https:// with loopback TLS context.
    tls_root = tmp_path / "tls-root"
    tls_root.mkdir()
    (tls_root / "index.html").write_text("<html>dashboard</html>", encoding="utf-8")

    async def scenario() -> None:
        tls_cfg = direct_tls.prepare_tls(runtime_root=tls_root, tls_self_signed=True)
        server = AgentHTTPServer(
            host="127.0.0.1",
            port=0,
            operator_token=TOKEN,
            static_dir=tls_root,
            runtime_root=tls_root,
            web_adapter=SimpleNamespace(),
            task_router=SimpleNamespace(),
            supervisor=SimpleNamespace(),
            manager_ops=ManagerOps(),
            tls_config=tls_cfg,
        )
        await server.start()
        try:
            raw_tls = json.loads((tls_root / server_address.FILE).read_text(encoding="utf-8"))
            assert raw_tls == {"host": "127.0.0.1", "port": server._port, "tls": True}
            assert server_address.read_with_tls(tls_root) == ("127.0.0.1", server._port, True)
            assert service._server_tls(tls_root) is True

            # Probing over plain http:// fails, whereas probing with tls=True reaches the HTTPS listener!
            assert await asyncio.to_thread(service._get_status, server._port, TOKEN, "127.0.0.1", tls=False) is None
            whoami = await asyncio.to_thread(
                service._get_whoami, server._port, TOKEN, address="127.0.0.1", tls=True, runtime_root=tls_root
            )
            assert whoami["principal"] == "operator"
        finally:
            await server.stop()

    asyncio.run(scenario())
