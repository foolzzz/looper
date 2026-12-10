import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import gzip
import json
import os
import socket
import ssl
import subprocess

import httpx
import pytest

from looper.agents.llmrec import ROUTES_DIR, RouteFile
from looper.agents.llmrec.proxy import Proxy, _upstream_proxy
from tests.fake_model_api import FakeModelAPI, ResponseScript
from looper.agents.agent_settings import AgentType


class Sink:
    def __init__(self, accept=True):
        self.items = []
        self.accept = accept

    def offer(self, capture):
        self.items.append(capture)
        return self.accept


async def captured(sink, count=1):
    async with asyncio.timeout(3):
        while len(sink.items) < count:
            await asyncio.sleep(0.01)
    return sink.items[-1]


def route(root, upstream, record_id=17):
    value = RouteFile(id='a' * 22, upstream=upstream, agent_id='worker-test',
                      created_at=datetime.now(timezone.utc).isoformat(), record_id=record_id)
    value.write(root / ROUTES_DIR / f'{value.id}.json')
    return value


def events():
    return [{'type': 'message_start', 'message': {'id': 'msg', 'content': [], 'usage': {'input_tokens': 7}}},
            {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}, 'usage': {'output_tokens': 3}},
            {'type': 'message_stop'}]


def test_shutdown_closes_an_open_keepalive_connection(tmp_path):
    async def check():
        proxy = Proxy(tmp_path, sink=Sink())
        await proxy.start()
        assert proxy.port != 8767
        reader, writer = await asyncio.open_connection('127.0.0.1', proxy.port)
        try:
            writer.write(b'GET /llmrec/health HTTP/1.1\r\nHost: localhost\r\n\r\n')
            await writer.drain()
            headers = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 1)
            assert headers.startswith(b'HTTP/1.1 200')
            fields = dict(line.split(b':', 1) for line in headers.lower().split(b'\r\n')[1:] if b':' in line)
            body = await asyncio.wait_for(reader.readexactly(int(fields[b'content-length'])), 1)
            assert json.loads(body)['instance'] == proxy.instance
            handlers = list(proxy._handlers)
            assert handlers and all(not task.done() for task in handlers)
            # The client stays connected beyond the proxy's existing grace period.
            await asyncio.wait_for(proxy.close(grace_s=.05), 2)
            assert await asyncio.wait_for(reader.read(), 1) == b''
            assert not proxy._handlers and all(task.done() for task in handlers)
            assert proxy._client.is_closed
        finally:
            writer.close()
            await writer.wait_closed()
            await asyncio.wait_for(proxy.close(grace_s=0), 2)
    asyncio.run(check())


def test_shutdown_aborts_a_connection_whose_peer_never_reads(tmp_path, monkeypatch, caplog):
    async def check():
        proxy = Proxy(tmp_path, sink=Sink())
        await proxy.start()
        assert proxy.port != 8767
        blocked = asyncio.Event()
        writers = []

        async def flood(connection, reader, writer, request, body, stamped):
            writers.append(writer)
            writer.get_extra_info('socket').setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            while True:
                writer.write(b'x' * (1024 * 1024))
                if writer.transport.get_write_buffer_size():
                    blocked.set()
                await writer.drain()

        monkeypatch.setattr(proxy, '_request', flood)
        peer = socket.socket()
        peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        peer.setblocking(False)
        try:
            loop = asyncio.get_running_loop()
            await loop.sock_connect(peer, ('127.0.0.1', proxy.port))
            await loop.sock_sendall(peer, b'GET /llmrec/health HTTP/1.1\r\nHost: localhost\r\n\r\n')
            await asyncio.wait_for(blocked.wait(), 2)
            handlers = list(proxy._handlers)
            assert handlers and not handlers[0].done()
            assert writers[0].transport.get_write_buffer_size() > 0
            await asyncio.wait_for(proxy.close(grace_s=.05), 2)
            assert writers[0].transport.is_closing()
            assert writers[0].transport.get_write_buffer_size() == 0
            assert not proxy._handlers and all(task.done() for task in handlers)
            assert proxy._client.is_closed
            assert 'aborting 1 connection' in caplog.text
        finally:
            for writer in writers:
                if writer.transport is not None:
                    writer.transport.abort()
            peer.close()
            await asyncio.wait_for(proxy.close(grace_s=0), 2)
    asyncio.run(check())


