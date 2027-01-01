import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import gzip
import json

import httpx
import pytest

from looper.agents.llmrec.capture import build_capture
from looper.agents.llmrec.proxy import Proxy, _ProxyTransport, _ResponseBuffer, _upstream_proxy
from tests.test_llmrec_proxy import Sink, captured, events, route


@pytest.mark.parametrize('lower,expected', [
    (None, None),
    ('', 'http://127.0.0.1:1'),
    ('internal.example', None),
])
def test_upstream_lowercase_no_proxy_takes_precedence(tmp_path, lower, expected):
    fake_proxy = 'http://127.0.0.1:1'
    proxy_env = {'NO_PROXY': 'internal.example', 'HTTPS_PROXY': fake_proxy}
    if lower is not None:
        proxy_env['no_proxy'] = lower
    value = replace(route(tmp_path, 'https://internal.example'), proxy_env=proxy_env)
    assert _upstream_proxy(value, 'https://external.example/v1/messages') == fake_proxy
    assert _upstream_proxy(value, 'https://internal.example/v1/messages') == expected


@asynccontextmanager
async def upstream(reply):
    requests, handlers = [], set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            head = await reader.readuntil(b'\r\n\r\n')
            headers = dict(line.lower().split(b':', 1) for line in head.split(b'\r\n') if b':' in line)
            await reader.readexactly(int(headers.get(b'content-length', b'0')))
            path = head.split(b' ')[1].decode()
            requests.append(path)
            status, response_headers, body = await reply(path)
            writer.write(f'HTTP/1.1 {status} Test\r\nConnection: close\r\nContent-Length: {len(body)}\r\n'.encode())
            writer.write(b''.join(f'{key}: {value}\r\n'.encode() for key, value in response_headers.items()))
            writer.write(b'\r\n' + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(handle, '127.0.0.1', 0)
    try:
        yield f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}', requests
    finally:
        server.close()
        await server.wait_closed()
        pending = list(handlers)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.parametrize('base_suffix', ['/gateway?provider=one#ignored', '/gateway#ignored'])
def test_upstream_base_path_query_and_fragment_are_separate(tmp_path, base_suffix):
    async def check():
        async def reply(path):
            return 200, {'Content-Type': 'application/json'}, b'{}'

        async with upstream(reply) as (base, requests):
            value = route(tmp_path, base + base_suffix)
            sink = Sink()
            proxy = Proxy(tmp_path, sink=sink)
            await proxy.start()
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    response = await client.post(f'http://127.0.0.1:{proxy.port}/r/{value.id}/v1/messages?request=two', json={})
                assert response.status_code == 200
                query = 'provider=one&request=two' if '?' in base_suffix else 'request=two'
                assert requests == [f'/gateway/v1/messages?{query}']
                assert (await captured(sink)).path == requests[0]
            finally:
                await proxy.close(grace_s=0)
    asyncio.run(asyncio.wait_for(check(), 5))


@pytest.mark.parametrize('location', ['next', '../next', '/gateway/next', 'same-origin',
                                     '/outside', 'same-origin-outside', '?redirect=1', 'external'])
def test_redirect_location_keeps_recording_route(tmp_path, location):
    async def check():
        base_query = '?provider=one' if location in ('same-origin', '?redirect=1') else ''

        async def reply(path):
            if path == '/gateway/v1/messages' + base_query:
                target = base + '/gateway/next?provider=one&redirect=1#anchor' if location == 'same-origin' else location
                if location == 'same-origin-outside':
                    target = base + '/outside?redirect=1'
                if location == 'external':
                    target = 'https://other.example/next'
                return 307, {'Location': target}, b'{}'
            return 200, {'Content-Type': 'application/json'}, b'{}'

        async with upstream(reply) as (base, requests):
            value = route(tmp_path, base + '/gateway' + base_query)
            sink = Sink()
            proxy = Proxy(tmp_path, sink=sink)
            await proxy.start()
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    response = await client.post(f'http://127.0.0.1:{proxy.port}/r/{value.id}/v1/messages', json={})
                    if location == 'external':
                        assert response.headers['location'] == 'https://other.example/next'
                        return
                    redirected = await client.send(response.next_request)
                assert redirected.status_code == 200
                target = {'next': '/gateway/v1/next', '../next': '/gateway/next',
                          '/gateway/next': '/gateway/next', 'same-origin': '/gateway/next?provider=one&redirect=1',
                          '/outside': '/outside', 'same-origin-outside': '/outside?redirect=1',
                          '?redirect=1': '/gateway/v1/messages?redirect=1'}[location]
                assert requests == ['/gateway/v1/messages' + base_query, target]
                assert f'/r-origin/{value.id}/' in response.headers['location']
                await captured(sink, 2)
                assert all(item.route.id == value.id for item in sink.items)
                assert target in [item.path for item in sink.items]
            finally:
                await proxy.close(grace_s=0)
    asyncio.run(asyncio.wait_for(check(), 5))


