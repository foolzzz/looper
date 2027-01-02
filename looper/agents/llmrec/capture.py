"""Pure request redaction, content deduplication and response assembly."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import io
import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import zlib

from looper.agents.run_usage import request_tokens
from . import RouteFile

SECRET_MARKERS = ('token', 'secret', 'key', 'auth', 'cookie')
BLOB_MIN_BYTES = 512

_REDACTED = '<redacted>'
_PEM_PRIVATE_KEY_RE = re.compile(
    r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----',
    re.ASCII,
)
_AUTH_HEADER_RE = re.compile(
    r'\b(Bearer|Basic)\s+[A-Za-z0-9\-._~+/=]{6,}',
    re.IGNORECASE | re.ASCII,
)
_KNOWN_TOKEN_RE = re.compile(
    r'\b(?:sk-ant-[A-Za-z0-9_\-]{8,}|sk-proj-[A-Za-z0-9_\-]{8,}|'
    r'(?:sk|rk|pk|ghp|gho|github_pat|xox[baprs]|looper_dev|AKIA)[-_][A-Za-z0-9_\-]{8,}|'
    r'AIza[0-9A-Za-z_\-]{20,}|ya29\.[A-Za-z0-9\-._~+/=]{16,})\b',
    re.ASCII,
)
_JWT_RE = re.compile(
    r'\beyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\b',
    re.ASCII,
)
_SECRET_ASSIGN_SEGMENT = (
    r'(?:api[_-]?key|apikey|private[_-]?key|passwd|password|authorization|cookie|set-cookie|'
    r'access[_-]?token|refresh[_-]?token|auth[_-]?token|client[_-]?secret|secret[_-]?key|'
    r'x-api-key|credential)'
)
_SECRET_ASSIGN_RE = re.compile(
    rf'''(?<![A-Za-z0-9_-])((?:"{_SECRET_ASSIGN_SEGMENT}"|'{_SECRET_ASSIGN_SEGMENT}'|{_SECRET_ASSIGN_SEGMENT})\s*[:=]\s*)'''
    r'''("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\s,;&?#{}\[\]"'<>]{6,})''',
    re.IGNORECASE | re.ASCII,
)
_SECRET_DICT_KEYS = frozenset({
    'authorization', 'proxy-authorization', 'x-api-key', 'x-goog-api-key', 'x_goog_api_key',
    'api-key', 'api_key', 'apikey', 'access_token', 'refresh_token', 'id_token', 'auth_token',
    'oauth_token', 'client_secret', 'secret_key', 'private_key', 'password', 'passwd',
    'cookie', 'set-cookie', 'session_cookie',
})
REQUEST_VALUES = frozenset({'content-type', 'content-length', 'content-encoding', 'accept', 'accept-encoding', 'user-agent',
                            'anthropic-version', 'anthropic-beta', 'anthropic-dangerous-direct-browser-access', 'x-app',
                            'x-claude-code-session-id', 'openai-beta'})
RESPONSE_VALUES = frozenset({'content-type', 'content-length', 'content-encoding', 'request-id', 'x-request-id', 'retry-after',
                             'openai-processing-ms'})
REQUEST_PREFIXES = ('x-stainless-',)
RESPONSE_PREFIXES = ('anthropic-ratelimit-', 'x-ratelimit-')
MIB = 1024 ** 2


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def redact_headers(pairs, *, response=False) -> dict[str, str]:
    allowed = RESPONSE_VALUES if response else REQUEST_VALUES
    prefixes = RESPONSE_PREFIXES if response else REQUEST_PREFIXES
    result = {}
    for name, value in pairs:
        name = name.decode('latin-1') if isinstance(name, bytes) else name
        value = value.decode('latin-1') if isinstance(value, bytes) else value
        name = name.lower()
        if any(marker in name for marker in SECRET_MARKERS) or not (name in allowed or name.startswith(prefixes)):
            value = '<redacted>'
        result[name] = result[name] + ', ' + value if name in result else value
    return result


def redact_query(path):
    split = urlsplit(path)
    query = [(k, '<redacted>' if any(m in k.lower() for m in SECRET_MARKERS) else v)
             for k, v in parse_qsl(split.query, keep_blank_values=True)]
    return urlunsplit(('', '', split.path, urlencode(query, safe='<>'), ''))


def is_gemini_generate(path: str) -> bool:
    endpoint = urlsplit(path).path
    return endpoint.endswith((':streamGenerateContent', ':generateContent'))


def kind_of(path):
    path = urlsplit(path).path
    if path.endswith('/messages/count_tokens'):
        return 'count_tokens'
    if is_gemini_generate(path):
        return 'model'
    return 'model' if path.endswith(('/messages', '/responses', '/chat/completions')) else 'other'


def _positions(body, path):
    path = urlsplit(path).path
    if not isinstance(body, dict):
        return
    if is_gemini_generate(path):
        target = body.get('request') if isinstance(body.get('request'), dict) else body
        for key in ('systemInstruction', 'tools'):
            if key in target:
                yield target, key
        if isinstance(target.get('contents'), list):
            for index in range(len(target['contents'])):
                yield target['contents'], index
        return
    if path.endswith(('/messages', '/messages/count_tokens')):
        single, arrays = ('system', 'tools'), ('messages',)
    elif path.endswith('/responses'):
        single, arrays = ('instructions', 'tools'), ('input',)
    elif path.endswith('/chat/completions'):
        single, arrays = ('tools',), ('messages',)
    else:
        return
    for key in single:
        if key in body:
            yield body, key
    for key in arrays:
        if isinstance(body.get(key), list):
            for index in range(len(body[key])):
                yield body[key], index
        elif key == 'input' and key in body:
            yield body, key


def _replace_secret_assign(match: re.Match[str]) -> str:
    prefix, val = match.group(1), match.group(2)
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        quote = val[0]
        return f'{prefix}{quote}{_REDACTED}{quote}'
    return f'{prefix}{_REDACTED}'


def redact_secret_text(text: str) -> tuple[str, bool]:
    """Scrub secret patterns (Bearer/Basic, API keys, JWTs, PEM keys, secret assignments) from text.

    Returns ``(sanitized_text, changed)``. Safe to call before content-hash deduplication and FTS indexing.
    """
    original = text
    if '\0' in text:
        text = text.replace('\0', '\\u0000')
    text = _PEM_PRIVATE_KEY_RE.sub(_REDACTED, text)
    text = _AUTH_HEADER_RE.sub(lambda m: f'{m.group(1)} {_REDACTED}', text)
    text = _KNOWN_TOKEN_RE.sub(_REDACTED, text)
    text = _JWT_RE.sub(_REDACTED, text)
    text = _SECRET_ASSIGN_RE.sub(_replace_secret_assign, text)
    return text, text != original


_MAX_EMBEDDED_JSON_BYTES = 2 * 1024 * 1024
_MAX_EMBEDDED_JSON_DEPTH = 4


def sanitize_payload(value: Any, *, _json_depth: int = 0) -> tuple[Any, bool]:
    """Recursively scrub secrets and NUL bytes from a JSON-compatible payload before hashing or indexing.

    Embedded JSON strings (such as serialized tool arguments) are parsed, recursively sanitized, and
    re-serialized so redacted tool arguments remain valid JSON.

    Returns ``(sanitized_value, changed)``.
    """
    if isinstance(value, str):
        if _json_depth < _MAX_EMBEDDED_JSON_DEPTH and len(value) <= _MAX_EMBEDDED_JSON_BYTES:
            stripped = value.strip()
            if (len(stripped) >= 2
                    and ((stripped[0] == '{' and stripped[-1] == '}')
                         or (stripped[0] == '[' and stripped[-1] == ']'))):
                try:
                    parsed = json.loads(stripped)
                except ValueError:
                    parsed = None
                if isinstance(parsed, (dict, list)):
                    sanitized_nested, nested_changed = sanitize_payload(
                        parsed, _json_depth=_json_depth + 1
                    )
                    if nested_changed:
                        return json.dumps(sanitized_nested, ensure_ascii=False, separators=(',', ':')), True
                    return value, False
        return redact_secret_text(value)
    if isinstance(value, list):
        changed = False
        out = []
        for item in value:
            s_item, item_changed = sanitize_payload(item, _json_depth=_json_depth)
            changed = changed or item_changed
            out.append(s_item)
        return out, changed
    if isinstance(value, dict):
        changed = False
        out_dict: dict[Any, Any] = {}
        for k, v in value.items():
            key_lower = k.lower() if isinstance(k, str) else ''
            if key_lower in _SECRET_DICT_KEYS and isinstance(v, str) and v != _REDACTED:
                out_dict[k] = _REDACTED
                changed = True
            else:
                s_val, val_changed = sanitize_payload(v, _json_depth=_json_depth)
                changed = changed or val_changed
                out_dict[k] = s_val
        return out_dict, changed
    return value, False


def split_request(body, path):
    skeleton, parts = deepcopy(body), {}
    if kind_of(path) == 'other' and len(canonical(body)) > 64 * 1024:
        return None, parts
    for container, key in _positions(skeleton, path):
        part = container[key]
        sha = hashlib.sha256(canonical(part)).hexdigest()
        parts[sha] = part
        container[key] = {'$llmrec_part': sha}
    return skeleton, parts


def _blob_kind_for(container, key, root_body) -> str:
    req = root_body.get('request') if isinstance(root_body, dict) else None
    if container is root_body or (isinstance(req, dict) and container is req):
        if key in ('system', 'instructions', 'systemInstruction'):
            return 'system'
        if key == 'tools':
            return 'tools'
    return 'message'


class _PartsMap(dict):
    """Route-local parts dict carrying a non-iterated reference to capture blobs for legacy join_request callers."""

    def __init__(self, blobs: dict[str, tuple[str, Any]] | None = None):
        super().__init__()
        self._blobs: dict[str, tuple[str, Any]] = blobs if blobs is not None else {}


def split_request_blobs(body, path, *, min_message_bytes: int = BLOB_MIN_BYTES):
    """Split a request into a skeleton plus route-local parts and cross-route sanitized ``llmrec_blobs``.

    All ``system``/``instructions``, ``tools``, and message blocks >= ``min_message_bytes`` are scrubbed
    via ``sanitize_payload`` BEFORE computing their SHA-256 ``content_hash`` so zero plaintext secrets
    ever enter ``llmrec_blobs`` or can be inferred via hash probing.

    Returns ``(skeleton, parts, blobs, system_blob_hash, sanitized_changed)``.
    """
    skeleton = deepcopy(body)
    blobs: dict[str, tuple[str, Any]] = {}
    parts: dict[str, Any] = _PartsMap(blobs)
    system_blob_hash: str | None = None
    sanitized_changed = False

    if kind_of(path) == 'other' and len(canonical(body)) > 64 * 1024:
        return None, parts, blobs, system_blob_hash, sanitized_changed

    for container, key in _positions(skeleton, path):
        raw_part = container[key]
        kind = _blob_kind_for(container, key, skeleton)
        sanitized_part, part_changed = sanitize_payload(raw_part)
        if part_changed:
            sanitized_changed = True
        encoded = canonical(sanitized_part)
        if kind in ('system', 'tools') or len(encoded) >= min_message_bytes:
            sha = hashlib.sha256(encoded).hexdigest()
            blobs[sha] = (kind, sanitized_part)
            container[key] = {'$llmrec_blob': sha}
            if kind == 'system' and system_blob_hash is None:
                system_blob_hash = sha
        else:
            sha = hashlib.sha256(canonical(raw_part)).hexdigest()
            parts[sha] = raw_part
            container[key] = {'$llmrec_part': sha}

    return skeleton, parts, blobs, system_blob_hash, sanitized_changed


def join_request(skeleton, parts, path, *, blobs=None):
    body = deepcopy(skeleton)
    blob_map = blobs or {}
    for container, key in _positions(body, path):
        reference = container[key]
        if isinstance(reference, dict):
            if set(reference) == {'$llmrec_part'}:
                container[key] = deepcopy(parts[reference['$llmrec_part']])
            elif set(reference) == {'$llmrec_blob'}:
                sha = reference['$llmrec_blob']
                if sha in blob_map:
                    container[key] = deepcopy(blob_map[sha])
                elif sha in parts:
                    container[key] = deepcopy(parts[sha])
                elif isinstance(getattr(parts, '_blobs', None), dict) and sha in parts._blobs:
                    container[key] = deepcopy(parts._blobs[sha][1])
                else:
                    container[key] = deepcopy(parts[sha])
    return body


def make_zstd_decompressor():
    """Return ``(decoder, takes_max_length)`` for incremental zstd decoding.

    Uses Python 3.14+'s stdlib ``compression.zstd`` when available and falls
    back to ``zstandard`` on Python 3.11-3.13.
    """
    try:
        from compression import zstd as _zstd
        return _zstd.ZstdDecompressor(), True
    except ImportError:
        import zstandard as _zstandard
        return _zstandard.ZstdDecompressor().decompressobj(), False


def decode(data, encoding, *, max_bytes: int | None = None):
    encoding = (encoding or '').strip().lower()
    limit = (max_bytes + 1) if max_bytes is not None else None
    if encoding in ('', 'identity'):
        if limit is not None and len(data) > limit:
            return data[:limit]
        return data
    if encoding in ('zstd', 'x-zstd'):
        if not data:
            return b''
        try:
            from compression import zstd as _zstd
            if limit is None:
                return _zstd.decompress(data)
            decoded = bytearray()
            pos = 0
            chunk_size = 65536
            while pos < len(data):
                decoder = _zstd.ZstdDecompressor()
                while not decoder.eof and pos < len(data):
                    remaining = limit - len(decoded)
                    if remaining <= 0:
                        return bytes(decoded)
                    piece = data[pos:pos + chunk_size]
                    pos += len(piece)
                    decoded.extend(decoder.decompress(piece, max_length=remaining))
                    if len(decoded) >= limit:
                        return bytes(decoded)
                    while decoder.needs_input is False and not decoder.eof and len(decoded) < limit:
                        decoded.extend(decoder.decompress(b'', max_length=limit - len(decoded)))
                if not decoder.eof:
                    return None
                if decoder.unused_data:
                    pos -= len(decoder.unused_data)
            return bytes(decoded)
        except ImportError:
            try:
                import zstandard as _zstandard
                if limit is None:
                    decoded = bytearray()
                    while data:
                        decoder = _zstandard.ZstdDecompressor().decompressobj()
                        decoded.extend(decoder.decompress(data))
                        if not decoder.eof:
                            return None
                        data = decoder.unused_data
                    return bytes(decoded)
                decoded = bytearray()
                reader = _zstandard.ZstdDecompressor().stream_reader(
                    io.BytesIO(data), read_across_frames=True
                )
                try:
                    while len(decoded) < limit:
                        chunk = reader.read(min(65536, limit - len(decoded)))
                        if not chunk:
                            break
                        decoded.extend(chunk)
                finally:
                    reader.close()
                if len(decoded) >= limit:
                    return bytes(decoded)
                # Total output is strictly under the cap; verify exact frame EOF and no trailing garbage.
                verified = bytearray()
                remaining_data = data
                while remaining_data:
                    decoder = _zstandard.ZstdDecompressor().decompressobj()
                    verified.extend(decoder.decompress(remaining_data))
                    if not decoder.eof:
                        return None
                    remaining_data = decoder.unused_data
                return bytes(verified)
            except Exception:
                return None
        except Exception:
            return None
    if encoding in ('gzip', 'deflate'):
        try:
            decoded = bytearray()
            while data:
                decoder = zlib.decompressobj(47)
                if limit is None:
                    decoded.extend(decoder.decompress(data) + decoder.flush())
                else:
                    remaining = limit - len(decoded)
                    if remaining <= 0:
                        return bytes(decoded)
                    decoded.extend(decoder.decompress(data, remaining))
                    if len(decoded) >= limit:
                        return bytes(decoded)
                    if decoder.unconsumed_tail:
                        # Output hit the cap before input finished: signal overflow without expanding further.
                        decoded.extend(b'\x00' * (limit - len(decoded)))
                        return bytes(decoded)
                    decoded.extend(decoder.flush(limit - len(decoded)))
                    if len(decoded) >= limit:
                        return bytes(decoded)
                if not decoder.eof:
                    return None
                data = decoder.unused_data
                if encoding == 'gzip':
                    data = data.lstrip(b'\0')
            return bytes(decoded)
        except zlib.error:
            return None
    return None


@dataclass(frozen=True)
class Assembled:
    body: Any = None
    raw: str | None = None
    gap: str | None = None


def _anthropic(events):
    message = None
    blocks, fragments = {}, {}
    error = None
    for event in events:
        kind = event.get('type')
        index = event.get('index')
        if kind == 'message_start':
            message = deepcopy(event['message'])
            if isinstance(message, dict) and isinstance(message.get('usage'), dict):
                message['usage'] = {k: v for k, v in message['usage'].items() if v is not None}
        elif kind == 'content_block_start':
            blocks[index] = deepcopy(event['content_block'])
        elif kind == 'content_block_delta':
            block = blocks[index]
            delta = event['delta']
            dtype = delta.get('type')
            if dtype == 'input_json_delta':
                fragments[index] = fragments.get(index, '') + delta.get('partial_json', '')
            elif dtype in ('text_delta', 'thinking_delta', 'signature_delta'):
                key = {'text_delta': 'text', 'thinking_delta': 'thinking', 'signature_delta': 'signature'}[dtype]
                block[key] = block.get(key, '') + delta.get(key, '')
            elif dtype == 'citations_delta':
                block.setdefault('citations', []).append(delta['citation'])
            else:
                raise ValueError('unknown content-block delta')
        elif kind == 'message_delta' and message is not None:
            delta = event.get('delta')
            if isinstance(delta, dict):
                message.update(delta)
            usage = event.get('usage')
            if isinstance(usage, dict):
                if not isinstance(message.get('usage'), dict):
                    message['usage'] = {}
                message['usage'].update({k: v for k, v in usage.items() if v is not None})
        elif kind == 'error':
            error = event.get('error')
    if message is None:
        if error is not None:
            return {'type': 'error', 'error': error}
        raise ValueError('missing message_start')
    for index, fragment in fragments.items():
        # A tool call without arguments streams only empty fragments; the block keeps the input it started with.
        if fragment:
            blocks[index]['input'] = json.loads(fragment)
    if blocks:
        message['content'] = [blocks[k] for k in sorted(blocks)]
    if error is not None:
        message['error'] = error
    return message


def _chat(events):
    body, choices = {}, {}
    for event in events:
        for key in ('id', 'object', 'created', 'model', 'usage', 'system_fingerprint', 'error'):
            if event.get(key) is not None:
                body[key] = event[key]
        for choice in (event.get('choices') or []):
            index = choice.get('index', 0)
            output = choices.setdefault(index, {'index': index, 'message': {}, 'finish_reason': None})
            if choice.get('finish_reason') is not None:
                output['finish_reason'] = choice['finish_reason']
            for key, value in (choice.get('delta') or {}).items():
                if value is None:
                    continue
                message = output['message']
                if key == 'tool_calls':
                    calls = message.setdefault('tool_calls', [])
                    for call in value:
                        at = call.get('index', 0)
                        while len(calls) <= at:
                            calls.append({'type': 'function', 'function': {}})
                        target = calls[at]
                        for field_name in ('id', 'type'):
                            if call.get(field_name) is not None:
                                target[field_name] = call[field_name]
                        for field_name, fragment in (call.get('function') or {}).items():
                            if isinstance(fragment, str):
                                target['function'][field_name] = target['function'].get(field_name, '') + fragment
                elif isinstance(value, str) and key != 'role':
                    message[key] = (message.get(key) or '') + value
                else:
                    message[key] = value
    body['choices'] = [choices[k] for k in sorted(choices)]
    return body


def _gemini_sse(events):
    body: dict[str, Any] = {}
    candidates: dict[int, dict[str, Any]] = {}
    for raw in events:
        if not isinstance(raw, dict):
            continue
        if isinstance(raw.get('traceId'), str):
            body['traceId'] = raw['traceId']
        chunk = raw.get('response') if isinstance(raw.get('response'), dict) else raw
        for key in ('responseId', 'modelVersion', 'usageMetadata', 'promptFeedback', 'error'):
            if chunk.get(key) is not None:
                body[key] = deepcopy(chunk[key])
        for idx, cand in enumerate(chunk.get('candidates') or []):
            if not isinstance(cand, dict):
                continue
            c_index = cand.get('index', idx)
            target = candidates.setdefault(c_index, {'index': c_index, 'content': {'role': 'model', 'parts': []}})
            for key in ('finishReason', 'safetyRatings', 'groundingMetadata'):
                if cand.get(key) is not None:
                    target[key] = deepcopy(cand[key])
            content = cand.get('content')
            if isinstance(content, dict):
                if isinstance(content.get('role'), str):
                    target['content']['role'] = content['role']
                out_parts = target['content']['parts']
                for part in content.get('parts') or []:
                    if not isinstance(part, dict):
                        continue
                    if (isinstance(part.get('text'), str) and set(part) <= {'text', 'thought'}
                            and out_parts and isinstance(out_parts[-1], dict)
                            and set(out_parts[-1]) == set(part)
                            and out_parts[-1].get('thought') == part.get('thought')):
                        out_parts[-1]['text'] += part['text']
                    else:
                        out_parts.append(deepcopy(part))
    if candidates:
        body['candidates'] = [candidates[k] for k in sorted(candidates)]
    return body


def _anthropic_has_terminal(events) -> bool:
    for event in events:
        if not isinstance(event, dict):
            continue
        kind = event.get('type')
        if kind in ('message_stop', 'error'):
            return True
        if kind == 'message_delta':
            delta = event.get('delta')
            if isinstance(delta, dict) and delta.get('stop_reason') is not None:
                return True
    return False


def _chat_has_terminal(body: dict[str, Any]) -> bool:
    if body.get('error') is not None:
        return True
    for choice in body.get('choices') or ():
        if isinstance(choice, dict) and choice.get('finish_reason') is not None:
            return True
    return False


def _looks_like_sse(content_type: str | None, text: str) -> bool:
    if 'text/event-stream' in (content_type or '').lower():
        return True
    if not (content_type or '').strip():
        cleaned = text.lstrip('\ufeff')
        for line in cleaned.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
            if not line or line.startswith(':'):
                continue
            return line.startswith(('event:', 'data:', 'id:', 'retry:'))
    return False


def assemble(path, content_type, data):
    text = data.decode('utf-8', errors='replace')
    cleaned = text.lstrip('\ufeff')
    try:
        if not _looks_like_sse(content_type, cleaned):
            parsed = json.loads(cleaned)
            endpoint = urlsplit(path).path
            if is_gemini_generate(endpoint) and isinstance(parsed, list):
                dict_items = [item for item in parsed if isinstance(item, dict)]
                if not dict_items:
                    raise ValueError('empty gemini json array stream')
                body = _gemini_sse(dict_items)
                if len(dict_items) != len(parsed):
                    return Assembled(body=body, raw=text[:MIB], gap='malformed_stream_event')
                return Assembled(body=body)
            return Assembled(body=parsed)
        # SSE data lines form one event, possibly spread over several lines, with CRLF/CR/LF line endings.
        events: list[dict[str, Any]] = []
        lines: list[str] = []
        malformed_events = 0
        for line in cleaned.replace('\r\n', '\n').replace('\r', '\n').split('\n') + ['']:
            if line.startswith(':'):
                continue
            if line.startswith('data:'):
                val = line[5:]
                lines.append(val[1:] if val.startswith(' ') else val)
            elif not line and lines:
                payload = '\n'.join(lines)
                lines = []
                if payload != '[DONE]':
                    try:
                        parsed_event = json.loads(payload)
                    except ValueError:
                        malformed_events += 1
                        continue
                    if isinstance(parsed_event, dict):
                        events.append(parsed_event)
                    else:
                        malformed_events += 1
        if not events:
            raise ValueError('empty stream')
        endpoint = urlsplit(path).path
        gap: str | None = 'malformed_stream_event' if malformed_events else None
        if endpoint.endswith(('/messages', '/messages/count_tokens')):
            body = _anthropic(events)
            if not _anthropic_has_terminal(events):
                gap = gap or 'incomplete_stream'
        elif endpoint.endswith('/responses'):
            final = [e['response'] for e in events if e.get('type') in
                     {'response.completed', 'response.failed', 'response.incomplete'}
                     and isinstance(e.get('response'), dict)]
            if not final:
                raise ValueError('missing final response')
            body = final[-1]
        elif endpoint.endswith('/chat/completions'):
            body = _chat(events)
            if not _chat_has_terminal(body):
                gap = gap or 'incomplete_stream'
        elif is_gemini_generate(endpoint):
            body = _gemini_sse(events)
        else:
            raise ValueError('unknown SSE protocol')
        return Assembled(body=body, raw=text[:MIB] if gap else None, gap=gap)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        return Assembled(raw=text[:MIB], gap='unparsable_stream')


def tokens(path, body):
    def count(value):
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None

    endpoint = urlsplit(path).path
    if is_gemini_generate(endpoint) and isinstance(body, dict):
        meta = body.get('usageMetadata')
        if meta is None and isinstance(body.get('response'), dict):
            meta = body['response'].get('usageMetadata')
        if not isinstance(meta, dict):
            return None, None, None, None, None
        prompt = count(meta.get('promptTokenCount'))
        cached = count(meta.get('cachedContentTokenCount'))
        cand = count(meta.get('candidatesTokenCount'))
        thoughts = count(meta.get('thoughtsTokenCount'))
        if prompt is not None and cached is not None:
            incoming = max(0, prompt - cached)
            written = 0
        else:
            incoming = prompt
            written = None
        if cand is not None or thoughts is not None:
            out_tokens = (cand or 0) + (thoughts or 0)
        else:
            out_tokens = None
        return incoming, out_tokens, cached, written, meta

    usage = body.get('usage') if isinstance(body, dict) else None
    if endpoint.endswith('/messages/count_tokens') and isinstance(body, dict) and usage is None:
        usage = body
    if not isinstance(usage, dict):
        return None, None, None, None, None
    if endpoint.endswith(('/messages', '/messages/count_tokens')):
        value = request_tokens(usage)
        return value.input_tokens, value.output_tokens, value.cache_read_tokens, value.cache_creation_tokens, usage

    if endpoint.endswith('/responses'):
        details = usage.get('input_tokens_details')
        details = details if isinstance(details, dict) else {}
        cached = count(details.get('cached_tokens'))
        if 'cache_write_tokens' in details:
            written = count(details.get('cache_write_tokens'))
        elif cached is not None:
            written = 0
        else:
            written = None
        incoming = count(usage.get('input_tokens'))
        return (max(0, incoming - cached - written) if all(value is not None for value in (incoming, cached, written)) else None,
                count(usage.get('output_tokens')), cached, written, usage)
    details = usage.get('prompt_tokens_details')
    details = details if isinstance(details, dict) else {}
    cached = count(usage.get('prompt_cache_hit_tokens', details.get('cached_tokens')))
    incoming = count(usage.get('prompt_cache_miss_tokens'))
    prompt = count(usage.get('prompt_tokens'))
    written = count(details.get('cache_write_tokens', 0))
    if incoming is None and prompt is not None and cached is not None:
        incoming = max(0, prompt - cached)
    incoming = max(0, incoming - written) if incoming is not None and written is not None else None
    return incoming, count(usage.get('completion_tokens')), cached, written, usage


@dataclass
class Capture:
    route: RouteFile = field(default_factory=RouteFile)
    instance: str = ''
    seq: int = 0
    record_id: int | None = None
    after_record_id: int | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    method: str = 'POST'
    path: str = ''
    kind: str = 'model'
    model: str | None = None
    stream: bool | None = None
    status: int | None = None
    outcome: str = 'completed'
    error: str | None = None
    ttfb_ms: int | None = None
    duration_ms: int | None = None
    request_headers: dict = field(default_factory=dict)
    response_headers: dict | None = None
    skeleton: Any = None
    parts: dict = field(default_factory=dict)
    blobs: dict[str, tuple[str, Any]] = field(default_factory=dict)
    system_blob_hash: str | None = None
    request_bytes: int = 0
    request_sha256: str = ''
    response_body: Any = None
    response_raw: str | None = None
    response_bytes: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    usage: dict | None = None
    translation: dict | None = None
    record_gap: str | None = None
    body_sanitized: bool = False

    def size(self):
        return (len(canonical(self.skeleton)) + len(canonical(self.parts))
                + sum(len(canonical(val)) for _, val in self.blobs.values())
                + len(canonical(self.response_body))
                + len((self.response_raw or '').encode()) + len(canonical(self.request_headers))
                + len(canonical(self.response_headers)) + len(canonical(self.translation)) + 1024)


def build_capture(*, request_body, response_data, decoded_response=None, encoding_gap=False,
                  use_blobs=False, **values):
    capture = Capture(**values)
    # Connectivity probes have no JSON body and are not model exchanges.
    if not request_body and kind_of(capture.path) == 'other':
        return None
    capture.model = capture.route.model
    capture.request_bytes = len(request_body)
    capture.request_sha256 = hashlib.sha256(request_body).hexdigest()
    headers = capture.request_headers
    decoded_request = decode(request_body, headers.get('content-encoding'), max_bytes=16 * MIB)
    try:
        if decoded_request is None:
            capture.record_gap = 'body_encoding_unparsed'
        elif len(decoded_request) > 16 * MIB:
            capture.record_gap = 'request_too_large'
        else:
            body = json.loads(decoded_request)
            if use_blobs:
                (capture.skeleton, capture.parts, capture.blobs,
                 capture.system_blob_hash, sanitized_changed) = split_request_blobs(body, capture.path)
                if sanitized_changed:
                    capture.body_sanitized = True
            else:
                sanitized_body, sanitized_changed = sanitize_payload(body)
                if sanitized_changed:
                    capture.body_sanitized = True
                capture.skeleton, capture.parts = split_request(sanitized_body, capture.path)
            if kind_of(capture.path) == 'other' and len(canonical(body)) > 64 * 1024:
                capture.record_gap = 'request_too_large'
            if isinstance(body, dict):
                model, stream = body.get('model'), body.get('stream')
                if isinstance(model, str):
                    capture.model = model
                if isinstance(stream, bool):
                    capture.stream = stream
                elif urlsplit(capture.path).path.endswith(':streamGenerateContent'):
                    capture.stream = True
                else:
                    capture.stream = None
    except (ValueError, TypeError):
        capture.record_gap = 'unparsable_request'
    if not response_data and capture.error:
        # No response arrived; the recorded transport error already says why.
        return capture
    if encoding_gap:
        capture.response_raw = response_data[:MIB].decode('utf-8', errors='replace')
        capture.record_gap = capture.record_gap or 'body_encoding_unparsed'
        return capture
    if decoded_response is None:
        decoded_response = decode(
            response_data,
            (capture.response_headers or {}).get('content-encoding'),
            max_bytes=16 * MIB,
        )
    if decoded_response is None:
        capture.record_gap = capture.record_gap or 'body_encoding_unparsed'
        capture.response_raw = response_data[:MIB].decode('utf-8', errors='replace')
        return capture
    if len(decoded_response) > 16 * MIB:
        capture.record_gap = capture.record_gap or 'response_too_large'
        return capture
    result = assemble(capture.path, (capture.response_headers or {}).get('content-type'), decoded_response)
    capture.response_body, capture.response_raw = result.body, result.raw
    capture.record_gap = capture.record_gap or result.gap
    if capture.outcome == 'completed' and result.gap == 'incomplete_stream':
        capture.outcome = 'incomplete'
    if (capture.outcome == 'completed' and isinstance(capture.response_body, dict)
            and capture.response_body.get('error') is not None):
        capture.outcome = 'upstream_error'
    (capture.input_tokens, capture.output_tokens, capture.cache_read_tokens, capture.cache_write_tokens,
     capture.usage) = tokens(capture.path, capture.response_body)
    if isinstance(capture.translation, dict) and capture.translation.get('usage_missing') is True:
        # Upstream omitted usage: do not overwrite the initial prompt estimate with wire placeholder 0s.
        est_input = capture.translation.get('start_input_tokens')
        capture.input_tokens = (
            est_input if isinstance(est_input, int) and not isinstance(est_input, bool) and est_input > 0 else None
        )
        capture.output_tokens = None
        capture.cache_read_tokens = None
        capture.cache_write_tokens = None
        usage_meta: dict[str, Any] = {
            'usage_missing': True,
            'estimated': capture.input_tokens is not None,
        }
        if capture.input_tokens is not None:
            usage_meta['input_tokens'] = capture.input_tokens
        capture.usage = usage_meta
    if capture.response_body is not None and len(canonical(capture.response_body)) > 4 * MIB:
        capture.record_gap = 'response_too_large'
        capture.response_body = {key: capture.response_body[key] for key in ('usage', 'stop_reason', 'stop_sequence', 'status')
                                 if key in capture.response_body}
    return capture