@pytest.fixture(scope='module')
def private_ca(tmp_path_factory):
    root = tmp_path_factory.mktemp('llmrec-ca')
    cert, ca_key = root / 'cert.pem', root / 'ca-key.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                    '-nodes', '-keyout', str(ca_key), '-out', str(cert), '-days', '1', '-subj', '/CN=Test CA',
                    '-addext', 'basicConstraints=critical,CA:TRUE', '-addext', 'keyUsage=critical,keyCertSign,cRLSign'],
                   check=True, capture_output=True, timeout=5)
    key, csr, leaf = root / 'key.pem', root / 'server.csr', root / 'server.pem'
    subprocess.run(['openssl', 'req', '-new', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                    '-nodes', '-keyout', str(key), '-out', str(csr), '-subj', '/CN=localhost'],
                   check=True, capture_output=True, timeout=5)
    extensions = root / 'server.ext'
    extensions.write_text('subjectAltName=IP:127.0.0.1,DNS:model.example.invalid\nbasicConstraints=critical,CA:FALSE\n'
                          'keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n'
                          'authorityKeyIdentifier=keyid,issuer\n')
    subprocess.run(['openssl', 'x509', '-req', '-in', str(csr), '-CA', str(cert), '-CAkey', str(ca_key),
                    '-set_serial', '2', '-out', str(leaf), '-days', '1', '-extfile', str(extensions)],
                   check=True, capture_output=True, timeout=5)
    directory = root / 'certs'
    directory.mkdir()
    digest = subprocess.run(['openssl', 'x509', '-in', str(cert), '-hash', '-noout'],
                            check=True, capture_output=True, text=True, timeout=5).stdout.strip()
    (directory / f'{digest}.0').write_bytes(cert.read_bytes())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(leaf, key)
    return cert, directory, context


def test_custom_ca_supplements_public_trust(private_ca, monkeypatch):
    import certifi
    from looper.agents.llmrec import proxy as module
    from looper.agents.llmrec.proxy import _tls_context

    monkeypatch.setattr(module, 'truststore', None)
    cert, _, _ = private_ca
    default = ssl.create_default_context(cafile=certifi.where())
    custom = _tls_context({'NODE_EXTRA_CA_CERTS': str(cert)})
    assert set(default.get_ca_certs(binary_form=True)) < set(custom.get_ca_certs(binary_form=True))
    assert custom.verify_mode == ssl.CERT_REQUIRED
    assert custom.check_hostname


def test_tls_context_uses_system_trust_and_route_certificates(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock, call
    from looper.agents.llmrec import proxy as module

    factory = Mock()
    monkeypatch.setattr(module, 'truststore', SimpleNamespace(SSLContext=factory))
    context = module._tls_context({'SSL_CERT_FILE': 'route.pem', 'NODE_EXTRA_CA_CERTS': 'node.pem',
                                  'REQUESTS_CA_BUNDLE': 'requests.pem'})
    factory.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
    assert context is factory.return_value
    assert context.load_verify_locations.call_args_list == [
        call(cafile='node.pem'), call(cafile='requests.pem'), call(cafile='route.pem')]


def test_bodyless_probe_is_forwarded_without_recording_a_gap(tmp_path):
    async def check():
        received = []
        async def upstream(reader, writer):
            try:
                head = await reader.readuntil(b'\r\n\r\n')
                received.append(head.split(b'\r\n')[0])
                if head.startswith(b'HEAD '):
                    writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                else:
                    headers = dict(line.lower().split(b':', 1) for line in head.split(b'\r\n')[1:] if b':' in line)
                    await reader.readexactly(int(headers[b'content-length']))
                    writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}')
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(upstream, '127.0.0.1', 0)
        sink = Sink()
        value = route(tmp_path, f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}')
        replace(value, model='sonnet').write(tmp_path / ROUTES_DIR / f'{value.id}.json')
        proxy = Proxy(tmp_path, sink=sink)
        await proxy.start()
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                base = f'http://127.0.0.1:{proxy.port}/r/{value.id}'
                assert (await client.head(base + '/api/hello')).status_code == 200
                assert (await client.post(base + '/v1/messages', json={'model': 'claude-sonnet-test'})).status_code == 200
            capture = await captured(sink)
            assert capture.path == '/v1/messages'
            assert capture.model == 'claude-sonnet-test'
            assert capture.record_gap is None
        finally:
            await proxy.close(grace_s=0)
            server.close()
            await server.wait_closed()
        assert received == [b'HEAD /api/hello HTTP/1.1', b'POST /v1/messages HTTP/1.1']
        assert len(sink.items) == 1
        assert proxy.stats['dropped'] == 0
    asyncio.run(asyncio.wait_for(check(), 10))


@pytest.mark.parametrize('source', ['provider', 'role'])
@pytest.mark.parametrize('variable', ['NODE_EXTRA_CA_CERTS', 'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE',
                                    'SSL_CERT_FILE', 'SSL_CERT_DIR'])