def test_default_proxy_timeout_leaves_read_deadline_to_client(tmp_path, monkeypatch):
    async def check():
        read_timeouts = []
        original = _ProxyTransport.handle_async_request

        async def observe(transport, request):
            read_timeouts.append(request.extensions['timeout']['read'])
            return await original(transport, request)

        monkeypatch.setattr(_ProxyTransport, 'handle_async_request', observe)

        async def reply(path):
            await asyncio.sleep(0.03)
            return 200, {'Content-Type': 'application/json'}, b'{}'

        async with upstream(reply) as (base, requests):
            value = route(tmp_path, base)
            proxy = Proxy(tmp_path, sink=Sink())
            await proxy.start()
            try:
                async with httpx.AsyncClient(trust_env=False, timeout=1) as client:
                    response = await client.post(f'http://127.0.0.1:{proxy.port}/r/{value.id}/v1/messages', json={})
                assert response.status_code == 200
                assert requests == ['/v1/messages']
                assert read_timeouts == [None]
            finally:
                await proxy.close(grace_s=0)
    asyncio.run(asyncio.wait_for(check(), 5))


@pytest.mark.parametrize('padding', [False, True])
def test_multimember_gzip_keeps_later_usage(tmp_path, padding):
    async def check():
        stream = [f'data: {json.dumps(event)}\n\n'.encode() for event in events()]
        compressed = gzip.compress(stream[0]) + gzip.compress(b''.join(stream[1:]))
        if padding:
            compressed += b'\0' * 16

        async def reply(path):
            return 200, {'Content-Type': 'text/event-stream', 'Content-Encoding': 'gzip'}, compressed

        async with upstream(reply) as (base, requests):
            value = route(tmp_path, base)
            sink = Sink()
            proxy = Proxy(tmp_path, sink=sink)
            await proxy.start()
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    async with client.stream('POST', f'http://127.0.0.1:{proxy.port}/r/{value.id}/v1/messages', json={}) as response:
                        raw = b''.join([chunk async for chunk in response.aiter_raw()])
                assert response.status_code == 200
                assert raw == compressed
                result = await captured(sink)
                assert result.record_gap is None
                assert result.output_tokens == 3
                assert result.response_body['stop_reason'] == 'end_turn'
                assert requests == ['/v1/messages']
            finally:
                await proxy.close(grace_s=0)
    asyncio.run(asyncio.wait_for(check(), 5))


@pytest.mark.parametrize('tail', ['same_chunk', 'later_chunk', 'second_member', 'invalid_tail', 'truncated_member'])
def test_gzip_capture_chunk_boundaries(tail):
    payload = b''.join(f'data: {json.dumps(event)}\n\n'.encode() for event in events())
    first = gzip.compress(payload)
    chunks = {
        'same_chunk': [first + b'\0' * 16],
        'later_chunk': [first, b'\0', b'\0' * 15],
        'second_member': [gzip.compress(payload[:10]), gzip.compress(payload[10:])],
        'invalid_tail': [first, b'not gzip'],
        'truncated_member': [first, gzip.compress(payload)[:10]],
    }[tail]
    buffer = _ResponseBuffer('gzip')
    for chunk in chunks:
        buffer.append(chunk)
    buffer.finish()
    invalid = tail in ('invalid_tail', 'truncated_member')
    assert buffer.failed is invalid
    for decoded, gap in [(None, False), (bytes(buffer.decoded), buffer.failed)]:
        result = build_capture(request_body=b'{}', response_data=b''.join(chunks),
            decoded_response=decoded, encoding_gap=gap, path='/v1/messages',
            response_headers={'content-type': 'text/event-stream', 'content-encoding': 'gzip'})
        assert result.record_gap == ('body_encoding_unparsed' if invalid else None)
        if not invalid:
            assert result.output_tokens == 3
            assert result.response_body['stop_reason'] == 'end_turn'