@pytest.mark.parametrize('network', ['direct', 'http-proxy', 'https-proxy'])
def test_recording_preserves_launch_tls_trust(tmp_path, monkeypatch, private_ca, source, variable, network):
    from looper.agents.agent_settings import AgentSettings, Launch
    from looper.agents.llmrec.control import ProxyControl
    from looper.agents.profile_registry import builtin_resolved_profile

    cert, directory, context = private_ca
    monkeypatch.setattr(os, 'environ', {})

    class TLSModelAPI(FakeModelAPI):
        async def __aenter__(self):
            self._server = await asyncio.start_server(self._handle, '127.0.0.1', 0, ssl=context)
            self.base_url = f'https://127.0.0.1:{self._server.sockets[0].getsockname()[1]}'
            return self

    async def check():
        tunnels = set()
        connected = []
        async with TLSModelAPI([ResponseScript(events=events()) for _ in range(3)]) as upstream:
            async def tunnel(reader, writer):
                task = asyncio.current_task()
                tunnels.add(task)
                remote = None
                pumps = []
                try:
                    head = await reader.readuntil(b'\r\n\r\n')
                    connected.append(head.split(b'\r\n')[0])
                    remote_reader, remote = await asyncio.open_connection(
                        '127.0.0.1', upstream._server.sockets[0].getsockname()[1])
                    writer.write(b'HTTP/1.1 200 Connection established\r\n\r\n')
                    await writer.drain()
                    async def pump(source, target):
                        while data := await source.read(65536):
                            target.write(data)
                            await target.drain()
                    pumps = [asyncio.create_task(pump(reader, remote)),
                             asyncio.create_task(pump(remote_reader, writer))]
                    await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for pump_task in pumps:
                        pump_task.cancel()
                    await asyncio.gather(*pumps, return_exceptions=True)
                    for stream in (remote, writer):
                        if stream:
                            stream.close()
                            await stream.wait_closed()
                    tunnels.discard(task)

            server = await asyncio.start_server(tunnel, '127.0.0.1', 0,
                                                ssl=context if network == 'https-proxy' else None)
            sink = Sink()
            proxy = Proxy(tmp_path, sink=sink, connect_s=1)
            await proxy.start()
            try:
                # Positive and negative controls exercise a real TLS handshake.
                async with httpx.AsyncClient(trust_env=False) as client:
                    with pytest.raises(httpx.ConnectError, match='CERTIFICATE_VERIFY_FAILED'):
                        await client.post(upstream.base_url + '/v1/messages', json={})
                async with httpx.AsyncClient(verify=ssl.create_default_context(cafile=str(cert)), trust_env=False) as client:
                    assert (await client.post(upstream.base_url + '/v1/messages',
                                             headers={'authorization': 'Bearer test-key'}, json={})).status_code == 200

                control = ProxyControl(tmp_path, '', enabled=True, include_oauth=True)
                async def healthy(**kwargs):
                    return proxy.stats
                monkeypatch.setattr(control, '_health', healthy)
                monkeypatch.setattr(control, '_state', lambda: {'port': proxy.port})
                profile = builtin_resolved_profile()
                target = upstream.base_url if network == 'direct' else upstream.base_url.replace(
                    '127.0.0.1', 'model.example.invalid')
                monkeypatch.setattr(type(Launch(role=AgentType.TASK_MANAGER, use_id="task_manager").runtime), 'llmrec_upstream', lambda self, launch: target)
                network_env = {} if network == 'direct' else {
                    'HTTPS_PROXY': f'{network.split("-")[0]}://127.0.0.1:{server.sockets[0].getsockname()[1]}'}
                launch_env = tuple({**network_env, variable: str(directory if variable == 'SSL_CERT_DIR' else cert)}.items())
                trusted_profile = profile
                if source == 'provider':
                    resolved = profile.resolved_model
                    trusted_profile = replace(profile, resolved_model=replace(
                        resolved, provider=replace(resolved.provider, env=launch_env)))
                launch = Launch(AgentSettings(profile=trusted_profile, env=launch_env if source == 'role' else ()), role=AgentType.TASK_MANAGER, use_id="task_manager")
                trusted = await control.attach(launch, agent_id='worker-test', task_id=None)
                untrusted = await control.attach(Launch(AgentSettings(profile=profile, env=tuple(network_env.items())), role=AgentType.TASK_MANAGER, use_id="task_manager"),
                                                 agent_id='reviewer-test', task_id=None)
                # The independent proxy's environment must not override either route's trust.
                monkeypatch.setenv('NODE_EXTRA_CA_CERTS', str(cert))
                async with httpx.AsyncClient(trust_env=False) as client:
                    for attached, status in ((trusted, 200), (untrusted, 502), (trusted, 200)):
                        response = await client.post(attached.llmrec.url + '/v1/messages',
                                                     headers={'authorization': 'Bearer test-key'}, json={})
                        assert response.status_code == status, response.text
                        if status == 200:
                            assert b'message_stop' in response.content
                await captured(sink, 3)
                assert [item.outcome for item in sink.items] == ['completed', 'upstream_error', 'completed']
                assert len(upstream.requests) == 3
                if network != 'direct':
                    assert connected and all(line.startswith(b'CONNECT model.example.invalid:') for line in connected)
            finally:
                await proxy.close(grace_s=0)
                server.close()
                await server.wait_closed()
                for task in list(tunnels):
                    task.cancel()
                await asyncio.gather(*list(tunnels), return_exceptions=True)
    asyncio.run(asyncio.wait_for(check(), 10))