def test_unknown_anthropic_content_delta_marks_stream_gap():
    stream = [events()[0],
              {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'compaction'}},
              {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'compaction_delta', 'content': 'summary'}},
              *events()[1:]]
    payload = ''.join(f'data: {json.dumps(event)}\n\n' for event in stream).encode()
    result = build_capture(request_body=b'{}', response_data=payload, path='/v1/messages',
                           response_headers={'content-type': 'text/event-stream'})
    assert result.record_gap == 'unparsable_stream'
    assert result.response_body is None
    assert 'compaction_delta' in result.response_raw


def _zstd_compress(data: bytes, *, streaming: bool = False) -> bytes:
    try:
        from compression import zstd as _zstd
        if streaming:
            comp = _zstd.ZstdCompressor()
            return comp.compress(data) + comp.flush()
        return _zstd.compress(data)
    except ImportError:
        import zstandard as _zstandard
        if streaming:
            comp = _zstandard.ZstdCompressor().compressobj()
            return comp.compress(data) + comp.flush()
        return _zstandard.ZstdCompressor().compress(data)


@pytest.mark.parametrize('case,encoding,invalid', [
    ('single_frame', 'zstd', False),
    ('streaming_no_content_size', 'zstd', False),
    ('multi_frame', 'zstd', False),
    ('x_zstd_alias', 'x-zstd', False),
    ('truncated', 'zstd', True),
    ('invalid_tail', 'zstd', True),
])
def test_zstd_request_capture(case, encoding, invalid):
    raw_req = json.dumps({
        'model': 'gpt-5.3-codex',
        'instructions': 'Be concise.',
        'input': [{'role': 'user', 'content': [{'type': 'input_text', 'text': 'hello'}]}],
        'stream': True,
    }).encode()
    single = _zstd_compress(raw_req)
    compressed = {
        'single_frame': single,
        'streaming_no_content_size': _zstd_compress(raw_req, streaming=True),
        'multi_frame': _zstd_compress(raw_req[:40], streaming=True) + _zstd_compress(raw_req[40:]),
        'x_zstd_alias': single,
        'truncated': single[:-3],
        'invalid_tail': single + b'not zstd',
    }[case]
    sse = (
        'event: response.completed\n'
        'data: {"type":"response.completed","response":{"id":"resp_1","status":"completed",'
        '"output":[],"usage":{"input_tokens":10,"output_tokens":2}}}\n\n'
    ).encode()
    result = build_capture(
        request_body=compressed,
        response_data=sse,
        path='/backend-api/codex/responses',
        request_headers={'content-type': 'application/json', 'content-encoding': encoding},
        response_headers={'content-type': ''},
    )
    assert result.record_gap == ('body_encoding_unparsed' if invalid else None)
    if not invalid:
        assert result.model == 'gpt-5.3-codex'
        assert result.stream is True
        assert result.output_tokens == 2


@pytest.mark.parametrize('tail', [
    'single_frame_chunked',
    'streaming_no_content_size',
    'second_member',
    'invalid_tail',
    'truncated_member',
])
def test_zstd_capture_chunk_boundaries(tail):
    payload = b''.join(f'data: {json.dumps(event)}\n\n'.encode() for event in events())
    first = _zstd_compress(payload)
    streaming = _zstd_compress(payload, streaming=True)
    chunks = {
        'single_frame_chunked': [first[i:i + 17] for i in range(0, len(first), 17)],
        'streaming_no_content_size': [streaming[i:i + 13] for i in range(0, len(streaming), 13)],
        'second_member': [_zstd_compress(payload[:25], streaming=True), _zstd_compress(payload[25:])],
        'invalid_tail': [first, b'not zstd'],
        'truncated_member': [first, _zstd_compress(payload)[:10]],
    }[tail]
    buffer = _ResponseBuffer('zstd')
    for chunk in chunks:
        buffer.append(chunk)
    buffer.finish()
    invalid = tail in ('invalid_tail', 'truncated_member')
    assert buffer.failed is invalid
    for decoded, gap in [(None, False), (bytes(buffer.decoded), buffer.failed)]:
        result = build_capture(
            request_body=b'{}',
            response_data=b''.join(chunks),
            decoded_response=decoded,
            encoding_gap=gap,
            path='/v1/messages',
            response_headers={'content-type': 'text/event-stream', 'content-encoding': 'zstd'},
        )
        assert result.record_gap == ('body_encoding_unparsed' if invalid else None)
        if not invalid:
            assert result.output_tokens == 3
            assert result.response_body['stop_reason'] == 'end_turn'