@pytest.mark.parametrize('source', ['provider', 'role'])
@pytest.mark.parametrize('scheme', ['http', 'https'])
def test_recording_uses_launch_proxy_not_server_proxy(tmp_path, monkeypatch, source, scheme):
    from looper.agents.agent_settings import AgentSettings, Launch
    from looper.agents.llmrec.control import ProxyControl
    from looper.agents.profile_registry import builtin_resolved_profile

    # An unreachable server proxy must never override the launch's own proxy.
    monkeypatch.setattr(os, 'environ', {'HTTP_PROXY': 'http://127.0.0.1:1',
                                      'HTTPS_PROXY': 'http://127.0.0.1:1'})

    async def check():
        received = []
        async def forward(reader, writer):
            try:
                head = await reader.readuntil(b'\r\n\r\n')
                received.append(head.split(b'\r\n')[0])
                if scheme == 'http':
                    length = next(int(line.split(b':')[1]) for line in head.split(b'\r\n')
                                  if line.lower().startswith(b'content-length:'))
                    await reader.readexactly(length)
                    writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}')
                else:
                    # Verify CONNECT reaches this proxy, without requiring TLS or an external provider.
                    writer.write(b'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(forward, '127.0.0.1', 0)
        proxy = Proxy(tmp_path, sink=Sink())
        await proxy.start()
        try:
            profile = builtin_resolved_profile()
            proxy_env = ((f'{scheme.upper()}_PROXY', f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'),)
            if source == 'provider':
                resolved = profile.resolved_model
                profile = replace(profile, resolved_model=replace(resolved, provider=replace(resolved.provider, env=proxy_env)))
            launch = Launch(AgentSettings(profile=profile, env=proxy_env if source == 'role' else ()), role=AgentType.TASK_MANAGER, use_id="task_manager")
            monkeypatch.setattr(type(launch.runtime), 'llmrec_upstream', lambda self, launch: f'{scheme}://model.example.invalid:1')
            control = ProxyControl(tmp_path, '', enabled=True, include_oauth=True)
            async def healthy(**kwargs):
                return proxy.stats
            monkeypatch.setattr(control, '_health', healthy)
            monkeypatch.setattr(control, '_state', lambda: {'port': proxy.port})
            attached = await control.attach(launch, agent_id='worker-test', task_id=None)
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.post(attached.llmrec.url + '/v1/messages', json={})
            expected = b'POST http://model.example.invalid:1/v1/messages HTTP/1.1' if scheme == 'http' else b'CONNECT model.example.invalid:1 HTTP/1.1'
            assert received == [expected]
            assert response.status_code == (200 if scheme == 'http' else 502)
        finally:
            await proxy.close(grace_s=0)
            server.close()
            await server.wait_closed()
    asyncio.run(asyncio.wait_for(check(), 5))


@pytest.mark.parametrize('host,expected', [
    ('localhost', None),
    ('127.0.0.1', None),
    ('127.255.255.254', None),
    ('[::1]', None),
    ('126.255.255.255', 'http://proxy.example:8080'),
    ('128.0.0.1', 'http://proxy.example:8080'),
    ('localhost.example', 'http://proxy.example:8080'),
    ('[::2]', 'http://proxy.example:8080'),
])
@pytest.mark.parametrize('inherited', [False, True])
def test_loopback_upstream_always_bypasses_proxy(tmp_path, monkeypatch, host, expected, inherited):
    env = {'HTTP_PROXY': 'http://proxy.example:8080', 'ALL_PROXY': 'http://proxy.example:8080',
           'NO_PROXY': 'example.org'}
    monkeypatch.setattr(os, 'environ', env)
    value = replace(route(tmp_path, f'http://{host}:8317'), proxy_env=None if inherited else env)
    assert _upstream_proxy(value, value.upstream) == expected


@pytest.mark.parametrize('proxy_env,external_proxy', [
    ({}, None),
    ({'HTTP_PROXY': 'http://127.0.0.1:1', 'NO_PROXY': '127.0.0.1'}, 'http://127.0.0.1:1'),
    ({'HTTP_PROXY': 'http://127.0.0.1:1', 'no_proxy': '*'}, None),
    ({'HTTP_PROXY': 'http://127.0.0.1:1', 'http_proxy': ''}, None),
    ({'HTTP_PROXY': 'http://127.0.0.1:1', 'NO_PROXY': 'example.org'}, 'http://127.0.0.1:1'),
    ({'ALL_PROXY': 'http://127.0.0.1:1', 'NO_PROXY': 'example.org'}, 'http://127.0.0.1:1'),
    (None, 'http://127.0.0.1:1'),
])
def test_route_proxy_bypass_and_explicit_empty_environment(tmp_path, monkeypatch, proxy_env, external_proxy):
    monkeypatch.setattr(os, 'environ', {'HTTP_PROXY': 'http://127.0.0.1:1'})
    async def check():
        async with FakeModelAPI([ResponseScript(events=events())]) as upstream:
            value = replace(route(tmp_path, upstream.base_url), proxy_env=proxy_env)
            assert _upstream_proxy(value, 'http://model.example.invalid') == external_proxy
            value.write(tmp_path / ROUTES_DIR / f'{value.id}.json')
            proxy = Proxy(tmp_path, sink=Sink())
            await proxy.start()
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    response = await client.post(f'http://127.0.0.1:{proxy.port}/r/{value.id}/messages',
                                                headers={'authorization': 'Bearer test-key'}, json={})
                assert response.status_code == 200
                assert len(upstream.requests) == 1
            finally:
                await proxy.close(grace_s=0)
    asyncio.run(asyncio.wait_for(check(), 5))


def test_root_upstream_receives_the_messages_codec_path(tmp_path):
    """The api runtime's Messages codec requests <route>/v1/messages; an upstream saved as the root gets /v1/messages."""
    async def check():
        async with FakeModelAPI([ResponseScript(events=events())]) as upstream:
            value = route(tmp_path, upstream.base_url.removesuffix('/v1'))
            proxy = Proxy(tmp_path, sink=Sink())
            await proxy.start()
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    response = await client.post(f'http://127.0.0.1:{proxy.port}/r/{value.id}/v1/messages',
                                                headers={'authorization': 'Bearer test-key'}, json={})
                assert response.status_code == 200
                assert [request.path for request in upstream.requests] == ['/v1/messages']
            finally:
                await proxy.close(grace_s=0)
    asyncio.run(asyncio.wait_for(check(), 5))


def test_messages_path_stays_data_only_without_the_messages_sdk_header():
    """A /messages path is not Anthropic SSE. The Messages SDK names events itself."""
    async def check():
        payload = events()
        async with FakeModelAPI([ResponseScript(events=payload), ResponseScript(events=payload)]) as upstream:
            async with httpx.AsyncClient() as client:
                plain = await client.post(f'{upstream.base_url}/messages',
                                          headers={'authorization': 'Bearer test-key'}, json={})
                named = await client.post(f'{upstream.base_url}/messages',
                                          headers={'authorization': 'Bearer test-key',
                                                   'anthropic-version': '2023-06-01'}, json={})
        data_only = b''.join((f'data: {json.dumps(event)}\n\n').encode() for event in payload)
        assert plain.content == data_only
        assert named.content.startswith(b'event: message_start\ndata: ')
    asyncio.run(check())


def test_passthrough_headers_base_path_and_binding(tmp_path):
    async def check():
        sink = Sink()
        scripts = [ResponseScript(events=events()), ResponseScript(events=['invalid event'])]
        async with FakeModelAPI(scripts) as upstream:
            value = route(tmp_path, upstream.base_url)
            proxy = Proxy(tmp_path, sink=sink)
            await proxy.start()
            try:
                async with httpx.AsyncClient() as client:
                    client.headers.clear()
                    url = f'http://127.0.0.1:{proxy.port}/r/{value.id}/messages'
                    response = await client.post(url, headers={'authorization': 'Bearer test-key'},
                                                 json={'model': 'haiku', 'messages': [], 'stream': True})
                    assert response.status_code == 200
                    assert response.content == b''.join(('data: ' + json.dumps(e) + '\n\n').encode() for e in events())
                    capture = await captured(sink)
                    assert capture.record_id == 17
                    assert capture.request_headers['authorization'] == '<redacted>'
                    assert upstream.requests[0].path == '/v1/messages'
                    assert upstream.requests[0].headers['authorization'] == 'Bearer test-key'
                    assert 'user-agent' not in upstream.requests[0].headers
                    assert 'accept-encoding' not in upstream.requests[0].headers
                    assert proxy.stats['recorded'] == 1 and proxy.stats['gaps'] == 0
                    replace(value, record_id=18).write(tmp_path / ROUTES_DIR / f'{value.id}.json')
                    assert (await client.post(url, headers={'authorization': 'Bearer test-key'}, json={'messages': []})).status_code == 200
                    assert (await captured(sink, 2)).record_id == 18
                    assert proxy.stats['recorded'] == 1 and proxy.stats['gaps'] == 1
                    assert proxy.stats['gap_reasons'] == {'unparsable_stream': 1}
            finally:
                await proxy.close(grace_s=0)
    asyncio.run(check())


def test_unknown_route_and_refused_upstream(tmp_path):
    async def check():
        sink = Sink()
        async with FakeModelAPI([]) as upstream:
            route(tmp_path, 'http://127.0.0.1:1')
            proxy = Proxy(tmp_path, sink=sink, connect_s=0.2)
            await proxy.start()
            try:
                async with httpx.AsyncClient() as client:
                    assert (await client.post(f'http://127.0.0.1:{proxy.port}/r/unknown/messages', json={})).status_code == 404
                    assert upstream.requests == []
                    response = await client.post(f'http://127.0.0.1:{proxy.port}/r/{"a" * 22}/messages', json={})
                    assert response.status_code == 502
                    assert (await captured(sink)).outcome == 'upstream_error'
            finally:
                await proxy.close(grace_s=0)
    asyncio.run(check())


def test_stream_gate_and_client_disconnect(tmp_path):
    async def check():
        sink = Sink()
        gate = asyncio.Event()
        # The fake API gates response.completed after forwarding the first Anthropic event.
        script = ResponseScript(events=[events()[0], {'type': 'response.completed', 'response': {}}], gate=gate)
        async with FakeModelAPI([script]) as upstream:
            value = route(tmp_path, upstream.base_url)
            proxy = Proxy(tmp_path, sink=sink)
            await proxy.start()
            try:
                reader, writer = await asyncio.open_connection('127.0.0.1', proxy.port)
                body = b'{"messages":[]}'
                writer.write((f'POST /r/{value.id}/messages HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer test-key\r\nContent-Length: {len(body)}\r\n\r\n').encode() + body)
                await writer.drain()
                async with asyncio.timeout(3):
                    assert b'200' in await reader.readuntil(b'\r\n\r\n')
                    await script.gate_reached.wait()
                    assert b'message_start' in await reader.readuntil(b'\n\n')
                replace(value, record_id=99).write(tmp_path / ROUTES_DIR / f'{value.id}.json')
                writer.close()
                await writer.wait_closed()
                capture = await captured(sink)
                assert capture.outcome == 'client_closed'
                assert capture.record_id == 17
                await asyncio.wait_for(script.closed.wait(), 3)
            finally:
                gate.set()
                await proxy.close(grace_s=0)
    asyncio.run(check())


def test_upstream_disconnect_and_sink_refusal(tmp_path):
    async def check():
        sink = Sink(accept=False)
        async with FakeModelAPI([ResponseScript(events=events()), ResponseScript(events=events(), disconnect_after=1)]) as upstream:
            value = route(tmp_path, upstream.base_url)
            proxy = Proxy(tmp_path, sink=sink)
            await proxy.start()
            try:
                async with httpx.AsyncClient() as client:
                    url = f'http://127.0.0.1:{proxy.port}/r/{value.id}/messages'
                    assert (await client.post(url, headers={'authorization': 'Bearer test-key'}, json={})).status_code == 200
                    await captured(sink)
                    assert proxy.stats['dropped'] == 1
                    with pytest.raises(httpx.RemoteProtocolError):
                        await client.post(url, headers={'authorization': 'Bearer test-key'}, json={})
                    assert (await captured(sink, 2)).outcome == 'upstream_error'
            finally:
                await proxy.close(grace_s=0)
    asyncio.run(check())


def test_gzip_raw_bytes_and_assembled_usage(tmp_path):
    async def check():
        sink = Sink()
        payload = b''.join(('data: ' + json.dumps(e) + '\n\n').encode() for e in events())
        compressed = gzip.compress(payload)
        async def upstream(reader, writer):
            try:
                head = await reader.readuntil(b'\r\n\r\n')
                headers = dict(line.split(b':', 1) for line in head.split(b'\r\n')[1:] if b':' in line)
                await reader.readexactly(int(headers[b'Content-Length']))
                writer.write(f'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Encoding: gzip\r\nContent-Length: {len(compressed)}\r\n\r\n'.encode())
                for index in range(0, len(compressed), 7):
                    writer.write(compressed[index:index + 7])
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
        server = await asyncio.start_server(upstream, '127.0.0.1', 0)
        value = route(tmp_path, f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}')
        proxy = Proxy(tmp_path, sink=sink)
        await proxy.start()
        try:
            async with httpx.AsyncClient() as client:
                async with client.stream('POST', f'http://127.0.0.1:{proxy.port}/r/{value.id}/v1/messages',
                                         headers={'accept-encoding': 'gzip'}, json={'model': 'haiku'}) as response:
                    assert b''.join([chunk async for chunk in response.aiter_raw()]) == compressed
            capture = await captured(sink)
            assert capture.record_gap is None
            assert capture.response_body['id'] == 'msg'
            assert capture.input_tokens == 7
            assert capture.output_tokens == 3
        finally:
            await proxy.close(grace_s=0)
            server.close()
            await server.wait_closed()
    asyncio.run(check())


def test_binding_is_stamped_before_slow_request_body(tmp_path):
    async def check():
        sink = Sink()
        async with FakeModelAPI([ResponseScript(events=events())]) as upstream:
            value = route(tmp_path, upstream.base_url)
            proxy = Proxy(tmp_path, sink=sink)
            await proxy.start()
            writer = None
            try:
                reader, writer = await asyncio.open_connection('127.0.0.1', proxy.port)
                body = b'{"messages":[]}'
                writer.write((f'POST /r/{value.id}/messages HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer test-key\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n').encode() + body[:1])
                await writer.drain()
                async with asyncio.timeout(3):
                    while proxy.stats['requests'] != 1:
                        await asyncio.sleep(0.01)
                replace(value, record_id=99).write(tmp_path / ROUTES_DIR / f'{value.id}.json')
                writer.write(body[1:])
                await writer.drain()
                assert b'200' in await asyncio.wait_for(reader.read(), 3)
                assert (await captured(sink)).record_id == 17
            finally:
                if writer:
                    writer.close()
                    await writer.wait_closed()
                await proxy.close(grace_s=0)
    asyncio.run(check())


def test_unknown_response_encoding_is_marked(tmp_path):
    async def check():
        sink = Sink()
        script = ResponseScript(events=events(), headers={'Content-Encoding': 'unknown'})
        async with FakeModelAPI([script]) as upstream:
            value = route(tmp_path, upstream.base_url)
            proxy = Proxy(tmp_path, sink=sink)
            await proxy.start()
            try:
                async with httpx.AsyncClient() as client:
                    async with client.stream('POST', f'http://127.0.0.1:{proxy.port}/r/{value.id}/messages',
                                             headers={'authorization': 'Bearer test-key'}, json={}) as response:
                        raw = b''.join([chunk async for chunk in response.aiter_raw()])
                assert raw.startswith(b'data: ')
                assert (await captured(sink)).record_gap == 'body_encoding_unparsed'
            finally:
                await proxy.close(grace_s=0)
    asyncio.run(check())


def test_tool_call_without_arguments_is_recorded_and_forwarded_unchanged(tmp_path):
    async def check():
        sink = Sink()
        stream = [{'type': 'message_start', 'message': {'id': 'msg', 'content': [], 'usage': {'input_tokens': 7}}},
                  {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'tool_use', 'id': 't', 'name': 'read', 'input': {}}},
                  {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': ''}},
                  {'type': 'content_block_stop', 'index': 0},
                  *events()[1:]]
        compressed = gzip.compress(b''.join(('data: ' + json.dumps(e) + '\n\n').encode() for e in stream))
        async def upstream(reader, writer):
            try:
                head = await reader.readuntil(b'\r\n\r\n')
                headers = dict(line.split(b':', 1) for line in head.split(b'\r\n')[1:] if b':' in line)
                await reader.readexactly(int(headers[b'Content-Length']))
                writer.write(f'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Encoding: gzip\r\nContent-Length: {len(compressed)}\r\n\r\n'.encode() + compressed)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
        server = await asyncio.start_server(upstream, '127.0.0.1', 0)
        value = route(tmp_path, f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}')
        proxy = Proxy(tmp_path, sink=sink)
        await proxy.start()
        try:
            async with httpx.AsyncClient() as client:
                async with client.stream('POST', f'http://127.0.0.1:{proxy.port}/r/{value.id}/v1/messages',
                                         headers={'accept-encoding': 'gzip'}, json={'model': 'haiku'}) as response:
                    assert b''.join([chunk async for chunk in response.aiter_raw()]) == compressed
            capture = await captured(sink)
            assert capture.record_gap is None
            assert capture.response_body['content'] == [{'type': 'tool_use', 'id': 't', 'name': 'read', 'input': {}}]
            assert proxy.stats['recorded'] == 1 and proxy.stats['gaps'] == 0
        finally:
            await proxy.close(grace_s=0)
            server.close()
    asyncio.run(check())


def test_bodyless_non_model_probes_are_counted_in_skipped_and_balance_requests(tmp_path):
    async def check():
        sink = Sink()
        sse = b''.join(('data: ' + json.dumps(e) + '\n\n').encode() for e in events())

        async def upstream(reader, writer):
            try:
                head = await reader.readuntil(b'\r\n\r\n')
                first_line = head.split(b'\r\n', 1)[0]
                headers = dict(line.split(b':', 1) for line in head.split(b'\r\n')[1:] if b':' in line)
                if b'Content-Length' in headers:
                    await reader.readexactly(int(headers[b'Content-Length'].strip()))
                if first_line.startswith(b'GET '):
                    writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}')
                else:
                    writer.write(
                        f'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {len(sse)}\r\n\r\n'.encode()
                        + sse
                    )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(upstream, '127.0.0.1', 0)
        value = route(tmp_path, f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}')
        proxy = Proxy(tmp_path, sink=sink)
        await proxy.start()
        try:
            async with httpx.AsyncClient() as client:
                # Two body-less non-model probes (like GET /api/hello) + one model request.
                assert (await client.get(f'http://127.0.0.1:{proxy.port}/r/{value.id}/api/hello')).status_code == 200
                assert (await client.get(f'http://127.0.0.1:{proxy.port}/r/{value.id}/api/hello')).status_code == 200
                resp = await client.post(
                    f'http://127.0.0.1:{proxy.port}/r/{value.id}/v1/messages',
                    headers={'authorization': 'Bearer test-key'},
                    json={'model': 'haiku', 'messages': [], 'stream': True},
                )
                assert resp.status_code == 200
                await captured(sink, 1)
                stats = proxy.stats
                assert stats['requests'] == 3
                assert stats['recorded'] == 1
                assert stats['skipped'] == 2
                assert stats['gaps'] == 0 and stats['dropped'] == 0
                assert stats['requests'] == stats['recorded'] + stats['gaps'] + stats['dropped'] + stats['skipped']
                health = (await client.get(f'http://127.0.0.1:{proxy.port}/llmrec/health')).json()
                assert health['skipped'] == 2
                assert health['requests'] == health['recorded'] + health['gaps'] + health['dropped'] + health['skipped']
        finally:
            await proxy.close(grace_s=0)
            server.close()
    asyncio.run(check())


def test_aborted_and_413_requests_increment_skipped_and_balance_requests(tmp_path, monkeypatch):
    from looper.agents.llmrec import proxy as proxy_mod

    monkeypatch.setattr(proxy_mod, 'MAX_REQUEST_BODY_BYTES', 64)

    async def check():
        sink = Sink()
        value = route(tmp_path, 'http://127.0.0.1:1')
        proxy = Proxy(tmp_path, sink=sink)
        await proxy.start()
        try:
            # 1. Client disconnects before sending full body (before EndOfMessage).
            reader, writer = await asyncio.open_connection('127.0.0.1', proxy.port)
            writer.write(
                f'POST /r/{value.id}/v1/messages HTTP/1.1\r\nHost: localhost\r\nContent-Length: 50\r\n\r\npartial'.encode()
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            # Wait briefly for proxy handler cleanup.
            for _ in range(50):
                if proxy.stats['skipped'] >= 1:
                    break
                await asyncio.sleep(0.02)

            # 2. Request exceeding MAX_REQUEST_BODY_BYTES returns 413 and counts as skipped.
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    f'http://127.0.0.1:{proxy.port}/r/{value.id}/v1/messages',
                    content=b'x' * 128,
                )
                assert resp.status_code == 413
                stats = proxy.stats
                assert stats['requests'] == 2
                assert stats['skipped'] == 2
                assert stats['recorded'] == 0 and stats['gaps'] == 0 and stats['dropped'] == 0
                assert stats['requests'] == stats['recorded'] + stats['gaps'] + stats['dropped'] + stats['skipped']
        finally:
            await proxy.close(grace_s=0)
    asyncio.run(check())
