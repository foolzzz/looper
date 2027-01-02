"""``loopercli``: a client of the Looper on this machine, built from its OpenAPI document (RFC ``looper-client-skill``
§6, §12).

It imports the standard library and the version only, so it starts fast and works where Looper's own dependencies are
not installed. Its commands are not written here: ``GET /api/v1/openapi.json`` lists the operations and each becomes a
command, except dashboard-only operations (``x-looper-cli: false``) and those marked ``x-looper-cli-hand``, whose
commands are written below. The token is read from a
private file on every call, goes only to a loopback address and never follows a redirect.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import errno
import getpass
import hashlib
import http.client
import importlib.resources
import ipaddress
import json
import os
import re
import secrets
import shlex
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any

from looper import __version__

DEFAULT_URL = "http://127.0.0.1:8767"
TOKEN_PREFIX = "lpc_"
TIMEOUT_SECONDS = 120  # a request, or one read of a stream (the server sends a heartbeat every 15 s)
API_PREFIX = "/api/v1"
TABLE_COLUMNS = 8
CELL_CHARS = 60
LINE_CHARS = 200
MAX_MESSAGE_CHARS = 32_000  # what chat.send accepts
FOLLOW_SECONDS = 5  # between the polls of chat --follow
WAIT_INTERVAL_SECONDS, WAIT_MIN_INTERVAL_SECONDS = 10, 2
_MAX_CLIENT_FILE_BYTES = 64 * 1024
_LOG_PAGE = 4194304
# Non-blocking, so a FIFO in the file's place can't hang the read before fstat refuses it.
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_CONFIRM, EXIT_UNREACHABLE, EXIT_WAIT_TIMEOUT = 0, 1, 2, 3, 4, 6


class CliError(Exception):
    """Something to say on stderr before exiting with ``code``."""

    code = EXIT_ERROR


class UsageError(CliError):
    code = EXIT_USAGE

    def __init__(self, message: str, usage: str = "") -> None:
        super().__init__(message)
        self.usage = usage


class ClientError(CliError):
    """The client file is missing or unusable."""

    code = EXIT_UNREACHABLE


class Unreachable(CliError):
    """Looper did not answer as a Looper that trusts this token would."""

    code = EXIT_UNREACHABLE


# --- the client file ---


def client_dir(environment: Mapping[str, str]) -> Path:
    """The ``looper`` directory under the configuration base, where the client file is unless one is named."""
    config = environment.get("XDG_CONFIG_HOME")
    home = environment.get("HOME")
    base = Path(config) if config else (Path(home) if home else Path.home()) / ".config"
    return base / "looper"


def client_file(override: str | None = None, environment: Mapping[str, str] | None = None) -> Path:
    """The client file of ``environment`` (this process's by default); ``override`` is ``--client-file``."""
    if override:
        return Path(override).expanduser()
    environment = os.environ if environment is None else environment
    if environment.get("LOOPER_CLIENT_FILE"):
        return Path(environment["LOOPER_CLIENT_FILE"]).expanduser()
    return client_dir(environment) / "client.json"


def check_url(url: str) -> str:
    """``url`` without a trailing ``/``, when it is the address of a Looper on this machine."""
    refusal = ClientError("loopercli talks only to a Looper on this machine: the URL must be a loopback address")
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 (raises ValueError for a bad port)
    except ValueError:
        raise refusal from None
    if parts.scheme not in ("http", "https") or not host or parts.username is not None:
        raise refusal
    if host != "localhost":
        try:
            if not ipaddress.ip_address(host).is_loopback:
                raise refusal
        except ValueError:
            raise refusal from None
    return url.rstrip("/")


def _read_private_if_present(path: Path) -> bytes | None:
    """Read a credential only from the user's own regular file with mode 0600, never a symlink.

    Returns ``None`` if ``path`` does not exist; raises ``ClientError`` if present but unsafe or unreadable.
    """
    unusable = ClientError(f"{path} must be your own regular file with mode 0600 (run: chmod 600 {path})")
    try:
        fd = os.open(path, _READ_FLAGS)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:  # a symlink
            raise unusable from None
        raise ClientError(f"cannot read {path}: {exc.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise unusable
        raw = os.read(fd, _MAX_CLIENT_FILE_BYTES + 1)
    except OSError as exc:
        raise ClientError(f"cannot read {path}: {exc.strerror}") from None
    finally:
        os.close(fd)
    if len(raw) > _MAX_CLIENT_FILE_BYTES:
        raise ClientError(f"{path} is too large for a credential file")
    return raw


def _read_private(path: Path) -> bytes:
    """Read a credential only from the user's own regular file with mode 0600, never a symlink."""
    raw = _read_private_if_present(path)
    if raw is None:
        raise ClientError(f"no {path}: create a token in Settings → API clients, then run: "
                          "loopercli login --url <the dashboard's address>")
    return raw


def read_client(path: Path) -> tuple[str, str]:
    """The ``(url, token)`` of the client file, checked every invocation."""
    raw = _read_private(path)
    try:
        data = json.loads(raw) if len(raw) <= _MAX_CLIENT_FILE_BYTES else None
    except ValueError:
        data = None
    url, token = (data.get("url"), data.get("token")) if isinstance(data, dict) else (None, None)
    if not isinstance(url, str) or not isinstance(token, str):
        raise ClientError(f"{path} is not {{\"url\": ..., \"token\": ...}}: run loopercli login again")
    url = check_url(url)
    if not token.startswith(TOKEN_PREFIX):
        raise ClientError(f"{path} holds no API client token ({TOKEN_PREFIX}…): run loopercli login again")
    return url, token


def write_client(path: Path, url: str, token: str) -> None:
    """Write the client file atomically with mode 0600, creating its directory with mode 0700."""
    parent = path.parent
    os.makedirs(parent, mode=0o700, exist_ok=True)
    temporary = parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    data = (json.dumps({"url": url, "token": token}, indent=2) + "\n").encode("utf-8")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
            while data:
                data = data[os.write(fd, data):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


# --- HTTP ---


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never send a request again: urllib raises ``HTTPError`` with the 3xx status instead."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class Api:
    """The requests to Looper's ``/api/v1``. Every one goes through one opener: no proxy, no redirect."""

    def __init__(self, url: str, token: str, session: str | None = None) -> None:
        self.url = url.rstrip("/")
        self._token = token
        self._session = session
        # The URL is a Looper on this machine; a proxy from the environment must not carry it.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def call(self, method: str, path: str, body: Mapping[str, Any] | None = None,
             *, timeout: float = TIMEOUT_SECONDS) -> tuple[int, dict[str, Any]]:
        """The HTTP status and the JSON object of the answer, for any status."""
        response = self._open(method, path, body, "application/json", timeout=timeout)
        try:
            status, payload = response.status, self._json(response)
        finally:
            response.close()
        return status, payload

    def stream(self, path: str, body: Mapping[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
        """POST ``body`` and yield the ``(event, data)`` of the server-sent events of the answer.

        An answer that is not a stream (an error) is one event ``("answer", <the JSON object>)``.
        """
        response = self._open("POST", path, body, "text/event-stream")
        if response.status == 200 and response.headers.get_content_type() == "text/event-stream":
            return self._events(response)
        try:
            payload = self._json(response)
        finally:
            response.close()
        return iter([("answer", payload)])

    def _open(self, method: str, path: str, body: Mapping[str, Any] | None, accept: str,
              *, timeout: float = TIMEOUT_SECONDS) -> Any:
        headers = {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json", "Accept": accept}
        if self._session:
            headers["X-Looper-Session"] = self._session
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
        try:
            response = self._opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:  # a non-2xx answer; it reads like a response
            response = exc
        except (OSError, http.client.HTTPException) as exc:
            raise self._unreachable(exc) from None
        status = response.status
        if 300 <= status < 400:
            response.close()
            raise Unreachable(f"Looper at {self.url} answered a redirect ({status}); loopercli does not follow "
                              f"redirects, so the token never leaves {self.url}")
        if status == 401:
            response.close()
            raise Unreachable("Looper refused the token (revoked?): create a new one in Settings → API clients "
                              "and run loopercli login")
        return response

    def _json(self, response: Any) -> dict[str, Any]:
        try:
            payload = json.loads(response.read())
        except (OSError, http.client.HTTPException) as exc:
            raise self._unreachable(exc) from None
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise Unreachable(f"Looper at {self.url} answered HTTP {response.status} without a JSON object; "
                              "is that a Looper?")
        return payload

    def _events(self, response: Any) -> Iterator[tuple[str, dict[str, Any]]]:
        self.last_stream_event_id: str | None = None
        self.last_stream_truncated: bool = False
        event, data, pending_id = "message", [], None
        try:
            with contextlib.closing(response):
                for raw in response:
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if not line:
                        if data:
                            if pending_id is not None:
                                self.last_stream_event_id = pending_id
                            yield event, _event_data("\n".join(data))
                        event, data, pending_id = "message", [], None
                    elif not line.startswith(":"):
                        name, _, value = line.partition(":")
                        value = value[1:] if value.startswith(" ") else value
                        if name == "event":
                            event = value
                        elif name == "data":
                            data.append(value)
                        elif name == "id":
                            pending_id = value
                if data or pending_id is not None or event != "message":
                    self.last_stream_truncated = True
        except (OSError, http.client.HTTPException) as exc:
            raise self._unreachable(exc) from None

    def _unreachable(self, exc: Exception) -> Unreachable:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if isinstance(reason, TimeoutError):
            reason = "timed out"
        return Unreachable(f"cannot reach Looper at {self.url} ({reason}); is looper serve running?")


def _event_data(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except ValueError:
        return {"text": text}
    return value if isinstance(value, dict) else {"data": value}


# --- the answers ---


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _is_scalar(value: Any) -> bool:
    return not isinstance(value, (dict, list))


def _cell(value: Any, named: bool) -> str:
    text = "" if named and value is None else str(value)
    return _clip(text.replace("\n", " "), CELL_CHARS)


def _table(rows: list[dict[str, Any]], columns: Sequence[str] | None = None, indent: str = "  ") -> list[str]:
    """``rows`` as aligned lines; without ``columns``, the scalar keys of the first row (at most ``TABLE_COLUMNS``)."""
    named = columns is not None
    if columns is None:
        columns = [key for key, value in rows[0].items() if _is_scalar(value)][:TABLE_COLUMNS]
    if not columns:
        return []
    cells = [[_cell(row.get(column, ""), named) for column in columns] for row in rows]
    widths = [max(len(column), *(len(row[i]) for row in cells)) for i, column in enumerate(columns)]
    lines = ["  ".join(text.ljust(width) for text, width in zip(row, widths)).rstrip() for row in (columns, *cells)]
    return [indent + line for line in lines]


def _ok_blocks(answer: Mapping[str, Any]) -> list[str]:
    result = answer.get("result")
    blocks: list[str] = []
    if isinstance(result, dict):
        lines = [f"{key}: {value}" for key, value in result.items() if _is_scalar(value)]
        for key, value in result.items():
            if _is_scalar(value):
                continue
            if key == "plan" and "import_id" in result:
                # Keep every import change, missing credential and migration note visible.
                lines.append(f"{key}: " + json.dumps(value, ensure_ascii=False, indent=2))
                continue
            table = _table(value) if isinstance(value, list) and value and all(
                isinstance(item, dict) for item in value) else []
            if table:
                lines += [f"{key}:", *table]
                if key == "runs":
                    lines += [f"  {item['run_id']} log: " + json.dumps(item["log"], ensure_ascii=False)
                              for item in value if item.get("run_id") and isinstance(item.get("log"), dict)]
            else:
                lines.append(f"{key}: " + _clip(json.dumps(value, ensure_ascii=False), LINE_CHARS))
        if lines:
            blocks.append("\n".join(lines))
    else:
        blocks.append(json.dumps(result, ensure_ascii=False, indent=2))
    notes = answer.get("notes")
    blocks += [str(note) for note in notes] if isinstance(notes, list) else []
    return blocks


def render(answer: Mapping[str, Any], session: str | None = None) -> None:
    """Print an answer for a person: ``ok`` and ``needs_confirmation`` on stdout, ``error`` on stderr."""
    status = answer.get("status")
    if status == "ok":
        blocks = _ok_blocks(answer)
        if blocks:
            print("\n\n".join(blocks))
    elif status == "needs_confirmation":
        # A confirmation belongs to its session: the printed command must name it, or copying it fails.
        flag = f"--session {shlex.quote(session)} " if session else ""
        print(f"{answer.get('impact', '')}\n"
              f"Confirm with: loopercli {flag}confirm {answer.get('confirmation_id')}\n"
              f"(expires in {answer.get('expires_in_seconds')} s; same client and session)")
    elif status == "pending_operator":
        shown = answer.get("shown")
        header = "\n".join(str(line) for line in shown) if isinstance(shown, list) and shown else ""
        if header:
            print(header)
        print(f"Pending operator confirmation: {answer.get('request_id')}\n"
              f"Check status with: loopercli client-requests status --request-id {answer.get('request_id')}\n"
              f"(expires at {answer.get('expires_at')}; only the operator can confirm)")
    else:
        error = answer.get("error")
        error = error if isinstance(error, dict) else {}
        _print_error(f"{error.get('code', 'unknown')}: {error.get('message', json.dumps(answer, ensure_ascii=False))}")


def finish(status: int, answer: Mapping[str, Any], as_json: bool, session: str | None = None) -> int:
    """Print the answer and give the exit code it decides."""
    if as_json:
        print(json.dumps(answer, ensure_ascii=False, indent=2))
    else:
        render(answer if "status" in answer else {
            "status": "error", "error": {"code": "unavailable", "message": f"HTTP {status}"}}, session)
    kind = answer.get("status")
    if kind == "ok":
        return EXIT_OK
    return EXIT_CONFIRM if kind in ("needs_confirmation", "pending_operator") else EXIT_ERROR


# --- the commands ---


@dataclass
class Context:
    client_file: Path
    session: str | None
    as_json: bool
    _api: Api | None = field(default=None, repr=False)
    operator: bool = False
    explicit_client_file: bool = False

    def api(self) -> Api:
        if self._api is None:
            url, token = read_client(self.client_file)
            self._api = Api(url, token, self.session)
        return self._api


def _print_error(message: str) -> None:
    # An argument the user mistook for an option's value may be a token; do not echo it.
    print("error: " + re.sub(rf"{TOKEN_PREFIX}[A-Za-z0-9_-]+", f"{TOKEN_PREFIX}…", message), file=sys.stderr)


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:  # type: ignore[override]
        # An argument the user mistook for an option's value may be a token; do not echo it.
        if self.prog.startswith(("loopercli auth", "loopercli clients")):
            raise UsageError("invalid credential arguments; tokens and passwords are read privately, never as arguments",
                             self.format_usage())
        raise UsageError(re.sub(rf"{TOKEN_PREFIX}[A-Za-z0-9_-]+", f"{TOKEN_PREFIX}…", message), self.format_usage())


@dataclass(frozen=True)
class HandCommand:
    name: str
    help: str
    add: Callable[[Parser], Any]
    run: Callable[[argparse.Namespace, Context], int]


def _read_token() -> str:
    if sys.stdin.isatty():
        return getpass.getpass("API client token: ").strip()
    return sys.stdin.readline().strip()


def _login_arguments(parser: Parser) -> None:
    parser.add_argument("--url", default=DEFAULT_URL, help="the address of the dashboard (default: %(default)s)")
    parser.add_argument("--local", action="store_true",
                        help="make this machine's own API client token from the server's runtime root, "
                             "instead of reading one")
    parser.add_argument("--runtime-root", default=None, metavar="PATH",
                        help="with --local: the server's state directory (default ~/.looper)")
    parser.add_argument("--force", action="store_true", help="with --local: replace an existing client file")


def login_local(runtime_root: Path, client_path: Path, *, force: bool = False) -> str:
    """Make an API client for this machine on the server that holds ``runtime_root`` and save its token (0600) to
    ``client_path``. The operator token is only sent, over loopback, to the server whose address that root names, and
    is never written to the client file. An existing client file is kept unless ``force``."""
    from looper.agents import operator_auth, server_address

    if client_path.exists() and not force:
        return f"{client_path} exists; kept (loopercli login --local --force replaces it)"
    try:
        host, port = server_address.read(runtime_root)
        operator = operator_auth.load_token(runtime_root)
    except (OSError, ValueError, operator_auth.OperatorTokenError) as exc:
        raise ClientError(f"cannot read the server's address or token in {runtime_root}: {exc}") from None
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    url = check_url(f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}")
    api = Api(url, operator)
    name = "loopercli local"
    for _ in range(2):
        status, answer = api.call("POST", f"{API_PREFIX}/clients/create", {"name": name})
        if status != 409:
            break
        name = f"loopercli local {secrets.token_hex(3)}"
    result = answer.get("result") if isinstance(answer.get("result"), dict) else {}
    token = result.get("token")
    if status != 200 or answer.get("status") != "ok" or not isinstance(token, str):
        error = answer.get("error") if isinstance(answer.get("error"), dict) else {}
        raise Unreachable(f"Looper at {url} did not make a client: {error.get('message') or f'HTTP {status}'}")
    # The token is checked before it is saved, as `loopercli login` does.
    status, answer = Api(url, token).call("GET", f"{API_PREFIX}/whoami")
    if status != 200 or (answer.get("result") or {}).get("principal") != "client":
        raise Unreachable(f"Looper at {url} did not accept the new client's token")
    write_client(client_path, url, token)
    return f'signed in as API client "{name}"; wrote {client_path}'


def _login(args: argparse.Namespace, ctx: Context) -> int:
    if args.local:
        from looper.ops_config import runtime_root

        root, _ = runtime_root(args.runtime_root)
        print(login_local(root, ctx.client_file, force=args.force))
        return EXIT_OK
    try:
        url = check_url(args.url)
    except ClientError as exc:
        raise UsageError(str(exc)) from None
    token = _read_token()
    if not token.startswith(TOKEN_PREFIX):
        raise UsageError(f"an API client token starts with {TOKEN_PREFIX}: create one in Settings → API clients; "
                         "it is read from stdin (or a prompt), never from an argument")
    status, answer = Api(url, token, ctx.session).call("GET", f"{API_PREFIX}/whoami")
    result = answer.get("result") if isinstance(answer.get("result"), dict) else {}
    if status != 200 or answer.get("status") != "ok":
        error = answer.get("error") if isinstance(answer.get("error"), dict) else {}
        raise Unreachable(f"Looper at {url} did not accept the token: {error.get('message') or f'HTTP {status}'}")
    client = result.get("client")
    if result.get("principal") != "client" or not isinstance(client, dict):
        raise Unreachable(f"Looper at {url} does not know that token as an API client's")
    write_client(ctx.client_file, url, token)
    print(f'signed in as API client "{client.get("name")}"; wrote {ctx.client_file}')
    return EXIT_OK


def _confirm_arguments(parser: Parser) -> None:
    parser.add_argument("confirmation_id", metavar="ID", help="the id a call answered needs_confirmation with")
    _operator_arguments(parser)


def _confirm(args: argparse.Namespace, ctx: Context) -> int:
    status, answer = ctx.api().call("POST", f"{API_PREFIX}/confirm", {"confirmation_id": args.confirmation_id})
    return finish(status, answer, ctx.as_json, ctx.session)


def _online_operation(ctx: Context, name: str) -> Generated:
    """Resolve even hand-written convenience commands through the running service's OpenAPI document."""
    head, _, tail = name.replace("_", "-").partition(".")
    for command, sub, _, _, operation in generated_operations(_fetch_document(ctx)):
        if (command, sub) == (head, tail):
            return operation
    raise UsageError(f"this Looper version has no {name} operation; upgrade the service")


_OPERATOR_TOKEN_HELP = (
    "operator token file (0600); '-' reads one line from stdin "
    "(default: $LOOPER_OPERATOR_TOKEN_FILE, ~/.looper/operator-token, or stdin)"
)


def _default_operator_token_path() -> Path:
    if root := os.environ.get("LOOPER_RUNTIME_ROOT"):
        return Path(root).expanduser() / "operator-token"
    return Path.home() / ".looper" / "operator-token"


def _uses_stdin_payload_args(args: argparse.Namespace) -> bool:
    values = vars(args)
    if values.get("body") == "-":
        return True
    return any(key.endswith("__file") and value == "-" for key, value in values.items())


def _uses_stdin_payload_argv(argv: Sequence[str]) -> bool:
    for idx, part in enumerate(argv):
        if part == "--body" and idx + 1 < len(argv) and argv[idx + 1] == "-":
            return True
        if part == "--body=-":
            return True
        if part.startswith("--") and part.endswith("-file") and part != "--operator-token-file":
            if idx + 1 < len(argv) and argv[idx + 1] == "-":
                return True
        if part.startswith("--") and not part.startswith("--operator-token-file=") and part.endswith("-file=-"):
            return True
    return False


def _operator_arguments(parser: Parser) -> None:
    parser.add_argument("--url", default=DEFAULT_URL, help="the running service's loopback address")
    parser.add_argument("--operator-token-file", default=None, metavar="PATH", help=_OPERATOR_TOKEN_HELP)


def _auth_arguments(parser: Parser) -> None:
    commands = parser.add_subparsers(dest="auth_command", required=True)
    for name in ("set-password", "clear-password", "sign-out-everywhere"):
        sub = commands.add_parser(name)
        _operator_arguments(sub)
        if name == "set-password":
            sub.add_argument("--user", default="admin")


def _read_operator_token_bytes(raw: bytes) -> str:
    try:
        return raw.decode().strip()
    except UnicodeError:
        raise ClientError("the operator token file is not UTF-8") from None


def _discover_operator_token() -> str | None:
    """Resolve an operator token non-interactively from $LOOPER_OPERATOR_TOKEN_FILE or ~/.looper/operator-token."""
    if env_path := os.environ.get("LOOPER_OPERATOR_TOKEN_FILE"):
        return _read_operator_token_bytes(_read_private(Path(env_path).expanduser()))
    raw = _read_private_if_present(_default_operator_token_path())
    return None if raw is None else _read_operator_token_bytes(raw)


def _use_operator(args: argparse.Namespace, ctx: Context, *, stdin_payload: bool = False) -> None:
    raw_url = getattr(args, "_operator_url", None) or getattr(args, "url", DEFAULT_URL)
    url = check_url(raw_url)
    explicit = getattr(args, "operator_token_file", None)
    uses_stdin_payload = stdin_payload or _uses_stdin_payload_args(args)
    if explicit == "-":
        if uses_stdin_payload:
            raise UsageError("cannot read both --operator-token-file and --body/-file from stdin ('-')")
        token = (getpass.getpass("Operator token: ") if sys.stdin.isatty() else sys.stdin.readline()).strip()
    elif explicit is not None:
        token = _read_operator_token_bytes(_read_private(Path(explicit).expanduser()))
    else:
        discovered = _discover_operator_token()
        if discovered is not None:
            token = discovered
        else:
            if uses_stdin_payload:
                raise UsageError(
                    "operator token not found at ~/.looper/operator-token and stdin is already used by --body/-file; "
                    "pass --operator-token-file PATH or set LOOPER_OPERATOR_TOKEN_FILE"
                )
            token = (getpass.getpass("Operator token: ") if sys.stdin.isatty() else sys.stdin.readline()).strip()
    if not token or token.startswith(TOKEN_PREFIX) or any(char.isspace() for char in token):
        raise UsageError("an operator token is required; an API client token cannot manage credentials")
    # This Context lives only for this invocation; never write operator credentials to client.json.
    ctx._api = Api(url, token, ctx.session)
    ctx.operator = True


def _auth(args: argparse.Namespace, ctx: Context) -> int:
    _use_operator(args, ctx)
    body = {}
    if args.auth_command == "set-password":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                password = getpass.getpass("New password: ")
                if getpass.getpass("Repeat it: ") != password:
                    raise UsageError("the passwords differ; nothing changed")
        except (getpass.GetPassWarning, EOFError):
            raise UsageError("password input needs a terminal with echo disabled; nothing changed") from None
        body = {"user": args.user, "password": password}
    op = _online_operation(ctx, "auth." + args.auth_command.replace("-", "_"))
    status, answer = ctx.api().call(op.method, op.path, body)
    return finish(status, answer, ctx.as_json, ctx.session)


def _clients_arguments(parser: Parser) -> None:
    commands = parser.add_subparsers(dest="clients_command", required=True)
    for action, field_name in (("list", None), ("create", "name"), ("revoke", "client_id")):
        sub = commands.add_parser(action)
        _operator_arguments(sub)
        sub.add_argument("--body", metavar="PATH", default=argparse.SUPPRESS,
                         help="a JSON object (file, or '-' for stdin) used as the base; options override its keys")
        if field_name:
            _add_property(sub, field_name, {"type": "string"})


def _clients(args: argparse.Namespace, ctx: Context) -> int:
    _use_operator(args, ctx)
    args._generated = _online_operation(ctx, "clients." + args.clients_command)
    return _run_generated(args, ctx)


def _doctor_arguments(parser: Parser) -> None:
    _operator_arguments(parser)  # the self checks read the server's settings: an API client may not run them


def _doctor(args: argparse.Namespace, ctx: Context) -> int:
    if not ctx.operator:
        _use_operator(args, ctx)
    op = _online_operation(ctx, "system.check")
    status, answer = ctx.api().call(op.method, op.path, {})
    code = finish(status, answer, ctx.as_json, ctx.session)
    if code == EXIT_OK and any(check.get("status") == "fail"
                               for check in answer.get("result", {}).get("checks", [])):
        return EXIT_ERROR
    return code


def _system_arguments(parser: Parser) -> Any:
    commands = parser.add_subparsers(dest="system_command", required=True)
    health = commands.add_parser("health",
        help="Read the server's liveness; a degraded start prints the database outage and the recovery hint")
    health.add_argument("--url", default=DEFAULT_URL, help="the running service's loopback address (default: %(default)s)")
    # OpenAPI may add subcommands (overview, status, drain, ...) while health keeps its hand-written parser.
    return commands


def _system(args: argparse.Namespace, ctx: Context) -> int:
    # The degraded liveness route answers without a credential; when a client file exists, send its token so the
    # same command also reads the full liveness projection of a healthy server.
    from looper.agents.degraded import HEALTH_PATH, describe_degraded_health, is_degraded_health

    url = check_url(args.url)
    token = ""
    try:
        _, token = read_client(ctx.client_file)
    except CliError:
        pass
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url + HEALTH_PATH, data=b"{}", headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            status_code, payload = response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        status_code = exc.code
        try:
            payload = json.loads(exc.read())
        except ValueError:
            payload = None
    except (OSError, http.client.HTTPException) as exc:
        raise Unreachable(f"Looper at {url} did not answer: {exc}") from None
    if not isinstance(payload, dict):
        raise Unreachable(f"Looper at {url} answered HTTP {status_code} without a JSON object; is that a Looper?")
    if ctx.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    if is_degraded_health(payload):
        if not ctx.as_json:
            lines = describe_degraded_health(payload)
            print("state      " + lines[0])
            for line in lines[1:]:
                print("           " + line)
        # The process answers but the service is not healthy: a non-zero exit lets scripts and monitors notice.
        return EXIT_ERROR
    if payload.get("status") == "ok":
        if not ctx.as_json:
            result = payload.get("result", payload)
            scheduler = result.get("scheduler") or {}
            print(f"state      running; scheduler running={scheduler.get('running')}; version={result.get('version', '?')}")
        return EXIT_OK
    if not ctx.as_json:
        raise Unreachable(
            f"Looper at {url} answered HTTP {status_code}: run this on the server's machine or sign in to the "
            "dashboard for the full liveness projection")
    return EXIT_ERROR


def _config_arguments(parser: Parser) -> Any:
    commands = parser.add_subparsers(dest="config_command", required=True)
    export = commands.add_parser(
        "export", help="Export configuration as JSON to a file or stdout")
    export.add_argument("file", help="destination JSON file ('-' writes stdout)")
    export.add_argument("--include-projects", action="store_true")
    export.add_argument("--include-secrets", action="store_true")
    _operator_arguments(export)
    import_ = commands.add_parser(
        "import", help="Preview configuration; request confirmation to apply, or cancel")
    import_.add_argument("file", nargs="?", help="configuration JSON file ('-' reads stdin); preview only")
    _operator_arguments(import_)
    actions = import_.add_mutually_exclusive_group()
    actions.add_argument("--apply", metavar="IMPORT_ID", help="request confirmation to apply a staged import")
    actions.add_argument("--cancel", metavar="IMPORT_ID", help="cancel a staged import")
    return commands  # OpenAPI may add subcommands while export/import keep their existing parsers.


def _config(args: argparse.Namespace, ctx: Context) -> int:
    # Export and import carry the whole configuration (secrets included): the operator's, not an API client's.
    if not ctx.operator:
        _use_operator(args, ctx)
    if args.config_command == "export":
        name = "config.export"
        body = {"include_projects": args.include_projects, "include_secrets": args.include_secrets}
    elif args.apply or args.cancel:
        if args.file:
            raise UsageError("use either FILE to preview, --apply IMPORT_ID or --cancel IMPORT_ID")
        name = "config.import_apply" if args.apply else "config.import_cancel"
        body = {"import_id": args.apply or args.cancel}
    else:
        if not args.file:
            raise UsageError("config import needs FILE to preview, --apply IMPORT_ID or --cancel IMPORT_ID")
        try:
            document = json.loads(_read_text(args.file, "config import"))
        except ValueError:
            raise UsageError("the configuration file must contain a JSON object") from None
        if not isinstance(document, dict):
            raise UsageError("the configuration file must contain a JSON object")
        name, body = "config.import_preview", {"document": document}
    op = _online_operation(ctx, name)
    status, answer = ctx.api().call(op.method, op.path, body)
    if args.config_command != "export" or answer.get("status") != "ok":
        return finish(status, answer, ctx.as_json, ctx.session)
    raw = json.dumps(answer["result"]["document"], ensure_ascii=False, indent=2) + "\n"
    if args.file == "-":
        print(raw, end="")
        return EXIT_OK
    destination = Path(args.file)
    # Exports may contain secrets. Exclusive creation avoids overwriting files or following symlinks.
    try:
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        raise UsageError(f"cannot write the export file: {exc.strerror}") from None
    try:
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except OSError:
            os.close(fd)
            raise
        with handle:
            handle.write(raw)
    except (OSError, UnicodeError) as exc:
        destination.unlink(missing_ok=True)
        raise UsageError(f"cannot write the export file: {getattr(exc, 'strerror', None) or exc}") from None
    return finish(status, {"status": "ok", "result": {"path": str(destination)}}, ctx.as_json, ctx.session)


def _llm_requests_arguments(parser: Parser) -> Any:
    commands = parser.add_subparsers(dest="llm_requests_command", required=True)
    export = commands.add_parser("export", help="Export complete recorded model requests as JSONL")
    scope = export.add_mutually_exclusive_group()
    scope.add_argument("--task", dest="task_id", metavar="ID")
    scope.add_argument("--agent", dest="agent_id", metavar="ID")
    scope.add_argument("--record", dest="record_id", type=int, metavar="ID")
    export.add_argument("--since", help="include requests started at or after this timestamp")
    export.add_argument("--until", help="include requests started before this timestamp")
    export.add_argument("--out", required=True, metavar="FILE", help="destination JSONL file ('-' writes stdout)")
    _operator_arguments(export)
    return commands


def _gateway_env_arguments(parser: Parser) -> None:
    parser.description = 'Run eval "$(loopercli gateway-env --alias NAME)" before starting claude.'
    parser.add_argument("--alias", required=True, help="the configured local gateway model alias")
    _operator_arguments(parser)


def _gateway_env(args: argparse.Namespace, ctx: Context) -> int:
    _use_operator(args, ctx)
    status, answer = ctx.api().call("POST", f"{API_PREFIX}/gateway/get", {})
    if status != 200 or answer.get("status") != "ok":
        return finish(status, answer, ctx.as_json, ctx.session)
    settings = answer.get("result")
    if not isinstance(settings, dict):
        raise Unreachable("Looper returned invalid local gateway settings")
    if not settings.get("enabled") or not settings.get("url"):
        raise UsageError("the local gateway is not enabled; enable it in Settings → Local gateway")
    if not any(row.get("alias") == args.alias for row in _rows(settings.get("aliases"))):
        raise UsageError("the alias is not configured; add it in Settings → Local gateway")
    status, answer = ctx.api().call("POST", f"{API_PREFIX}/gateway/key_reveal", {})
    if status != 200 or answer.get("status") != "ok":
        return finish(status, answer, ctx.as_json, ctx.session)
    result = answer.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("key"), str) or not result["key"]:
        raise Unreachable("Looper returned an invalid local gateway key")
    from looper.gateway_env import gateway_environment

    print(gateway_environment(settings["url"], args.alias, result["key"]))
    return EXIT_OK


def _llm_requests(args: argparse.Namespace, ctx: Context) -> int:
    filters = {key: getattr(args, key) for key in ("task_id", "agent_id", "record_id", "since", "until")
               if getattr(args, key) is not None}
    if not any(key in filters for key in ("task_id", "agent_id", "record_id", "since")):
        raise UsageError("provide --task, --agent, --record or --since")
    _use_operator(args, ctx)
    destination = None if args.out == "-" else Path(args.out)
    handle = sys.stdout
    if destination is not None:
        try:
            # Request bodies contain secrets. Never overwrite an existing file or follow a symlink.
            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                handle = os.fdopen(fd, "w", encoding="utf-8")
            except OSError:
                os.close(fd)
                destination.unlink(missing_ok=True)
                raise
        except OSError as exc:
            raise UsageError(f"cannot write the export file: {exc.strerror}") from None
    completed = False
    try:
        header = {"type": "llmrec_export", "format": 1,
                  "exported_at": datetime.now(timezone.utc).isoformat(), "filter": filters,
                  "redaction": "header values outside the allowlist are never stored; "
                               "bodies are complete unless record_gap says otherwise"}
        handle.write(json.dumps(header, ensure_ascii=False, separators=(",", ":")) + "\n")
        count, after_id = 0, None
        while True:
            body = {**filters, "limit": 50, **({"after_id": after_id} if after_id is not None else {})}
            status, answer = ctx.api().call("POST", f"{API_PREFIX}/llm_requests/export", body)
            if status != 200 or answer.get("status") != "ok":
                # Keep stdout valid JSONL even when the caller requested --json.
                return finish(status, answer, False, ctx.session)
            result = answer.get("result")
            requests = result.get("requests") if isinstance(result, dict) else None
            if not isinstance(requests, list) or not all(isinstance(row, dict) for row in requests):
                raise Unreachable("Looper returned an invalid model request export page")
            for request in requests:
                handle.write(json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n")
                count += 1
            cursor = result.get("next_after_id")
            if cursor is None:
                break
            if type(cursor) is not int or cursor <= (after_id or 0):
                raise Unreachable("Looper returned an invalid model request export cursor")
            after_id = cursor
        handle.flush()
        completed = True
        print(f"Exported {count} model requests", file=sys.stderr)
        return EXIT_OK
    except (OSError, UnicodeError) as exc:
        raise UsageError(f"cannot write the export file: {getattr(exc, 'strerror', None) or exc}") from None
    finally:
        if destination is not None:
            try:
                handle.close()
            finally:
                if not completed:
                    destination.unlink(missing_ok=True)


# --- chat ---


@dataclass
class Turn:
    """What one message to the Manager came to."""

    conversation_id: str | None
    message_id: str | None = None
    reply: str | None = None
    outcome: str = "incomplete"
    code: int = EXIT_OK


def _chat_arguments(parser: Parser) -> None:
    parser.add_argument("message", metavar="MESSAGE", nargs="?", help="what to say ('-' reads stdin)")
    parser.add_argument("--file", metavar="PATH", help="say the content of a file ('-' reads stdin)")
    parser.add_argument("--conversation", metavar="ID", help="continue this conversation (it is printed on stderr)")
    parser.add_argument("--manager", metavar="ID", help="talk to this Manager")
    parser.add_argument("--language", choices=("zh", "en"), help="the language of the Manager's reply")
    parser.add_argument("--read", action="store_true", help="print the messages of --conversation instead of sending")
    parser.add_argument("--after", metavar="MESSAGE_ID", help="with --read: only the messages after this one")
    parser.add_argument("--list", action="store_true", help="list your conversations")
    parser.add_argument("--follow", action="store_true",
                        help="after sending or --read, keep printing new messages until Ctrl-C")


def _chat_text(args: argparse.Namespace) -> str | None:
    """The text to send; ``None`` when the user types it in a prompt."""
    if args.file is not None:
        text = _read_text(args.file, "--file")
    elif args.message == "-":
        text = _read_text("-", "message")
    elif args.message is not None:
        text = args.message
    elif sys.stdin.isatty():
        return None
    else:
        text = _read_text("-", "message")
    if not text.strip():
        raise UsageError("the message is empty")
    if len(text) > MAX_MESSAGE_CHARS:
        raise UsageError(f"the message has {len(text)} characters; at most {MAX_MESSAGE_CHARS}: "
                         "summarise it and point to the files")
    return text


def _answer_error(answer: Mapping[str, Any], status: int) -> CliError:
    error = answer.get("error")
    error = error if isinstance(error, dict) else {}
    return CliError(f"{error.get('code', 'unavailable')}: {error.get('message') or f'HTTP {status}'}")


def _send(args: argparse.Namespace, ctx: Context, text: str, conversation_id: str | None) -> Turn:
    """Send ``text`` and print the Manager's reply as it streams in."""
    body: dict[str, Any] = {"text": text}
    for key, value in (("conversation_id", conversation_id), ("manager_id", args.manager),
                       ("language", args.language)):
        if value:
            body[key] = value
    turn = Turn(conversation_id)
    printed = ""
    quiet = ctx.as_json
    events = ctx.api().stream(f"{API_PREFIX}/chat/send", body)
    try:
        for event, data in events:
            if event == "answer":  # the server answered an error instead of a stream
                turn.outcome, turn.code = "error", finish(0, data, ctx.as_json, ctx.session)
                return turn
            if event == "accepted":
                turn.conversation_id = data.get("conversation_id") or turn.conversation_id
                turn.message_id = data.get("message_id")
                print(f"conversation: {turn.conversation_id}", file=sys.stderr, flush=True)
            elif event == "delta":
                chunk = str(data.get("text", ""))
                printed += chunk
                if not quiet:
                    sys.stdout.write(chunk)
                    sys.stdout.flush()
            elif event == "status":
                if not quiet:
                    print(f"[{data.get('label', '')}]", file=sys.stderr, flush=True)
            elif event == "final":
                turn.reply = str(data.get("text", ""))
                turn.outcome = str(data.get("outcome") or "answered")
                turn.code = EXIT_ERROR if turn.outcome == "failed" else EXIT_OK
                if not quiet:
                    # Looper may append its own blocks after the Manager's words (a confirmation request).
                    rest = turn.reply[len(printed):] if turn.reply.startswith(printed) else "\n" + turn.reply
                    print(rest)
                return turn
            elif event == "timeout":
                turn.outcome = "timeout"
                if not quiet:
                    if printed:
                        print()
                    print(data.get("message", "the reply is still being written"), file=sys.stderr)
                return turn
    except KeyboardInterrupt as exc:
        exc.turn = turn
        raise
    finally:
        close = getattr(events, "close", None)
        if close is not None:
            close()
    if not quiet and printed:
        print()
    _print_error("the stream ended without a reply; read it later with: "
                 f"loopercli chat --conversation {turn.conversation_id} --read")
    turn.code = EXIT_ERROR
    return turn


def _print_turn(turn: Turn) -> None:
    print(json.dumps({"conversation_id": turn.conversation_id, "message_id": turn.message_id, "reply": turn.reply,
                      "outcome": turn.outcome}, ensure_ascii=False, indent=2))


class _Messages:
    """Prints messages as ``--read`` shows them, a blank line between."""

    def __init__(self, as_json: bool) -> None:
        self.as_json, self.shown = as_json, 0

    def show(self, message: Mapping[str, Any]) -> None:
        if self.as_json:
            print(json.dumps(message, ensure_ascii=False))
        else:
            if self.shown:
                print()
            print(f"{message.get('role')} · {message.get('created_at')}")
            print(message.get("content", ""))
        self.shown += 1
        sys.stdout.flush()


def _pages(ctx: Context, conversation_id: str, after: str | None) -> Iterator[Mapping[str, Any]]:
    """The pages of a conversation after a cursor, following the server's cursor while it has more."""
    while True:
        body = {"conversation_id": conversation_id, **({"after": after} if after else {})}
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/chat/messages", body)
        page = answer.get("result")
        if answer.get("status") != "ok" or not isinstance(page, dict):
            raise _answer_error(answer, status)
        yield page
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not cursor or cursor == after:
            return
        after = cursor


def _chat_read(args: argparse.Namespace, ctx: Context) -> int:
    messages = _Messages(ctx.as_json)
    collected: list[Any] = []
    manager_id, cursor = None, args.after
    for page in _pages(ctx, args.conversation, args.after):
        manager_id = page.get("manager_id", manager_id)
        cursor = page.get("next_cursor") or cursor
        for message in page.get("messages") or []:
            if ctx.as_json:
                collected.append(message)
            else:
                messages.show(message)
    if ctx.as_json:
        print(json.dumps({"conversation_id": args.conversation, "manager_id": manager_id, "messages": collected,
                          "next_cursor": cursor}, ensure_ascii=False, indent=2))
    if args.follow:
        return _follow(ctx, args.conversation, cursor, None, _Messages(ctx.as_json))
    return EXIT_OK


def _follow(ctx: Context, conversation_id: str, cursor: str | None, skip: str | None, messages: _Messages) -> int:
    """Print the new messages of a conversation every few seconds until Ctrl-C.

    ``skip`` is a reply already printed from a stream: the first assistant message with that content is not shown again.
    """
    try:
        while True:
            time.sleep(FOLLOW_SECONDS)
            for page in _pages(ctx, conversation_id, cursor):
                for message in page.get("messages") or []:
                    if skip is not None and message.get("role") == "assistant" and message.get("content") == skip:
                        skip = None
                        continue
                    messages.show(message)
                cursor = page.get("next_cursor") or cursor
    except KeyboardInterrupt:
        return EXIT_OK


def _chat_list(ctx: Context) -> int:
    status, answer = ctx.api().call("POST", f"{API_PREFIX}/chat/conversations", {})
    if ctx.as_json or answer.get("status") != "ok":
        return finish(status, answer, ctx.as_json, ctx.session)
    result = answer.get("result")
    rows = result.get("conversations") if isinstance(result, dict) else None
    if rows:
        print("\n".join(_table(rows, ("conversation_id", "manager_id", "last_message_at", "last_content"), "")))
    else:
        print("no conversations")
    return EXIT_OK


def _chat_interactive(args: argparse.Namespace, ctx: Context) -> int:
    conversation_id = args.conversation
    while True:
        print("> ", end="", file=sys.stderr, flush=True)
        try:
            line = input().strip()
        except EOFError:
            print(file=sys.stderr)
            return EXIT_OK
        except KeyboardInterrupt:
            print(file=sys.stderr)
            return EXIT_OK
        if not line:
            continue
        if len(line) > MAX_MESSAGE_CHARS:
            _print_error(f"the message has {len(line)} characters; at most {MAX_MESSAGE_CHARS}: "
                         "summarise it and point to the files")
            continue
        try:
            turn = _send(args, ctx, line, conversation_id)
        except KeyboardInterrupt as exc:
            turn = getattr(exc, "turn", None)
            if turn is not None:
                conversation_id = turn.conversation_id or conversation_id
            print(file=sys.stderr)
            where = f" --conversation {conversation_id} --read" if conversation_id else ""
            print(f"(stopped reading; the reply is still saved: loopercli chat{where})", file=sys.stderr)
            continue
        conversation_id = turn.conversation_id or conversation_id
        if ctx.as_json:
            _print_turn(turn)


def _chat(args: argparse.Namespace, ctx: Context) -> int:
    if args.list and args.read:
        raise UsageError("--list and --read exclude each other")
    if args.list:
        return _chat_list(ctx)
    if args.read:
        if not args.conversation:
            raise UsageError("--read needs --conversation ID")
        return _chat_read(args, ctx)
    if args.after:
        raise UsageError("--after goes with --read")
    text = _chat_text(args)
    if text is None:
        if args.follow:
            raise UsageError("--follow needs a message or --read")
        return _chat_interactive(args, ctx)
    turn = _send(args, ctx, text, args.conversation)
    if ctx.as_json and turn.outcome != "error":
        _print_turn(turn)
    if args.follow and turn.code == EXIT_OK and turn.conversation_id:
        return _follow(ctx, turn.conversation_id, turn.message_id, turn.reply, _Messages(ctx.as_json))
    return turn.code


# --- wait ---


def _wait_arguments(parser: Parser) -> None:
    parser.add_argument("task_id", metavar="TASK")
    parser.add_argument("--for", dest="until", choices=("any", "end", "gate"), default="any",
                        help="what to wait for: a gate that needs you, the task's end, or whichever comes first")
    parser.add_argument("--timeout", type=int, default=0, metavar="SECONDS",
                        help="give up after this long (default: never)")
    parser.add_argument("--interval", type=int, default=WAIT_INTERVAL_SECONDS, metavar="SECONDS",
                        help="between two looks at the task (default %(default)s, at least "
                             f"{WAIT_MIN_INTERVAL_SECONDS})")


_WAIT_GROUPS = {"gate": ("needs_you",), "end": ("attention", "completed", "cancelled"),
                "any": ("needs_you", "attention", "completed", "cancelled")}


def _wait(args: argparse.Namespace, ctx: Context) -> int:
    interval = max(args.interval, WAIT_MIN_INTERVAL_SECONDS)
    started = time.monotonic()
    while True:
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/ops/tasks/get", {"task_id": args.task_id})
        result = answer.get("result")
        if answer.get("status") != "ok" or not isinstance(result, dict):
            return finish(status, answer, ctx.as_json, ctx.session)
        if result.get("group") in _WAIT_GROUPS[args.until]:
            if ctx.as_json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return EXIT_OK
            print(f"task {args.task_id} {result.get('status')} ({result.get('group')})")
            if result.get("group") == "needs_you":
                for gate in result.get("gates") or []:
                    if isinstance(gate, dict) and gate.get("waiting_for") == "user":
                        print(f"gate {gate.get('gate')}: {gate.get('topic')}\n"
                              f"  loopercli gates messages --task-id {args.task_id} --gate {gate.get('gate')}")
            elif result.get("result"):
                print(f"result: {result['result']}")
            return EXIT_OK
        if args.timeout and time.monotonic() - started >= args.timeout:
            if ctx.as_json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            print(f"still {result.get('status')} after {args.timeout} s", file=sys.stderr)
            return EXIT_WAIT_TIMEOUT
        remaining = args.timeout - (time.monotonic() - started) if args.timeout else interval
        time.sleep(min(interval, max(remaining, 0)))


# --- schedule logs ---


def _schedule_log_arguments(parser: Parser) -> None:
    parser.add_argument("run_id", metavar="RUN")
    parser.add_argument("--tail", type=int, metavar="N", help="print only the last N lines (1–5000)")


def _schedule_log(args: argparse.Namespace, ctx: Context) -> int:
    if args.tail is not None and not 1 <= args.tail <= 5000:
        raise UsageError("--tail must be between 1 and 5000")
    offset, total = 0, 0
    try:
        if args.tail is not None:
            body = {"run_id": args.run_id, "tail_lines": args.tail, "limit_bytes": _LOG_PAGE}
            status, answer = ctx.api().call("POST", f"{API_PREFIX}/schedule_admin/run_log", body)
            if answer.get("status") != "ok":
                return finish(status, answer, ctx.as_json, ctx.session)
            first = answer["result"]
            data = base64.b64decode(first["data_base64"])
            start = first["offset"]
            wanted = args.tail + 1 if data.endswith(b"\n") else args.tail
            # An offset past the byte window means the server already found N whole lines.
            exact = start == 0 or start > max(0, first["size"] - _LOG_PAGE)
            while not exact:
                begin = max(0, start - _LOG_PAGE)
                body = {"run_id": args.run_id, "offset": begin, "limit_bytes": start - begin}
                status, answer = ctx.api().call("POST", f"{API_PREFIX}/schedule_admin/run_log", body)
                if answer.get("status") != "ok":
                    return finish(status, answer, ctx.as_json, ctx.session)
                data = base64.b64decode(answer["result"]["data_base64"]) + data
                start = begin
                exact = start == 0 or data.count(b"\n") >= wanted
            pieces = data.split(b"\n")
            last = b"\n".join(pieces[-wanted:])
            start += len(data) - len(last)
            total = len(last)
            result = {**first, "offset": start}
            if not ctx.as_json:
                sys.stdout.buffer.write(last)
                sys.stdout.buffer.flush()
        else:
            while True:
                body = {"run_id": args.run_id, "offset": offset, "limit_bytes": 4194304}
                status, answer = ctx.api().call("POST", f"{API_PREFIX}/schedule_admin/run_log", body)
                if answer.get("status") != "ok":
                    return finish(status, answer, ctx.as_json, ctx.session)
                result = answer["result"]
                data = base64.b64decode(result["data_base64"])
                total += len(data)
                if not ctx.as_json:
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()
                offset = result["next_offset"]
                if offset is None:
                    break
        if not result["complete"]:
            print(f"(run {args.run_id} is still going; the log may grow)", file=sys.stderr)
        if result["truncated"]:
            print("(the log was truncated at 50 MiB on the server)", file=sys.stderr)
        if ctx.as_json:
            print(json.dumps({**{key: value for key, value in result.items() if key != "data_base64"},
                              "bytes": total}, ensure_ascii=False, indent=2), flush=True)
    except BrokenPipeError:
        # Prevent Python's exit-time flush from retrying buffered bytes on a closed pipe.
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
    return EXIT_OK


# --- skill ---


def _skill_directory() -> Path:
    directory = Path(str(importlib.resources.files("looper") / "skill" / "looper-skill"))
    if not (directory / "SKILL.md").is_file():
        raise CliError(f"the packaged skill is missing from {directory}")
    return directory


SKILL_NAME = "looper-skill"
SKILL_MARKER = ".looper-skill-installed"  # in a copy made by ``skill install --copy``: JSON with each file's sha256
SKILL_AGENTS = ("claude", "codex", "dsh", "agents")
_SKILL_HOSTS = ("claude", "codex", "dsh")  # what ``install --agent all`` covers; ``agents`` is the shared directory
_SKILL_DEFAULT_HOME = {"claude": ("CLAUDE_CONFIG_DIR", ".claude"), "codex": ("CODEX_HOME", ".codex"),
                       "dsh": ("DSH_HOME", ".dsh"), "agents": ("DSH_AGENTS_HOME", ".agents")}
_SKILL_STATES = {"not_installed": "not installed", "linked": "linked", "copied": "copied",
                 "other": "other content present", "agent_missing": "agent home missing"}


def _skill_arguments(parser: Parser) -> None:
    operations = parser.add_subparsers(dest="skill_operation", required=True, metavar="OPERATION")
    operations.add_parser("path", help="print the directory of the packaged skill")
    operations.add_parser("show", help="print the skill's SKILL.md")
    for name, text in (("install", "link (or --copy) the packaged skill into host agents' skill directories"),
                       ("status", "show where the skill is installed and whether a copy is stale"),
                       ("uninstall", "remove the link or copy that install made")):
        sub = operations.add_parser(name, help=text)
        sub.add_argument("--agent", choices=(*SKILL_AGENTS, "all"), default="all",
                         help="claude: $CLAUDE_CONFIG_DIR or ~/.claude; codex: $CODEX_HOME or ~/.codex; "
                              "dsh: $DSH_HOME or ~/.dsh (only DSH reads it); agents: the shared $DSH_AGENTS_HOME or "
                              "~/.agents (DSH and Codex both read it). 'all' is claude, codex and dsh for install and "
                              "all four for status and uninstall; install leaves out 'agents' because Codex and DSH "
                              "would then see two copies")
        if name == "install":
            sub.add_argument("--copy", action="store_true", help="copy the skill instead of linking it")
        if name != "status":
            sub.add_argument("--force", action="store_true",
                             help="go on past a link pointing elsewhere or a copy whose files were changed; only the "
                                  "files install wrote are replaced or removed, any other file stays")


def _skill_absolute(value: str, label: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise CliError(f"{label} must be an absolute path, got {value!r}")
    return path


def _skill_home(agent: str) -> Path:
    variable, default = _SKILL_DEFAULT_HOME[agent]
    if value := os.environ.get(variable):
        return _skill_absolute(value, variable)
    return _skill_absolute(os.path.expanduser("~"), "HOME") / default


def _skill_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _skill_walk(root: Path) -> dict[str, str]:
    """Every entry under ``root`` without following links: a file's sha256, ``link:<target>`` or ``dir``."""
    found: dict[str, str] = {}
    for current, directories, files in os.walk(root, followlinks=False):
        base = Path(current)
        for name in (*directories, *files):
            item = base / name
            key = str(item.relative_to(root))
            if item.is_symlink():
                found[key] = f"link:{os.readlink(item)}"
            elif item.is_dir():
                found[key] = "dir"
            else:
                found[key] = _skill_hash(item)
    return found


def _skill_files(packaged: Path) -> dict[str, str]:
    return {key: value for key, value in _skill_walk(packaged).items() if value != "dir"}


_SKILL_DIGEST = re.compile(r"[0-9a-f]{64}")


def _skill_key_ok(key: object) -> bool:
    """A manifest key is a plain relative path inside the skill directory: no '..', '.', empty or absolute parts."""
    if not isinstance(key, str) or not key or key.startswith("/") or "\\" in key or "\0" in key:
        return False
    return all(part not in ("", ".", "..") for part in key.split("/")) and key != SKILL_MARKER


def _skill_manifest(path: Path) -> dict[str, str] | None:
    """The marker's files, or None when the marker is missing, not JSON, or has any key or digest of a wrong form."""
    try:
        data = json.loads((path / SKILL_MARKER).read_text(encoding="utf-8"))
        files = data["files"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(files, dict) or not files:
        return None
    if not all(_skill_key_ok(k) and isinstance(v, str) and _SKILL_DIGEST.fullmatch(v) for k, v in files.items()):
        return None
    return files


def _skill_problems(path: Path, manifest: dict[str, str]) -> list[str]:
    """What in the directory is not what install wrote: changed or missing files, and files it did not write."""
    actual = _skill_walk(path)
    parents = {str(parent) for key in manifest for parent in map(str, Path(key).parents) if parent != "."}
    problems = [f"{key} (changed)" if key in actual else f"{key} (missing)"
                for key, digest in manifest.items() if actual.get(key) != digest]
    problems += [f"{key} (not written by install)" for key in actual
                 if key not in manifest and key != SKILL_MARKER and key not in parents]
    return sorted(problems)


def _skill_inspect(agent: str, home: Path, packaged: Path) -> dict[str, Any]:
    path = home / "skills" / SKILL_NAME
    entry: dict[str, Any] = {"agent": agent, "path": str(path), "state": "not_installed", "stale": False,
                             "owned": False}
    if path.is_symlink():
        if path.resolve() == packaged.resolve():
            entry["state"] = "linked"
        else:
            entry.update(state="other", detail=f"a link to {os.readlink(path)}", replaceable=True)
    elif path.is_dir():
        manifest = _skill_manifest(path)
        if manifest is None:
            entry.update(state="other", detail="a directory that install did not write")
        elif problems := _skill_problems(path, manifest):
            entry.update(state="other", owned=True, problems=problems,
                         detail="a copy that was changed: " + ", ".join(problems))
        else:
            entry.update(state="copied", owned=True, stale=manifest != _skill_files(packaged))
    elif path.exists():
        entry.update(state="other", detail="a file")
    elif not home.is_dir():
        entry["state"] = "agent_missing"
    return entry


def _skill_inside(root: Path, item: Path) -> None:
    """Raise unless every directory from ``item``'s parent up to ``root`` is a real directory (no link)."""
    for parent in (item.parent, *item.parent.parents):
        if parent.is_symlink():
            raise CliError(f"{parent} is a link; nothing was written or removed through it")
        if parent == root:
            return
    raise CliError(f"{item} is outside {root}; nothing was written or removed")


def _skill_present(directory: Path, key: str) -> bool:
    """Whether a manifest file is still there; one reached only through a link is not in this directory."""
    item = directory / key
    if any((directory / parent).is_symlink() for parent in Path(key).parents if str(parent) != "."):
        return False
    try:
        return not stat.S_ISDIR(item.lstat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


_SKILL_FIXED = sum(getattr(stat, name, 0) for name in ("UF_IMMUTABLE", "UF_APPEND", "SF_IMMUTABLE", "SF_APPEND"))


def _skill_fixed(item: Path) -> bool:
    try:
        return bool(getattr(item.lstat(), "st_flags", 0) & _SKILL_FIXED)
    except OSError:
        return False


def _skill_locked(directory: Path) -> bool:
    """Whether entries of ``directory`` cannot be added or removed."""
    return not os.access(directory, os.W_OK | os.X_OK) or _skill_fixed(directory)


def _skill_survey(path: Path, drop: set[str]) -> tuple[set[str], list[str]]:
    """What removing the files ``drop`` would take away (them, and each of their directories left empty), and what
    stands in the way. Changes nothing."""
    ours = {str(parent) for key in drop for parent in Path(key).parents if str(parent) != "."}
    gone: set[str] = set()
    blocked: list[str] = []

    def unreadable(error: OSError) -> None:
        item = Path(str(error.filename))
        if item == path or str(item.relative_to(path)) in ours:  # any other directory is not ours to look into
            blocked.append(f"{item} (cannot be read)")

    for current, directories, files in os.walk(path, topdown=False, onerror=unreadable, followlinks=False):
        base = Path(current)
        for name in (*files, *directories):
            item = base / name
            key = str(item.relative_to(path))
            if item.is_dir() and not item.is_symlink():
                if key not in ours or not os.access(item, os.R_OK) \
                        or not all(f"{key}/{child}" in gone for child in os.listdir(item)):
                    continue
            elif key not in drop:
                continue
            gone.add(key)
            if _skill_locked(base):
                blocked.append(f"{item} ({base} is not writable)")
            elif _skill_fixed(item):
                blocked.append(f"{item} (marked as unchangeable)")
    return gone, blocked


def _skill_blocked(path: Path, blocked: list[str]) -> None:
    if blocked:
        raise CliError(f"{path} could not be changed as a whole, so nothing was touched: {', '.join(blocked)}")


def _skill_check_remove(path: Path, must_go: bool) -> None:
    """Raise unless everything ``_skill_remove`` is about to do can be done; ``must_go``: the directory has to go too."""
    if path.is_symlink() or not path.is_dir():
        raise CliError(f"{path} is not a directory install made; nothing was removed")
    gone, blocked = _skill_survey(path, {*(_skill_manifest(path) or {}), SKILL_MARKER})
    stays = [name for name in os.listdir(path) if name not in gone] if os.access(path, os.R_OK) else []
    if not stays and _skill_locked(path.parent):
        blocked.append(f"{path} ({path.parent} is not writable)")
    elif must_go and stays:
        blocked.append(f"{path} would still hold {', '.join(sorted(stays))}")
    _skill_blocked(path, blocked)


def _skill_delete(path: Path, drop: set[str]) -> list[str]:
    """Remove the files ``drop`` and their emptied directories, starting from what is actually in the directory; return
    what could not be removed.

    ``drop`` only says which actual entries are ours; it never builds a path to remove. Links are removed as files and
    never followed, and every parent is checked not to be a link."""
    ours = {str(parent) for key in drop for parent in Path(key).parents if str(parent) != "."}
    failed: list[str] = []
    for current, directories, files in os.walk(path, topdown=False, followlinks=False):
        base = Path(current)
        for name in (*files, *(d for d in directories if (base / d).is_symlink())):
            item = base / name
            if str(item.relative_to(path)) not in drop:
                continue
            _skill_inside(path, item)
            try:
                item.unlink()
            except OSError as exc:
                failed.append(f"{item} ({exc.strerror})")
        if base != path and str(base.relative_to(path)) in ours and not base.is_symlink():
            try:
                base.rmdir()
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):  # one that holds other files is simply kept
                    failed.append(f"{base} ({exc.strerror})")
    reported = {entry.rsplit(" (", 1)[0] for entry in failed}
    failed += [f"{path / key} (still there)" for key in sorted(drop)
               if _skill_present(path, key) and str(path / key) not in reported]
    return failed


def _skill_remove(path: Path) -> list[str]:
    """Remove the files install wrote, then the marker, then the directory if it is empty. Returns what could not be
    removed; the marker stays (or is put back) while anything install made remains."""
    if path.is_symlink() or not path.is_dir():
        raise CliError(f"{path} is not a directory install made; nothing was removed")
    if failed := _skill_delete(path, set(_skill_manifest(path) or {})):
        return failed
    marker = path / SKILL_MARKER
    try:
        kept = marker.read_bytes() if marker.is_file() else None
        marker.unlink(missing_ok=True)
    except OSError as exc:
        return [f"{marker} ({exc.strerror})"]
    if any(path.iterdir()):
        return []
    try:
        path.rmdir()
    except OSError as exc:
        if kept is not None:
            marker.write_bytes(kept)
        return [f"{path} ({exc.strerror})"]
    return []


def _skill_check_write(directory: Path, packaged: Path) -> None:
    """Raise, before anything changes, unless the directory can be turned into the packaged copy in place."""
    files, old = _skill_files(packaged), _skill_manifest(directory) or {}
    for key in files:  # first: nothing is looked at or written through a link
        _skill_inside(directory, directory / key)
    gone, blocked = _skill_survey(directory, set(old) - set(files))
    if _skill_locked(directory):
        blocked.append(f"{directory} (not writable)")
    for key, digest in files.items():
        item = directory / key
        for parent in (p for p in Path(key).parents if str(p) != "."):
            if str(parent) not in gone and (directory / parent).is_file():
                blocked.append(f"{directory / parent} (a file where a directory is needed)")
        existing = next(parent for parent in item.parents if parent.is_dir())
        if _skill_locked(existing):
            blocked.append(f"{item} ({existing} is not writable)")
            continue
        if _skill_fixed(item):
            blocked.append(f"{item} (marked as unchangeable)")
        if item.is_dir() and not item.is_symlink():
            if key not in gone:
                blocked.append(f"{item} (a directory where a file is needed)")
        elif key not in old and os.path.lexists(item) and (item.is_symlink() or not item.is_file()
                                                           or _skill_hash(item) != digest):
            blocked.append(f"{item} (not written by install; it would be overwritten)")
    if _skill_fixed(directory / SKILL_MARKER):
        blocked.append(f"{directory / SKILL_MARKER} (marked as unchangeable)")
    _skill_blocked(directory, list(dict.fromkeys(blocked)))


def _skill_write_copy(directory: Path, packaged: Path) -> list[str]:
    """Write the packaged skill into ``directory`` in place and drop the files only the old copy had. Returns what
    failed; the marker then still lists every file install made that is there, and any it could not write."""
    files = _skill_files(packaged)
    _skill_check_write(directory, packaged)  # all of it first, so a refusal changes nothing
    old = _skill_manifest(directory) or {}
    failed = _skill_delete(directory, set(old) - set(files))
    written: dict[str, str] = {}
    for key, digest in files.items():
        item = directory / key
        try:
            item.parent.mkdir(parents=True, exist_ok=True)
            item.unlink(missing_ok=True)
            item.write_bytes((packaged / key).read_bytes())
            written[key] = digest
        except OSError as exc:
            failed.append(f"{item} ({exc.strerror})")
    left = {key: old.get(key) or files[key] for key in files if key not in written}
    left |= {key: old[key] for key in set(old) - set(files) if _skill_present(directory, key)}
    marker = {"installed_by": f"loopercli skill install {__version__}", "files": {**left, **written}}
    temporary = None
    try:  # replaced in one step: never missing, and never written through a link
        handle, temporary = tempfile.mkstemp(prefix=f"{SKILL_MARKER}.", dir=directory)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(marker, indent=2, sort_keys=True) + "\n")
        os.replace(temporary, directory / SKILL_MARKER)
    except OSError as exc:
        failed.append(f"{directory / SKILL_MARKER} ({exc.strerror})")
        if temporary:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
    return failed


class _SkillIncomplete(Exception):
    """Something changed, or was meant to, and these items failed."""


def _skill_check_entry(path: Path) -> None:
    """Raise unless an entry can be made or removed at ``path``."""
    _skill_blocked(path, [f"{path} ({path.parent} is not writable)"] if _skill_locked(path.parent) else [])


def _skill_replace(path: Path, packaged: Path, copy: bool) -> None:
    """``_skill_place`` after the old install is gone: whatever stops it now has already changed something."""
    try:
        _skill_place(path, packaged, copy)
    except (CliError, _SkillIncomplete, OSError) as exc:
        raise _SkillIncomplete(f"the old install at {path} was removed, but the new one was not made: {exc}") from exc


def _skill_place(path: Path, packaged: Path, copy: bool) -> None:
    """Put a link or a copy where nothing is."""
    skills = path.parent
    if not skills.is_dir():
        if skills.exists() or skills.is_symlink():
            raise CliError(f"{skills} exists but is not a directory (a file or a broken link); move it away first")
        try:
            skills.mkdir(mode=0o700)  # never its parent, the agent's own home
        except OSError as exc:
            raise CliError(f"cannot create {skills}: {exc.strerror}") from exc
    _skill_check_entry(path)
    if not copy:
        path.symlink_to(packaged, target_is_directory=True)
        return
    staging = skills / f".{SKILL_NAME}.{os.getpid()}.tmp"
    staging.mkdir(mode=0o700)
    done = False
    try:
        if failed := _skill_write_copy(staging, packaged):
            raise _SkillIncomplete(f"no copy was made; failed: {', '.join(failed)}")
        staging.rename(path)
        done = True
    finally:
        if not done:  # all of the staging directory is ours, with or without a marker
            left = _skill_delete(staging, {*_skill_files(packaged), SKILL_MARKER})
            try:
                staging.rmdir()
            except OSError as exc:
                raise _SkillIncomplete(f"no copy was made, and {staging} could not be removed: "
                                       f"{', '.join(left) or exc.strerror}") from exc


def _skill_install_one(entry: dict[str, Any], packaged: Path, copy: bool, force: bool) -> None:
    path = Path(entry["path"])
    state = entry["state"]
    if state == "agent_missing":
        entry.update(action="skipped", message=f"agent not found: {path.parent.parent} does not exist")
        return
    wanted = "copied" if copy else "linked"
    if state == wanted and not entry["stale"]:
        entry.update(action="unchanged", message="already installed")
        return
    if state == "other":
        if not (entry.get("replaceable") or entry["owned"]):
            entry.update(action="refused", message=f"other content present ({entry['detail']}); "
                         "it is not ours to replace; move it away yourself")
            return
        if not force:
            entry.update(action="refused", message=f"other content present ({entry['detail']}); --force replaces it")
            return
    if path.is_symlink():
        _skill_check_entry(path)
        path.unlink()
        _skill_replace(path, packaged, copy)
    elif entry["owned"] and copy:
        if failed := _skill_write_copy(path, packaged):
            raise _SkillIncomplete(f"the copy was only partly rewritten; failed: {', '.join(failed)}; "
                                   "fix that, then run install --copy --force")
    elif entry["owned"]:
        if extra := [p for p in entry.get("problems", []) if p.endswith("(not written by install)")]:
            entry.update(action="refused", message=f"{path} holds files install did not write "
                         f"({', '.join(extra)}); they are kept, so it cannot become a link")
            return
        _skill_check_remove(path, must_go=True)
        if failed := _skill_remove(path):
            raise _SkillIncomplete(f"no link was made; could not remove {', '.join(failed)}; "
                                   "fix that, then run install --force")
        _skill_replace(path, packaged, copy)
    else:
        _skill_place(path, packaged, copy)
    entry.update(action=wanted, state=wanted, stale=False, message=wanted)


def _skill_uninstall_one(entry: dict[str, Any], force: bool) -> None:
    path = Path(entry["path"])
    if entry["state"] in ("not_installed", "agent_missing"):
        entry.update(action="unchanged", message="not installed")
    elif entry["state"] == "linked":
        _skill_check_entry(path)
        path.unlink()
        entry.update(action="removed", state="not_installed", message="removed")
    elif entry["state"] == "copied" or (entry["owned"] and force):
        _skill_check_remove(path, must_go=False)
        if failed := _skill_remove(path):
            raise _SkillIncomplete(f"could not remove {', '.join(failed)}; the marker is kept; "
                                   "fix that, then run uninstall --force")
        kept = path.exists()
        entry.update(action="removed", state="other" if kept else "not_installed", message=(
            f"removed the files install wrote; {path} is kept because it holds other files" if kept else "removed"))
    elif entry["owned"]:
        entry.update(action="refused", message=f"{entry['detail']}; --force removes only the files install wrote")
    else:
        entry.update(action="refused", message=f"other content present ({entry['detail']}); not ours to remove")


def _skill_apply(entry: dict[str, Any], packaged: Path, change: Callable[[], None]) -> None:
    """Run one target's change. A failure becomes that target's answer, so every other target is still reported."""
    try:
        change()
        return
    except CliError as exc:
        action, message = "refused", str(exc)
    except _SkillIncomplete as exc:
        action, message = "failed", str(exc)
    except OSError as exc:
        action, message = "failed", f"{exc.filename or entry['path']}: {exc.strerror or exc}"
    try:  # what is there now
        now = _skill_inspect(entry["agent"], Path(entry["path"]).parent.parent, packaged)
        for key in ("detail", "problems", "replaceable"):
            entry.pop(key, None)
        entry.update(now)
    except OSError:
        pass
    entry.update(action=action, message=message)


def _skill_notes(by_agent: dict[str, dict[str, Any]]) -> list[str]:
    installed = {agent for agent, entry in by_agent.items() if entry["state"] in ("linked", "copied")}
    if "agents" in installed and installed & {"codex", "dsh"}:
        both = " and ".join(agent for agent in ("codex", "dsh") if agent in installed)
        return [f"installed in the shared agents directory and in {both}: Codex and DSH read the shared directory "
                "too and will see two copies; remove one with uninstall --agent"]
    return []


def _skill(args: argparse.Namespace, ctx: Context) -> int:
    packaged = _skill_directory().resolve()
    operation = args.skill_operation
    if operation == "path":
        print(packaged)
        return EXIT_OK
    if operation == "show":
        sys.stdout.write((packaged / "SKILL.md").read_text(encoding="utf-8"))
        return EXIT_OK
    install = operation == "install"
    agents = (_SKILL_HOSTS if install else SKILL_AGENTS) if args.agent == "all" else (args.agent,)
    entries = [_skill_inspect(agent, _skill_home(agent), packaged) for agent in agents]
    if install:
        for entry in entries:
            _skill_apply(entry, packaged, partial(_skill_install_one, entry, packaged, args.copy, args.force))
    elif operation == "uninstall":
        for entry in entries:
            _skill_apply(entry, packaged, partial(_skill_uninstall_one, entry, args.force))
    notes: list[str] = []
    if args.agent == "all" or "agents" in agents:
        every = {entry["agent"]: entry for entry in entries}
        for agent in (agent for agent in SKILL_AGENTS if agent not in every):
            # the duplicate warning needs the targets this run did not touch; one that cannot be looked at must not
            # cost the report of what this run changed
            with contextlib.suppress(CliError, OSError):
                every[agent] = _skill_inspect(agent, _skill_home(agent), packaged)
        notes = _skill_notes(every)
    # A refusal is an error; a missing agent is one only when the user named that agent.
    problems = [entry for entry in entries if operation != "status"
                and (entry["action"] in ("refused", "failed")
                     or (entry["action"] == "skipped" and args.agent != "all"))]
    message = "; ".join(f"{entry['agent']}: {entry['message']}" for entry in problems)
    if ctx.as_json:
        answer: dict[str, Any] = {"status": "error" if problems else "ok", "result": {"targets": entries,
                                                                                     "notes": notes}}
        if problems:
            failed = any(entry["action"] == "failed" for entry in problems)
            answer["error"] = {"code": "skill_failed" if failed else "skill_refused", "message": message}
        print(json.dumps(answer, ensure_ascii=False, indent=2))
    else:
        for entry in entries:
            words = entry.get("message") or _SKILL_STATES[entry["state"]]
            if operation == "status":
                words = _SKILL_STATES[entry["state"]] + (f" ({entry['detail']})" if entry.get("detail") else "")
                words += "; stale: differs from the packaged skill, run install again" if entry["stale"] else ""
            print(f"{entry['agent']:<7} {entry['path']}  {words}")
        for note in notes:
            print(f"note: {note}")
    if problems:
        print("error: " + message, file=sys.stderr)
    return EXIT_ERROR if problems else EXIT_OK


def _ensure_operator_ctx(args: argparse.Namespace, ctx: Context) -> None:
    if not ctx.operator and ctx._api is None:
        _use_operator(args, ctx)


def _intent_rules_arguments(parser: Parser) -> Any:
    commands = parser.add_subparsers(dest="intent_rules_command", required=True)
    sub_list = commands.add_parser("list", help="List intent rules, fallback, and configuration state")
    _operator_arguments(sub_list)

    sub_add = commands.add_parser("add", help="Create a new intent rule via preview and confirm")
    _operator_arguments(sub_add)
    sub_add.add_argument("--intent-type", default="any", help="intent type key (default: any)")
    sub_add.add_argument("--action", required=True, choices=("push_for_confirmation", "create_task", "record_only"),
                         help="action when the rule matches")
    sub_add.add_argument("--position", type=int, default=None, help="priority position (1 = highest; default: append)")
    sub_add.add_argument("--enabled", action=argparse.BooleanOptionalAction, default=True,
                         help="whether the rule is enabled (default: --enabled)")
    sub_add.add_argument("--project-id", default=None, help="target project id (required for create_task)")
    sub_add.add_argument("--template-key", default=None, help="workflow template key (required for create_task)")
    sub_add.add_argument("--scope", type=_json_value, default=None, metavar="JSON",
                         help='rule scope JSON (default: {"kind":"all"})')
    sub_add.add_argument("--conditions", type=_json_value, default=None, metavar="JSON",
                         help="conditions JSON array (default: [])")
    sub_add.add_argument("--accept", action="append", default=[], metavar="RISK",
                         help="explicitly accept an external-action risk from preview (repeatable)")
    sub_add.add_argument("--yes", action="store_true", help="accept all required preview risks automatically")
    sub_add.add_argument("--dry-run", action="store_true", help="preview the change without confirming it")

    sub_update = commands.add_parser("update", help="Update an existing intent rule via preview and confirm")
    _operator_arguments(sub_update)
    sub_update.add_argument("--rule-id", required=True, help="UUID of the rule to update")
    sub_update.add_argument("--expected-version", type=int, default=None, help="expected rule version (auto-read if omitted)")
    sub_update.add_argument("--intent-type", default=argparse.SUPPRESS, help="new intent type key")
    sub_update.add_argument("--action", choices=("push_for_confirmation", "create_task", "record_only"),
                            default=argparse.SUPPRESS, help="new rule action")
    sub_update.add_argument("--position", type=int, default=argparse.SUPPRESS, help="new priority position")
    sub_update.add_argument("--enabled", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS,
                            help="enable or disable the rule")
    sub_update.add_argument("--project-id", default=argparse.SUPPRESS, help="new project id (empty string clears)")
    sub_update.add_argument("--template-key", default=argparse.SUPPRESS, help="new template key (empty string clears)")
    sub_update.add_argument("--scope", type=_json_value, default=argparse.SUPPRESS, metavar="JSON", help="new scope JSON")
    sub_update.add_argument("--conditions", type=_json_value, default=argparse.SUPPRESS, metavar="JSON",
                            help="new conditions JSON array")
    sub_update.add_argument("--accept", action="append", default=[], metavar="RISK",
                            help="explicitly accept an external-action risk from preview (repeatable)")
    sub_update.add_argument("--yes", action="store_true", help="accept all required preview risks automatically")
    sub_update.add_argument("--dry-run", action="store_true", help="preview the change without confirming it")

    sub_delete = commands.add_parser("delete", help="Delete an intent rule via preview and confirm")
    _operator_arguments(sub_delete)
    sub_delete.add_argument("--rule-id", required=True, help="UUID of the rule to delete")
    sub_delete.add_argument("--expected-version", type=int, default=None, help="expected rule version (auto-read if omitted)")
    sub_delete.add_argument("--accept", action="append", default=[], metavar="RISK",
                            help="explicitly accept an external-action risk from preview (repeatable)")
    sub_delete.add_argument("--yes", action="store_true", help="accept all required preview risks automatically")
    sub_delete.add_argument("--dry-run", action="store_true", help="preview the deletion without confirming it")
    return commands


def _intent_rules_apply(ctx: Context, generation: int, change: dict[str, Any], *,
                        dry_run: bool, accept: Sequence[str], yes: bool) -> int:
    status, preview = ctx.api().call("POST", f"{API_PREFIX}/intent_rules/preview", {
        "expected_generation": generation,
        "change": change,
    })
    if preview.get("status") != "ok" or dry_run:
        return finish(status, preview, ctx.as_json, ctx.session)
    result = preview.get("result") or {}
    preview_id = result.get("preview_id")
    required = list(result.get("required_acceptance") or [])
    acceptance = list(dict.fromkeys([*accept, *(required if yes else [])]))
    missing = [risk for risk in required if risk not in acceptance]
    if missing:
        if ctx.as_json:
            return finish(status, preview, True, ctx.session)
        print(f"Preview {preview_id} requires accepting risks: {', '.join(missing)}\n"
              "Re-run with --yes or --accept <risk> to confirm.")
        return EXIT_CONFIRM
    c_status, confirmed = ctx.api().call("POST", f"{API_PREFIX}/intent_rules/confirm", {
        "preview_id": preview_id,
        "acceptance": acceptance,
    })
    return finish(c_status, confirmed, ctx.as_json, ctx.session)


def _intent_rules(args: argparse.Namespace, ctx: Context) -> int:
    _ensure_operator_ctx(args, ctx)
    cmd = args.intent_rules_command
    status, listed = ctx.api().call("POST", f"{API_PREFIX}/intent_rules/list", {})
    if cmd == "list" or listed.get("status") != "ok":
        return finish(status, listed, ctx.as_json, ctx.session)
    state = listed.get("result") or {}
    generation = int(state.get("generation", 0))
    rules = list(state.get("rules") or [])

    if cmd == "add":
        position = args.position if args.position is not None else max((int(r.get("position", 0)) for r in rules), default=0) + 1
        rule = {
            "enabled": bool(args.enabled),
            "position": position,
            "intent_type": args.intent_type,
            "scope": args.scope if args.scope is not None else {"kind": "all"},
            "conditions": args.conditions if args.conditions is not None else [],
            "action": args.action,
            "project_id": args.project_id or None,
            "template_key": args.template_key or None,
        }
        return _intent_rules_apply(ctx, generation, {"kind": "rule_create", "rule": rule},
                                   dry_run=args.dry_run, accept=args.accept, yes=args.yes)

    version = args.expected_version
    if version is None:
        matched = next((r for r in rules if r.get("id") == args.rule_id), None)
        if matched is None:
            raise CliError(f"intent rule {args.rule_id} not found")
        version = int(matched["version"])

    if cmd == "delete":
        return _intent_rules_apply(
            ctx, generation,
            {"kind": "rule_delete", "rule_id": args.rule_id, "expected_version": version},
            dry_run=args.dry_run, accept=args.accept, yes=args.yes,
        )

    values = vars(args)
    fields: dict[str, Any] = {}
    for key in ("intent_type", "action", "position", "enabled", "scope", "conditions"):
        if key in values:
            fields[key] = values[key]
    for key in ("project_id", "template_key"):
        if key in values:
            fields[key] = values[key] or None
    if not fields:
        raise UsageError("intent-rules update requires at least one field to change")
    return _intent_rules_apply(
        ctx, generation,
        {"kind": "rule_update", "rule_id": args.rule_id, "expected_version": version, "fields": fields},
        dry_run=args.dry_run, accept=args.accept, yes=args.yes,
    )


def _triage_settings_arguments(parser: Parser) -> Any:
    commands = parser.add_subparsers(dest="triage_settings_command", required=True)
    sub_get = commands.add_parser("get", help="Read the event triage switch and daily turn cap")
    _operator_arguments(sub_get)

    sub_set = commands.add_parser("set", help="Set the event triage switch and/or daily turn cap")
    _operator_arguments(sub_set)
    sub_set.add_argument("--enabled", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS,
                         help="enable or disable event triage")
    sub_set.add_argument("--max-turns", dest="max_turns_per_day", type=int, default=argparse.SUPPRESS,
                         help="maximum triage turns per local day (1 to 100)")
    sub_set.add_argument("--yes", action="store_true", help="confirm immediately if the server requests confirmation")
    return commands


def _triage_settings(args: argparse.Namespace, ctx: Context) -> int:
    _ensure_operator_ctx(args, ctx)
    if args.triage_settings_command == "get":
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/triage_settings/get", {})
        return finish(status, answer, ctx.as_json, ctx.session)
    values = vars(args)
    body: dict[str, Any] = {}
    if "enabled" in values:
        body["enabled"] = values["enabled"]
    if "max_turns_per_day" in values:
        body["max_turns_per_day"] = values["max_turns_per_day"]
    if not body:
        raise UsageError("triage-settings set requires --enabled/--no-enabled and/or --max-turns")
    status, answer = ctx.api().call("POST", f"{API_PREFIX}/triage_settings/update", body)
    if args.yes and answer.get("status") == "needs_confirmation" and answer.get("confirmation_id"):
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/confirm",
                                        {"confirmation_id": answer["confirmation_id"]})
    return finish(status, answer, ctx.as_json, ctx.session)


def _proactive_preset_arguments(parser: Parser) -> Any:
    commands = parser.add_subparsers(dest="proactive_preset_command", required=True)
    sub_apply = commands.add_parser("apply", help="Apply a one-click Digital Employee proactive governance preset")
    _operator_arguments(sub_apply)
    sub_apply.add_argument("--preset", default="digital_employee_balanced",
                           choices=("digital_employee_balanced", "quiet_only"),
                           help="preset profile (default: %(default)s)")
    sub_apply.add_argument("--quiet-start", dest="quiet_start_hour", type=int, default=22,
                           help="quiet hours start hour 0..23 (default: 22)")
    sub_apply.add_argument("--quiet-end", dest="quiet_end_hour", type=int, default=8,
                           help="quiet hours end hour 0..23 (default: 8)")
    sub_apply.add_argument("--daily-cap", dest="daily_dm_cap", type=int, default=5,
                           help="daily counted direct message cap 0..100 (default: 5)")
    sub_apply.add_argument("--morning-brief", dest="morning_brief_enabled",
                           action=argparse.BooleanOptionalAction, default=None,
                           help="enable or disable weekday morning brief (default: preset's own)")
    sub_apply.add_argument("--dry-run", action="store_true", help="preview setting changes without saving")
    return commands


def _proactive_preset(args: argparse.Namespace, ctx: Context) -> int:
    _ensure_operator_ctx(args, ctx)
    body: dict[str, Any] = {
        "preset": args.preset,
        "quiet_start_hour": args.quiet_start_hour,
        "quiet_end_hour": args.quiet_end_hour,
        "daily_dm_cap": args.daily_dm_cap,
        "dry_run": bool(args.dry_run),
    }
    if args.morning_brief_enabled is not None:
        body["morning_brief_enabled"] = args.morning_brief_enabled
    status, answer = ctx.api().call("POST", f"{API_PREFIX}/proactive_delivery/apply_preset", body)
    return finish(status, answer, ctx.as_json, ctx.session)


def _attention_arguments(parser: Parser) -> Any:
    commands = parser.add_subparsers(dest="attention_command", required=True)
    sub_ack_stale = commands.add_parser("ack-stale", help="Bulk-acknowledge stale historical needs-you items")
    _operator_arguments(sub_ack_stale)
    sub_ack_stale.add_argument("--older-than-hours", type=int, default=72,
                               help="acknowledge items older than this many hours (default: 72)")
    sub_ack_stale.add_argument("--kind", dest="kinds", action="append", default=None,
                               help="limit to specific ackable kind (repeatable)")
    sub_ack_stale.add_argument("--dry-run", action="store_true", help="preview stale items without writing")
    return commands


def _attention(args: argparse.Namespace, ctx: Context) -> int:
    _ensure_operator_ctx(args, ctx)
    body: dict[str, Any] = {
        "older_than_hours": args.older_than_hours,
        "dry_run": bool(args.dry_run),
    }
    if args.kinds:
        body["kinds"] = list(dict.fromkeys(args.kinds))
    status, answer = ctx.api().call("POST", f"{API_PREFIX}/attention/acknowledge_stale", body)
    return finish(status, answer, ctx.as_json, ctx.session)


def _split_csv_values(items: Sequence[str] | None) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in items or ():
        for part in str(raw).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
    return result


def _playbook_arguments(parser: Parser) -> Any:
    commands = parser.add_subparsers(dest="playbook_command", required=True)

    sub_list = commands.add_parser("list", help="List Digital Employee playbooks")
    _operator_arguments(sub_list)
    sub_list.add_argument("--manager", dest="manager_id", default=None,
                          help="filter by Digital Employee id (default: all employees)")
    sub_list.add_argument("--enabled-only", action="store_true",
                          help="only show enabled playbooks")

    sub_get = commands.add_parser("get", help="Show a playbook by slug or playbook_id")
    _operator_arguments(sub_get)
    sub_get.add_argument("target", metavar="SLUG_OR_ID", help="playbook slug or playbook_id")
    sub_get.add_argument("--manager", dest="manager_id", default=None,
                         help="Digital Employee id (disambiguates shared slugs)")

    sub_put = commands.add_parser("put", help="Create or replace a playbook")
    _operator_arguments(sub_put)
    sub_put.add_argument("slug", metavar="SLUG", help="playbook slug (e.g. incident-triage)")
    sub_put.add_argument("--manager", dest="manager_id", default="manager",
                         help="Digital Employee id (default: %(default)s)")
    sub_put.add_argument("--title", required=True, help="playbook title")
    sop_put = sub_put.add_mutually_exclusive_group()
    sop_put.add_argument("--sop", dest="sop_markdown", default="", help="SOP markdown body")
    sop_put.add_argument("--sop-file", dest="sop_file", default=None, metavar="PATH",
                         help="read SOP markdown body from file ('-' reads stdin)")
    sub_put.add_argument("--keywords", action="append", default=[], metavar="KW",
                         help="trigger keywords (comma-separated or repeatable)")
    sub_put.add_argument("--tools", action="append", default=[], metavar="TOOL",
                         help="required tools (comma-separated or repeatable)")
    sub_put.add_argument("--stakes", dest="stakes_level", default="medium",
                         choices=("low", "medium", "high", "critical"),
                         help="stakes level (default: %(default)s)")
    sub_put.add_argument("--enabled", action=argparse.BooleanOptionalAction, default=True,
                         help="enable or disable this playbook (default: --enabled)")
    sub_put.add_argument("--playbook-id", dest="playbook_id", default=None,
                         help="existing playbook_id to update in place")

    sub_update = commands.add_parser("update", help="Partially update an existing playbook")
    _operator_arguments(sub_update)
    sub_update.add_argument("target", metavar="SLUG_OR_ID", help="playbook slug or playbook_id")
    sub_update.add_argument("--manager", dest="manager_id", default=None,
                            help="Digital Employee id (disambiguates shared slugs)")
    sub_update.add_argument("--title", default=argparse.SUPPRESS, help="updated title")
    sop_upd = sub_update.add_mutually_exclusive_group()
    sop_upd.add_argument("--sop", dest="sop_markdown", default=argparse.SUPPRESS, help="updated SOP markdown body")
    sop_upd.add_argument("--sop-file", dest="sop_file", default=argparse.SUPPRESS, metavar="PATH",
                         help="read updated SOP markdown from file ('-' reads stdin)")
    sub_update.add_argument("--keywords", action="append", default=argparse.SUPPRESS, metavar="KW",
                            help="replace trigger keywords (comma-separated or repeatable)")
    sub_update.add_argument("--clear-keywords", action="store_true", help="clear all trigger keywords")
    sub_update.add_argument("--tools", action="append", default=argparse.SUPPRESS, metavar="TOOL",
                            help="replace required tools (comma-separated or repeatable)")
    sub_update.add_argument("--clear-tools", action="store_true", help="clear all required tools")
    sub_update.add_argument("--stakes", dest="stakes_level", default=argparse.SUPPRESS,
                            choices=("low", "medium", "high", "critical"),
                            help="updated stakes level")
    sub_update.add_argument("--enabled", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS,
                            help="enable or disable this playbook")

    sub_delete = commands.add_parser("delete", help="Delete a playbook by slug or playbook_id")
    _operator_arguments(sub_delete)
    sub_delete.add_argument("target", metavar="SLUG_OR_ID", help="playbook slug or playbook_id")
    sub_delete.add_argument("--manager", dest="manager_id", default=None,
                            help="Digital Employee id (disambiguates shared slugs)")

    sub_match = commands.add_parser("match", help="Preview which playbooks match a query")
    _operator_arguments(sub_match)
    sub_match.add_argument("query", metavar="QUERY", help="sample user message to match against playbooks")
    sub_match.add_argument("--manager", dest="manager_id", default="manager",
                           help="Digital Employee id (default: %(default)s)")
    sub_match.add_argument("--max-playbooks", dest="max_playbooks", type=int, default=argparse.SUPPRESS,
                           help="maximum matched playbooks to return")
    sub_match.add_argument("--max-chars", dest="max_chars", type=int, default=argparse.SUPPRESS,
                           help="maximum rendered markdown characters")
    return commands


def _resolve_playbook_row(ctx: Context, target: str, *, manager_id: str | None) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if manager_id:
        body["manager_id"] = manager_id
    status, answer = ctx.api().call("POST", f"{API_PREFIX}/digital_employees/playbooks_list", body)
    if answer.get("status") != "ok":
        err = answer.get("error") or {}
        raise CliError(str(err.get("message") or f"playbooks_list failed (HTTP {status})"))
    rows = _rows((answer.get("result") or {}).get("playbooks"))
    needle = target.strip()
    exact_id = [row for row in rows if str(row.get("playbook_id") or "") == needle]
    if len(exact_id) == 1:
        return exact_id[0]
    norm = needle.lower()
    matched = [row for row in rows if str(row.get("slug") or "").strip().lower() == norm]
    if not matched:
        scope = f" for manager {manager_id!r}" if manager_id else ""
        raise CliError(f"playbook {target!r} not found{scope}")
    if len(matched) > 1:
        owners = ", ".join(sorted({str(row.get("manager_id") or "") for row in matched}))
        raise CliError(f"playbook {target!r} matches multiple employees ({owners}); pass --manager")
    return matched[0]


def _playbook(args: argparse.Namespace, ctx: Context) -> int:
    if (
        ctx.explicit_client_file
        and getattr(args, "operator_token_file", None) is None
        and not os.environ.get("LOOPER_OPERATOR_TOKEN_FILE")
    ):
        raise UsageError("an operator token is required; use --url and --operator-token-file")
    uses_stdin = getattr(args, "sop_file", None) == "-"
    if not ctx.operator and ctx._api is None:
        _use_operator(args, ctx, stdin_payload=uses_stdin)
    cmd = args.playbook_command

    if cmd == "list":
        body: dict[str, Any] = {}
        if args.manager_id:
            body["manager_id"] = args.manager_id
        if args.enabled_only:
            body["enabled_only"] = True
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/digital_employees/playbooks_list", body)
        if ctx.as_json or answer.get("status") != "ok":
            return finish(status, answer, ctx.as_json, ctx.session)
        rows = _rows((answer.get("result") or {}).get("playbooks"))
        if not rows:
            print("No playbooks found.")
            return EXIT_OK
        formatted = [
            {
                "manager_id": row.get("manager_id", ""),
                "slug": row.get("slug", ""),
                "stakes": row.get("stakes_level", ""),
                "enabled": "yes" if row.get("enabled", True) else "no",
                "keywords": ",".join(str(k) for k in (row.get("trigger_keywords") or ())),
                "title": row.get("title", ""),
                "playbook_id": row.get("playbook_id", ""),
            }
            for row in rows
        ]
        for line in _table(formatted, ("manager_id", "slug", "stakes", "enabled", "keywords", "title", "playbook_id")):
            print(line)
        return EXIT_OK

    if cmd == "get":
        row = _resolve_playbook_row(ctx, args.target, manager_id=args.manager_id)
        if ctx.as_json:
            return finish(200, {"status": "ok", "result": {"playbook": row}}, True, ctx.session)
        print(f"playbook_id: {row.get('playbook_id', '')}")
        print(f"manager_id: {row.get('manager_id', '')}")
        print(f"slug: {row.get('slug', '')}")
        print(f"title: {row.get('title', '')}")
        print(f"stakes_level: {row.get('stakes_level', '')}")
        print(f"enabled: {bool(row.get('enabled', True))}")
        print(f"trigger_keywords: {', '.join(str(k) for k in (row.get('trigger_keywords') or ())) or '(none)'}")
        print(f"required_tools: {', '.join(str(t) for t in (row.get('required_tools') or ())) or '(none)'}")
        print("sop_markdown:")
        print(row.get("sop_markdown") or "")
        return EXIT_OK

    if cmd == "put":
        sop = _read_text(args.sop_file, "--sop-file") if args.sop_file is not None else args.sop_markdown
        body = {
            "manager_id": args.manager_id,
            "slug": args.slug,
            "title": args.title,
            "trigger_keywords": _split_csv_values(args.keywords),
            "sop_markdown": sop,
            "required_tools": _split_csv_values(args.tools),
            "stakes_level": args.stakes_level,
            "enabled": bool(args.enabled),
        }
        if args.playbook_id:
            body["playbook_id"] = args.playbook_id
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/digital_employees/playbooks_upsert", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "update":
        values = vars(args)
        changed = any(
            key in values for key in ("title", "sop_markdown", "sop_file", "keywords", "tools", "stakes_level", "enabled")
        ) or bool(args.clear_keywords) or bool(args.clear_tools)
        if not changed:
            raise UsageError("playbook update requires at least one field to change")
        existing = _resolve_playbook_row(ctx, args.target, manager_id=args.manager_id)
        if "sop_file" in values:
            sop = _read_text(values["sop_file"], "--sop-file")
        elif "sop_markdown" in values:
            sop = values["sop_markdown"]
        else:
            sop = str(existing.get("sop_markdown") or "")
        if args.clear_keywords:
            keywords: list[str] = []
        elif "keywords" in values:
            keywords = _split_csv_values(values["keywords"])
        else:
            keywords = [str(k) for k in (existing.get("trigger_keywords") or ())]
        if args.clear_tools:
            tools: list[str] = []
        elif "tools" in values:
            tools = _split_csv_values(values["tools"])
        else:
            tools = [str(t) for t in (existing.get("required_tools") or ())]
        body = {
            "playbook_id": existing["playbook_id"],
            "manager_id": existing["manager_id"],
            "slug": existing["slug"],
            "title": values.get("title", existing.get("title") or ""),
            "trigger_keywords": keywords,
            "sop_markdown": sop,
            "required_tools": tools,
            "stakes_level": values.get("stakes_level", existing.get("stakes_level") or "medium"),
            "enabled": bool(values["enabled"]) if "enabled" in values else bool(existing.get("enabled", True)),
        }
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/digital_employees/playbooks_upsert", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "delete":
        existing = _resolve_playbook_row(ctx, args.target, manager_id=args.manager_id)
        status, answer = ctx.api().call(
            "POST", f"{API_PREFIX}/digital_employees/playbooks_delete", {"playbook_id": existing["playbook_id"]},
        )
        return finish(status, answer, ctx.as_json, ctx.session)

    values = vars(args)
    body = {"manager_id": args.manager_id, "query_text": args.query}
    if "max_playbooks" in values:
        body["max_playbooks"] = values["max_playbooks"]
    if "max_chars" in values:
        body["max_chars"] = values["max_chars"]
    status, answer = ctx.api().call("POST", f"{API_PREFIX}/digital_employees/playbooks_match", body)
    if ctx.as_json or answer.get("status") != "ok":
        return finish(status, answer, ctx.as_json, ctx.session)
    result = answer.get("result") or {}
    matches = _rows(result.get("matches"))
    if not matches:
        print("No matching playbooks.")
        return EXIT_OK
    for row in matches:
        print(f"- {row.get('slug', '')} (score={row.get('score', 0)}, stakes={row.get('stakes_level', '')}): {row.get('title', '')}")
    rendered = str(result.get("rendered_markdown") or "").strip()
    if rendered:
        print("")
        print(rendered)
    return EXIT_OK


def _bot_mail_arguments(parser: Parser) -> Any:
    commands = parser.add_subparsers(dest="bot_mail_command", metavar="ACTION", required=True)

    sub_dir = commands.add_parser("directory", help="List active peer Bots in the Bot Mail directory")
    _operator_arguments(sub_dir)
    sub_dir.add_argument("--query", default=None, help="Filter bots by id, name, description, or alias")

    sub_list = commands.add_parser("list", help="List Bot Mail threads")
    _operator_arguments(sub_list)
    sub_list.add_argument("--bot", dest="bot_id", default=None, help="Filter threads involving this Bot ID")
    sub_list.add_argument("--status", default=None,
                          choices=("open", "answered", "accepted", "closed", "circuit_broken"),
                          help="Filter threads by status")
    sub_list.add_argument("--work-item", dest="work_item_id", default=None, help="Filter threads by Work Item ID")
    sub_list.add_argument("--limit", type=int, default=50, help="Maximum threads to return")

    sub_show = commands.add_parser("show", help="Show a Bot Mail thread and its messages")
    _operator_arguments(sub_show)
    sub_show.add_argument("thread_id", metavar="THREAD_ID", help="Bot Mail thread ID (bmt_...)")

    sub_send = commands.add_parser("send", help="Send a Bot Mail message (question or handoff)")
    _operator_arguments(sub_send)
    sub_send.add_argument("--from", dest="from_bot_id", required=True, help="Sender Bot ID")
    sub_send.add_argument("--to", dest="to_bot_id", required=True, help="Recipient Bot ID")
    sub_send.add_argument("--kind", required=True, choices=("question", "handoff"), help="Mail kind")
    sub_send.add_argument("--subject", required=True, help="Mail subject")
    sub_send.add_argument("--body", required=True, help="Mail body text")
    sub_send.add_argument("--work-item", dest="work_item_id", default=None, help="Optional linked Work Item ID")
    sub_send.add_argument("--on", dest="target_host_id", default=None, help="Optional target execution host ID")
    sub_send.add_argument("--idempotency-key", dest="idempotency_key", default=None, help="Optional idempotency key")

    sub_reply = commands.add_parser("reply", help="Reply to a Bot Mail message")
    _operator_arguments(sub_reply)
    sub_reply.add_argument("--message-id", dest="message_id", required=True, help="Parent message ID (bmm_...)")
    sub_reply.add_argument("--from", dest="from_bot_id", required=True, help="Replying Bot ID")
    sub_reply.add_argument("--body", required=True, help="Reply body text")
    sub_reply.add_argument("--idempotency-key", dest="idempotency_key", default=None, help="Optional idempotency key")

    sub_close = commands.add_parser("close", help="Close a Bot Mail thread")
    _operator_arguments(sub_close)
    sub_close.add_argument("thread_id", metavar="THREAD_ID", help="Bot Mail thread ID (bmt_...)")
    sub_close.add_argument("--reason", default=None, help="Optional close reason")

    sub_settings = commands.add_parser("settings", help="Read or update Async Bot Mail settings")
    _operator_arguments(sub_settings)
    sub_settings.add_argument("--enable", action="store_true", help="Enable bot_collab.mail.enabled")
    sub_settings.add_argument("--disable", action="store_true", help="Disable bot_collab.mail.enabled")
    sub_settings.add_argument("--max-hops", dest="max_hops", type=int, default=None,
                              help="Maximum reply hops per thread (1..10)")
    return commands


def _bot_mail(args: argparse.Namespace, ctx: Context) -> int:
    if (
        ctx.explicit_client_file
        and getattr(args, "operator_token_file", None) is None
        and not os.environ.get("LOOPER_OPERATOR_TOKEN_FILE")
    ):
        raise UsageError("an operator token is required; use --url and --operator-token-file")
    if not ctx.operator and ctx._api is None:
        _use_operator(args, ctx)
    cmd = args.bot_mail_command

    if cmd == "directory":
        body: dict[str, Any] = {}
        if args.query:
            body["query"] = args.query
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/bot_mail/directory", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "list":
        body = {"limit": int(args.limit)}
        if args.bot_id:
            body["bot_id"] = args.bot_id
        if args.status:
            body["status"] = args.status
        if args.work_item_id:
            body["work_item_id"] = args.work_item_id
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/bot_mail/threads/list", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "show":
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/bot_mail/threads/get",
                                        {"thread_id": args.thread_id})
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "send":
        body = {
            "from_bot_id": args.from_bot_id,
            "to_bot_id": args.to_bot_id,
            "kind": args.kind,
            "subject": args.subject,
            "body": args.body,
        }
        if args.work_item_id:
            body["work_item_id"] = args.work_item_id
        if args.target_host_id:
            body["target_host_id"] = args.target_host_id
        if args.idempotency_key:
            body["idempotency_key"] = args.idempotency_key
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/bot_mail/send", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "reply":
        body = {
            "message_id": args.message_id,
            "from_bot_id": args.from_bot_id,
            "body": args.body,
        }
        if args.idempotency_key:
            body["idempotency_key"] = args.idempotency_key
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/bot_mail/reply", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "close":
        body = {"thread_id": args.thread_id}
        if args.reason:
            body["reason"] = args.reason
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/bot_mail/threads/close", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "settings":
        if args.enable and args.disable:
            raise UsageError("cannot pass both --enable and --disable")
        if not args.enable and not args.disable and args.max_hops is None:
            status, answer = ctx.api().call("POST", f"{API_PREFIX}/bot_mail/settings/get", {})
            return finish(status, answer, ctx.as_json, ctx.session)
        body = {}
        if args.enable:
            body["enabled"] = True
        elif args.disable:
            body["enabled"] = False
        if args.max_hops is not None:
            body["max_hops"] = int(args.max_hops)
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/bot_mail/settings/set", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    raise UsageError(f"unknown bot-mail command: {cmd}")


def _bot_rooms_arguments(parser: Parser) -> Any:
    commands = parser.add_subparsers(dest="bot_rooms_command", metavar="ACTION", required=True)

    sub_list = commands.add_parser("list", help="List Multi-Bot Group Rooms")
    _operator_arguments(sub_list)
    sub_list.add_argument("--status", default=None, choices=("active", "archived"), help="Filter rooms by status")
    sub_list.add_argument("--bot", dest="bot_id", default=None, help="Filter rooms containing this Bot ID")
    sub_list.add_argument("--work-item", dest="work_item_id", default=None, help="Filter rooms by Work Item ID")
    sub_list.add_argument("--limit", type=int, default=50, help="Maximum rooms to return")

    sub_create = commands.add_parser("create", help="Create a Multi-Bot Group Room")
    _operator_arguments(sub_create)
    sub_create.add_argument("--name", required=True, help="Room name")
    sub_create.add_argument("--topic", default="", help="Optional room topic")
    sub_create.add_argument("--members", required=True, help="Comma-separated active Bot IDs")
    sub_create.add_argument("--coordinator", dest="coordinator_bot_id", default=None, help="Optional coordinator Bot ID")
    sub_create.add_argument("--work-item", dest="work_item_id", default=None, help="Optional linked Work Item ID")
    sub_create.add_argument("--on", dest="target_host_id", default=None, help="Optional target execution host ID")
    sub_create.add_argument("--max-wakes", dest="max_wakes_per_message", type=int, default=None,
                            help="Max bots woken per message (1..4)")
    sub_create.add_argument("--max-rounds", dest="max_auto_rounds", type=int, default=None,
                            help="Max automatic bot-to-bot rounds (2..20)")

    sub_show = commands.add_parser("show", help="Show a Multi-Bot Group Room, its members, and recent messages")
    _operator_arguments(sub_show)
    sub_show.add_argument("room_id", metavar="ROOM_ID", help="Bot Group Room ID (bgr_...)")
    sub_show.add_argument("--limit", type=int, default=30, help="Maximum messages to return")

    sub_post = commands.add_parser("post", help="Post an operator message to a Multi-Bot Group Room")
    _operator_arguments(sub_post)
    sub_post.add_argument("room_id", metavar="ROOM_ID", help="Bot Group Room ID (bgr_...)")
    sub_post.add_argument("--body", required=True, help="Message body text (use @bot_id to mention peers)")
    sub_post.add_argument("--reply-to", dest="reply_to_message_id", default=None, help="Optional parent message ID")
    sub_post.add_argument("--idempotency-key", dest="idempotency_key", default=None, help="Optional idempotency key")

    sub_archive = commands.add_parser("archive", help="Archive a Multi-Bot Group Room")
    _operator_arguments(sub_archive)
    sub_archive.add_argument("room_id", metavar="ROOM_ID", help="Bot Group Room ID (bgr_...)")

    sub_settings = commands.add_parser("settings", help="Read or update Multi-Bot Group Rooms settings")
    _operator_arguments(sub_settings)
    sub_settings.add_argument("--enable", action="store_true", help="Enable bot_collab.rooms.enabled")
    sub_settings.add_argument("--disable", action="store_true", help="Disable bot_collab.rooms.enabled")
    sub_settings.add_argument("--max-wakes", dest="default_max_wakes_per_message", type=int, default=None,
                              help="Default max wakes per message (1..4)")
    sub_settings.add_argument("--max-rounds", dest="default_max_auto_rounds", type=int, default=None,
                              help="Default max automatic rounds (2..20)")
    return commands


def _bot_rooms(args: argparse.Namespace, ctx: Context) -> int:
    if (
        ctx.explicit_client_file
        and getattr(args, "operator_token_file", None) is None
        and not os.environ.get("LOOPER_OPERATOR_TOKEN_FILE")
    ):
        raise UsageError("an operator token is required; use --url and --operator-token-file")
    if not ctx.operator and ctx._api is None:
        _use_operator(args, ctx)
    cmd = args.bot_rooms_command

    if cmd == "list":
        body: dict[str, Any] = {"limit": int(args.limit)}
        if args.status:
            body["status"] = args.status
        if args.bot_id:
            body["bot_id"] = args.bot_id
        if args.work_item_id:
            body["work_item_id"] = args.work_item_id
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/bot_rooms/list", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "create":
        member_ids = [item.strip() for item in str(args.members).split(",") if item.strip()]
        if not member_ids:
            raise UsageError("--members must specify at least one Bot ID")
        body = {
            "name": args.name,
            "member_bot_ids": member_ids,
        }
        if args.topic:
            body["topic"] = args.topic
        if args.coordinator_bot_id:
            body["coordinator_bot_id"] = args.coordinator_bot_id
        if args.work_item_id:
            body["work_item_id"] = args.work_item_id
        if args.target_host_id:
            body["target_host_id"] = args.target_host_id
        if args.max_wakes_per_message is not None:
            body["max_wakes_per_message"] = int(args.max_wakes_per_message)
        if args.max_auto_rounds is not None:
            body["max_auto_rounds"] = int(args.max_auto_rounds)
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/bot_rooms/create", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "show":
        status, answer = ctx.api().call(
            "POST",
            f"{API_PREFIX}/bot_rooms/get",
            {"room_id": args.room_id, "limit": int(args.limit)},
        )
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "post":
        body = {
            "room_id": args.room_id,
            "body": args.body,
        }
        if args.reply_to_message_id:
            body["reply_to_message_id"] = args.reply_to_message_id
        if args.idempotency_key:
            body["idempotency_key"] = args.idempotency_key
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/bot_rooms/post", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "archive":
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/bot_rooms/archive", {"room_id": args.room_id})
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "settings":
        if args.enable and args.disable:
            raise UsageError("cannot pass both --enable and --disable")
        if (
            not args.enable
            and not args.disable
            and args.default_max_wakes_per_message is None
            and args.default_max_auto_rounds is None
        ):
            status, answer = ctx.api().call("POST", f"{API_PREFIX}/bot_rooms/settings/get", {})
            return finish(status, answer, ctx.as_json, ctx.session)
        body = {}
        if args.enable:
            body["enabled"] = True
        elif args.disable:
            body["enabled"] = False
        if args.default_max_wakes_per_message is not None:
            body["default_max_wakes_per_message"] = int(args.default_max_wakes_per_message)
        if args.default_max_auto_rounds is not None:
            body["default_max_auto_rounds"] = int(args.default_max_auto_rounds)
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/bot_rooms/settings/set", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    raise UsageError(f"unknown bot-rooms command: {cmd}")


def _worktree_diff_arguments(parser: argparse.ArgumentParser) -> Any:
    sub = parser.add_subparsers(dest="wt_cmd", required=True)

    p_files = sub.add_parser("files", help="List changed files in a registered worktree")
    _operator_arguments(p_files)
    p_files.add_argument("worktree_key", help="Registered worktree key or path")
    p_files.add_argument("--base-ref", default=None, help="Optional base git ref")
    p_files.add_argument("--no-untracked", action="store_true", help="Exclude untracked files")
    p_files.add_argument("--limit", type=int, default=200, help="Maximum files to return (1..500)")

    p_patch = sub.add_parser("patch", help="Read structured diff patch for one file in a worktree")
    _operator_arguments(p_patch)
    p_patch.add_argument("worktree_key", help="Registered worktree key or path")
    p_patch.add_argument("file_path", help="Repository-relative file path")
    p_patch.add_argument("--base-ref", default=None, help="Optional base git ref")
    p_patch.add_argument("--mode", choices=("unified", "split"), default="unified")
    p_patch.add_argument("--context-lines", type=int, default=3, help="Context lines (0..20)")

    p_comments = sub.add_parser("comments", help="List inline code review comments for a worktree")
    _operator_arguments(p_comments)
    p_comments.add_argument("worktree_key", help="Registered worktree key or path")
    p_comments.add_argument("--file-path", default=None, help="Filter by file path")
    p_comments.add_argument("--status", choices=("open", "injected", "resolved", "dismissed"), default=None)
    p_comments.add_argument("--limit", type=int, default=100, help="Maximum comments to return (1..200)")

    p_inject = sub.add_parser("inject", help="Atomically inject open inline comments into the active worker")
    _operator_arguments(p_inject)
    p_inject.add_argument("worktree_key", help="Registered worktree key or path")
    p_inject.add_argument("--comment-id", action="append", dest="comment_ids", default=None, help="Specific comment ID(s)")
    p_inject.add_argument("--dispatch-id", default=None, help="Target live worker dispatch ID")
    p_inject.add_argument("--session-key", default=None, help="Fallback session key")
    p_inject.add_argument("--task-id", default=None, help="Optional task ID")
    p_inject.add_argument("--delivery", choices=("steer", "queue"), default="steer")
    return sub


def _worktree_diff(args: argparse.Namespace, ctx: Context) -> int:
    if isinstance(ctx, Context):
        if (
            ctx.explicit_client_file
            and getattr(args, "operator_token_file", None) is None
            and not os.environ.get("LOOPER_OPERATOR_TOKEN_FILE")
        ):
            raise UsageError("an operator token is required; use --url and --operator-token-file")
        if not ctx.operator and ctx._api is None:
            _use_operator(args, ctx)
    cmd = args.wt_cmd
    if cmd == "files":
        body: dict[str, Any] = {
            "worktree_key": args.worktree_key,
            "include_untracked": not bool(args.no_untracked),
            "limit": int(args.limit),
        }
        if args.base_ref:
            body["base_ref"] = args.base_ref
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/worktree_diff/files", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "patch":
        body = {
            "worktree_key": args.worktree_key,
            "file_path": args.file_path,
            "mode": args.mode,
            "context_lines": int(args.context_lines),
        }
        if args.base_ref:
            body["base_ref"] = args.base_ref
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/worktree_diff/file_patch", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "comments":
        body = {
            "worktree_key": args.worktree_key,
            "limit": int(args.limit),
        }
        if args.file_path:
            body["file_path"] = args.file_path
        if args.status:
            body["status"] = args.status
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/worktree_diff/comment_list", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    if cmd == "inject":
        body = {
            "worktree_key": args.worktree_key,
            "delivery": args.delivery,
        }
        if args.comment_ids:
            body["comment_ids"] = list(args.comment_ids)
        if args.dispatch_id:
            body["dispatch_id"] = args.dispatch_id
        if args.session_key:
            body["session_key"] = args.session_key
        if args.task_id:
            body["task_id"] = args.task_id
        status, answer = ctx.api().call("POST", f"{API_PREFIX}/worktree_diff/comments_inject", body)
        return finish(status, answer, ctx.as_json, ctx.session)

    raise UsageError(f"unknown worktree-diff command: {cmd}")


HAND_COMMANDS: dict[str, HandCommand] = {command.name: command for command in (
    HandCommand("auth", "Manage the password and browser sessions using a transient operator token", _auth_arguments, _auth),
    HandCommand("clients", "Manage API clients using a transient operator token", _clients_arguments, _clients),
    HandCommand("doctor", "Run the service's self checks, including pg_dump", _doctor_arguments, _doctor),
    HandCommand("system", "Read the server's liveness, including the degraded start state", _system_arguments, _system),
    HandCommand("config", "Export or preview and apply configuration through the running service",
                _config_arguments, _config),
    HandCommand("llm-requests", "Read and export recorded model requests using an operator token",
                _llm_requests_arguments, _llm_requests),
    HandCommand("gateway-env", "Print an external Anthropic client's local gateway environment",
                _gateway_env_arguments, _gateway_env),
    HandCommand("login", "Save an API client's token (read from stdin or a prompt) after checking it with Looper",
                _login_arguments, _login),
    HandCommand("confirm", "Run the call that answered needs_confirmation", _confirm_arguments, _confirm),
    HandCommand("chat", "Talk to the Manager, read a conversation, or list your conversations", _chat_arguments,
                _chat),
    HandCommand("wait", "Wait until a task needs you, ends, or the timeout passes (exit 6)", _wait_arguments, _wait),
    HandCommand("schedule-log", "Print a command schedule run's log as it was written (--tail N: its last N lines)",
                _schedule_log_arguments, _schedule_log),
    HandCommand("skill", "Print (path, show), install, check (status) or remove (uninstall) the packaged skill",
                _skill_arguments, _skill),
    HandCommand("intent-rules", "List, add, update or delete operator intent rules",
                _intent_rules_arguments, _intent_rules),
    HandCommand("triage-settings", "Read or update event triage switch and daily turn cap",
                _triage_settings_arguments, _triage_settings),
    HandCommand("proactive-preset", "Apply a one-click Digital Employee proactive governance preset",
                _proactive_preset_arguments, _proactive_preset),
    HandCommand("attention", "Inspect needs-you items or bulk-acknowledge stale historical items",
                _attention_arguments, _attention),
    HandCommand("playbook", "List, inspect, create, update, delete or test-match Digital Employee playbooks",
                _playbook_arguments, _playbook),
    HandCommand("playbooks", "Alias for playbook", _playbook_arguments, _playbook),
    HandCommand("bot-mail", "Async Bot Mail directory, threads, send, reply, close and settings",
                _bot_mail_arguments, _bot_mail),
    HandCommand("bot-rooms", "Multi-Bot Group Rooms list, create, show, post, archive and settings",
                _bot_rooms_arguments, _bot_rooms),
    HandCommand("worktree-diff", "Read-only Worktree Live Diff, inline comments and atomic worker injection",
                _worktree_diff_arguments, _worktree_diff),
)}


@dataclass(frozen=True)
class Generated:
    """A command made from an operation of the document."""

    method: str
    path: str
    properties: Mapping[str, Mapping[str, Any]]
    has_body: bool
    response_media_type: str = "application/json"
    operator_only: bool = False
    operation_id: str = ""
    stream_events: tuple[str, ...] = ()


_TERMINAL_STREAM_EVENTS: frozenset[str] = frozenset({"answer.final", "final", "done", "answer"})
_FINITE_STREAM_OPERATIONS: frozenset[str] = frozenset({
    "operator_chat.reply_events",
    "tasks.activity_stream",
    "chat.send",
})
_FINITE_STREAM_SUFFIXES: tuple[str, ...] = ("/reply_events", "/activity_stream", "/chat/send")


def _stream_requires_terminal(operation: Generated) -> bool:
    if set(operation.stream_events) & _TERMINAL_STREAM_EVENTS:
        return True
    if operation.operation_id in _FINITE_STREAM_OPERATIONS:
        return True
    return operation.path.endswith(_FINITE_STREAM_SUFFIXES)


def generated_operations(document: Mapping[str, Any]) -> list[tuple[str, str, str, str, Generated]]:
    """``(command, sub-command, summary, description, operation)`` for each operation without a hand-written command."""
    servers = document.get("servers")
    prefix = servers[0].get("url", API_PREFIX) if isinstance(servers, list) and servers else API_PREFIX
    found = []
    for path, item in (document.get("paths") or {}).items():
        for method, operation in item.items():
            if (not isinstance(operation, dict) or operation.get("x-looper-cli-hand")
                    or operation.get("x-looper-cli") is False or "operationId" not in operation):
                continue
            op_id = str(operation["operationId"])
            head, _, tail = op_id.partition(".")
            schema = (((operation.get("requestBody") or {}).get("content") or {}).get("application/json") or {}
                      ).get("schema")
            properties = schema.get("properties") if isinstance(schema, dict) else None
            media_types = [media for status, response in (operation.get("responses") or {}).items()
                           if str(status).startswith("2") for media in response.get("content", {})]
            media_type = "text/event-stream" if "text/event-stream" in media_types else next(
                iter(media_types), "application/json")
            stream_events: tuple[str, ...] = ()
            if media_type == "text/event-stream":
                for status, response in (operation.get("responses") or {}).items():
                    if not str(status).startswith("2"):
                        continue
                    sse_schema = ((response.get("content") or {}).get("text/event-stream") or {}).get("schema")
                    if isinstance(sse_schema, Mapping) and isinstance(sse_schema.get("x-looper-events"), Mapping):
                        stream_events = tuple(str(k) for k in sse_schema["x-looper-events"].keys())
                        break
            found.append((head.replace("_", "-"), tail.replace("_", "-"), operation.get("summary") or "",
                          operation.get("description") or "",
                          Generated(method.upper(), prefix + path, properties or {}, schema is not None, media_type,
                                    operation.get("x-looper-operator-only") is True, op_id, stream_events)))
    return found


def _escape(text: str) -> str:
    return text.replace("%", "%%")


def _json_value(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not valid JSON ({exc})") from None


def _boolean_value(text: str) -> bool:
    if text not in ("true", "false"):
        raise argparse.ArgumentTypeError("expected true or false")
    return text == "true"


def _add_property(parser: Parser, name: str, schema: Mapping[str, Any]) -> None:
    flag = "--" + name.replace("_", "-")
    help_text = _escape(str(schema.get("description") or ""))
    kind = schema.get("type")
    common: dict[str, Any] = {"dest": name, "default": argparse.SUPPRESS, "help": help_text or None}
    if kind == "string":
        group = parser.add_mutually_exclusive_group()
        choices = schema.get("enum") if isinstance(schema.get("enum"), list) else None
        group.add_argument(flag, choices=choices, **common)
        group.add_argument(f"{flag}-file", dest=f"{name}__file", metavar="PATH", default=argparse.SUPPRESS,
                           help=f"read {flag} from a file ('-' reads stdin)")
    elif kind == "integer":
        parser.add_argument(flag, type=int, **common)
    elif kind == "number":
        parser.add_argument(flag, type=float, **common)
    elif kind == "boolean":
        parser.add_argument(flag, action=argparse.BooleanOptionalAction, **common)
    else:
        common["help"] = (help_text + " " if help_text else "") + "(JSON)"
        parser.add_argument(flag, type=_json_value, metavar="JSON", **common)


def _add_operation(parser: Parser, operation: Generated, *, help_texts: Mapping[str, str] | None = None,
                   omit: tuple[str, ...] = ()) -> None:
    parser.set_defaults(_generated=operation)
    if operation.operator_only:
        if "url" in operation.properties:
            parser.add_argument("--server-url", dest="_operator_url", default=DEFAULT_URL,
                                help="the running service's loopback address")
            parser.add_argument("--operator-token-file", default=None, metavar="PATH",
                                help=_OPERATOR_TOKEN_HELP)
        else:
            _operator_arguments(parser)
    if operation.method == "GET" or not operation.has_body:
        return
    parser.add_argument("--body", dest="_body_source", metavar="PATH", default=argparse.SUPPRESS,
                        help="a JSON object (file, or '-' for stdin) used as the base; options override its keys")
    for name, schema in operation.properties.items():
        if name not in ("body", "help", *omit):
            if operation.path == API_PREFIX + "/llmrec_settings/update" and name == "enabled":
                # Accept the documented explicit value while keeping the existing switch forms.
                parser.add_argument("--enabled", type=_boolean_value, nargs="?", const=True,
                                    default=argparse.SUPPRESS)
                parser.add_argument("--no-enabled", dest="enabled", action="store_false",
                                    default=argparse.SUPPRESS)
            else:
                property_schema = schema if isinstance(schema, Mapping) else {}
                if help_texts and name in help_texts:
                    property_schema = {**property_schema, "description": help_texts[name]}
                _add_property(parser, name, property_schema)


def _read_text(source: str, what: str) -> str:
    try:
        if source == "-":
            return sys.stdin.read()
        with open(source, encoding="utf-8") as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError(f"{what}: cannot read {source}: {getattr(exc, 'strerror', None) or exc}") from None


def request_body(args: argparse.Namespace, operation: Generated) -> dict[str, Any]:
    """The JSON body: ``--body`` as the base, the options on top of it."""
    values = vars(args)
    file_options = {name: values[f"{name}__file"] for name in operation.properties if f"{name}__file" in values}
    body_source = values.get("_body_source")
    sources = [*file_options.values(), *([body_source] if body_source is not None else [])]
    if sources.count("-") > 1:
        raise UsageError("only one option may read stdin ('-')")
    body: dict[str, Any] = {}
    if body_source is not None:
        try:
            base = json.loads(_read_text(body_source, "--body"))
        except ValueError as exc:
            raise UsageError(f"--body: not valid JSON ({exc})") from None
        if not isinstance(base, dict):
            raise UsageError("--body: must be a JSON object")
        body.update(base)
    for name in operation.properties:
        if name in values:
            body[name] = values[name]
        elif name in file_options:
            body[name] = _read_text(file_options[name], "--" + name.replace("_", "-") + "-file")
    return body


def _run_generated(args: argparse.Namespace, ctx: Context) -> int:
    operation: Generated = args._generated
    if operation.operator_only and not ctx.operator:
        if ctx._api is not None:
            raise UsageError("an operator token is required; use --url and --operator-token-file")
        _use_operator(args, ctx)
    body = request_body(args, operation) if operation.method == "POST" else None
    if operation.response_media_type == "text/event-stream":
        requires_terminal = _stream_requires_terminal(operation)
        saw_terminal = False
        saw_timeout = False
        saw_error = False
        api = ctx.api()
        with contextlib.ExitStack() as cleanup:
            events = api.stream(operation.path, body or {})
            if close := getattr(events, "close", None):
                cleanup.callback(close)
            for event, data in events:
                if event == "answer":
                    return finish(0, data, ctx.as_json, ctx.session)
                if ctx.as_json:
                    print(json.dumps({"event": event, "data": data}, ensure_ascii=False), flush=True)
                else:
                    print(f"{event}: {json.dumps(data, ensure_ascii=False)}", flush=True)
                if event in ("answer.final", "final", "done"):
                    saw_terminal = True
                    if event in ("answer.final", "final") and isinstance(data, Mapping) and data.get("outcome") == "failed":
                        saw_error = True
                elif event == "timeout":
                    saw_timeout = True
                elif event == "error":
                    saw_error = True
        truncated = bool(getattr(api, "last_stream_truncated", False))
        last_id = getattr(api, "last_stream_event_id", None)
        if saw_error:
            return EXIT_ERROR
        if saw_timeout and not saw_terminal:
            return EXIT_WAIT_TIMEOUT
        if truncated:
            suffix = f" (last_event_id={last_id})" if last_id else ""
            _print_error(f"stream ended with an incomplete frame{suffix}")
            return EXIT_ERROR
        if requires_terminal and not saw_terminal:
            suffix = f" (last_event_id={last_id})" if last_id else ""
            _print_error(f"stream ended without a terminal event{suffix}")
            return EXIT_ERROR
        return EXIT_OK
    status, answer = ctx.api().call(operation.method, operation.path, body)
    # API clients cannot pass start=true on task_create directly (client_policy ALLOW_OWN allows
    # task_create without start followed by task_control.start on their own task). Keep the first
    # request unchanged for operators and direct callers, then transparently fall back on 403.
    if (
        status == 403
        and not getattr(ctx, "operator", False)
        and operation.path in (f"{API_PREFIX}/ops/task_create", f"{API_PREFIX}/tools/task_create")
        and isinstance(body, Mapping)
        and body.get("start") is True
        and isinstance(answer.get("error"), Mapping)
        and answer["error"].get("code") == "forbidden"
        and (set(body) - {"start"}) <= {"requirement", "title", "project", "manager_id"}
    ):
        start_op: Generated | None = getattr(args, "_start_operation", None)
        if start_op is not None:
            create_body = {key: value for key, value in body.items() if key != "start"}
            status2, created = ctx.api().call(operation.method, operation.path, create_body)
            if created.get("status") != "ok":
                return finish(status2, created, ctx.as_json, ctx.session)
            result2 = created.get("result")
            task_id = result2.get("task_id") if isinstance(result2, Mapping) else None
            if not isinstance(task_id, str) or not task_id.strip():
                return finish(status2, created, ctx.as_json, ctx.session)
            status3, started = ctx.api().call(start_op.method, start_op.path, {"task_id": task_id})
            if started.get("status") == "ok":
                started_res = started.get("result") if isinstance(started.get("result"), Mapping) else {}
                merged = {"status": "ok", "result": {**dict(result2), **dict(started_res), "task_id": task_id}}
                return finish(status3, merged, ctx.as_json, ctx.session)
            return finish(status3, {**started, "create": created} if ctx.as_json else started, ctx.as_json, ctx.session)
    return finish(status, answer, ctx.as_json, ctx.session)


def _run_task_alias(args: argparse.Namespace, ctx: Context) -> int:
    """``delete`` and ``status TASK``: the generated operation with the task's id."""
    operation: Generated = args._generated
    status, answer = ctx.api().call(operation.method, operation.path, {"task_id": args.task})
    return finish(status, answer, ctx.as_json, ctx.session)


def _run_stop(args: argparse.Namespace, ctx: Context) -> int:
    get: Generated | None = args._get_operation
    if get is None:
        raise UsageError("this Looper version has no tasks.get operation; upgrade the service")
    operation: Generated = args._generated
    api = ctx.api()
    status, answer = api.call(operation.method, operation.path, {"task_id": args.task})
    if answer.get("status") != "ok":
        return finish(status, answer, ctx.as_json, ctx.session)
    # Stop acknowledges a queued request. Wait for the task's stored state before a chained start can run.
    deadline = time.monotonic() + 30
    while (remaining := deadline - time.monotonic()) > 0:
        poll_status, poll = api.call(get.method, get.path, {"task_id": args.task}, timeout=remaining)
        if poll.get("status") != "ok":
            return finish(poll_status, poll, ctx.as_json, ctx.session)
        task = poll.get("result")
        if isinstance(task, dict) and task.get("status") in ("init", "stopped", "failed", "completed", "cancelled"):
            if ctx.as_json:
                return finish(status, answer, True, ctx.session)
            print(f"{args.task}: {task['status']}")
            return EXIT_OK
        time.sleep(min(0.5, max(deadline - time.monotonic(), 0)))
    finish(0, {"status": "error", "error": {"code": "wait_timeout",
           "message": f"{args.task}: stop requested; still stopping after 30 s"}}, ctx.as_json, ctx.session)
    return EXIT_WAIT_TIMEOUT


def _run_start(args: argparse.Namespace, ctx: Context) -> int:
    get: Generated | None = args._get_operation
    if get is None:
        raise UsageError("this Looper version has no tasks.get operation; upgrade the service")
    status, answer = ctx.api().call(get.method, get.path, {"task_id": args.task})
    if answer.get("status") != "ok":
        return finish(status, answer, ctx.as_json, ctx.session)
    task = answer.get("result")
    task = task if isinstance(task, dict) else {}
    state = task.get("status")
    if state == "completed":
        raise CliError(f"task {args.task} is completed; cannot start a completed task")
    if state == "running" or task.get("group") in ("in_progress", "needs_you"):
        if ctx.as_json:
            return finish(status, {"status": "ok", "result": {"task_id": args.task, "already_running": True}}, True)
        print(f"{args.task}: already running")
        return EXIT_OK
    resume = state in ("stopped", "failed", "cancelled")
    if not resume and state != "init" and task.get("group") != "ready":
        raise CliError(f"cannot start task {args.task} with status {state!r}")
    operation = args._restart_operation if resume else args._generated
    if operation is None:
        raise UsageError("this Looper version has no task_control.restart operation; upgrade the service")
    status, answer = ctx.api().call(operation.method, operation.path, {"task_id": args.task})
    if answer.get("status") == "ok" and not ctx.as_json:
        print(f"{args.task}: continuing from its saved plan" if resume else f"{args.task}: started")
        return EXIT_OK
    return finish(status, answer, ctx.as_json, ctx.session)


def _create_title(requirement: str) -> str:
    title = requirement.split("\n", 1)[0].strip()
    if len(title) <= 60:
        return title
    prefix = title[:59]
    if not title[59].isspace():
        prefix = re.sub(r"\s+\S*$", "", prefix)
    return prefix.rstrip() + "…"


def _validate_on_host(on_host: str | None, ctx: Context) -> str | None:
    """Validate ``--on <host>`` against ``/api/v1/execution_hosts/list`` before task creation."""
    if not on_host or not str(on_host).strip():
        return None
    target = str(on_host).strip()
    if target.lower() == "local":
        return "local"
    status, answer = ctx.api().call("POST", f"{API_PREFIX}/execution_hosts/list", {})
    if status != 200 or answer.get("status") != "ok":
        raise CliError(f"failed to resolve execution host {target!r}: server returned HTTP {status}")
    result = answer.get("result") or {}
    hosts = result.get("hosts") or []
    matched = next((h for h in hosts if h.get("name") == target or h.get("host_id") == target), None)
    if matched is None:
        raise CliError(f"execution host not found: {target!r} (register via `looper env host add {target} ...`)")
    if not matched.get("enabled", True):
        raise CliError(f"execution host {target!r} is disabled")
    if matched.get("host_kind") != "local" and not result.get("remote_execution_enabled"):
        raise CliError(
            f"remote execution on {target!r} is disabled (remote_execution.enabled is false)"
        )
    return str(matched["name"])


def _run_create(args: argparse.Namespace, ctx: Context) -> int:
    operation: Generated = args._generated
    start: Generated | None = args._start_operation
    if args.start_after and start is None:
        raise UsageError("this Looper version has no task_control.start operation; upgrade the service")
    resolved_host = _validate_on_host(getattr(args, "on_host", None), ctx)
    body = request_body(args, operation)
    if resolved_host is not None:
        if "execution_host" in operation.properties:
            body["execution_host"] = resolved_host
        elif resolved_host != "local":
            raise CliError(
                f"--on {resolved_host!r} cannot be applied: {operation.path} does not support "
                "binding a remote execution host"
            )
    if not isinstance(body.get("project"), str) or not body["project"].strip():
        raise UsageError("--project NAME is required: an existing project or a new one to create", args._usage)
    if "title" not in body:
        requirement = body.get("requirement")
        body["title"] = _create_title(requirement) if isinstance(requirement, str) else ""
    status, answer = ctx.api().call(operation.method, operation.path, body)
    result = answer.get("result")
    task_id = result.get("task_id") if isinstance(result, dict) else None
    if answer.get("status") == "ok" and (not isinstance(task_id, str) or not task_id.strip()):
        raise CliError("the create response has no task id; cannot identify the new task")
    confirmed_host = (
        result.get("execution_host")
        if isinstance(result, dict) and isinstance(result.get("execution_host"), str)
        else None
    )
    if (
        answer.get("status") == "ok"
        and resolved_host is not None
        and resolved_host != "local"
        and confirmed_host != resolved_host
    ):
        raise CliError(
            f"server created task {task_id} without confirming execution host {resolved_host!r} "
            f"(received {confirmed_host!r})"
        )
    if answer.get("status") == "ok" and not ctx.as_json:
        print(task_id, flush=True)
        if confirmed_host:
            print(f"execution_host: {confirmed_host}", flush=True)
        elif resolved_host == "local":
            print("execution_host: local", flush=True)
        if not args.start_after:
            print(f"ready; start it with: loopercli start {task_id}")
            return EXIT_OK
    if not args.start_after or answer.get("status") != "ok":
        code = finish(status, answer, ctx.as_json, ctx.session)
        if args.start_after and answer.get("status") == "needs_confirmation":
            print("--start applies after loopercli confirm; then run loopercli start TASK with the new task id.",
                  file=sys.stderr if ctx.as_json else sys.stdout)
        return code
    assert start is not None
    status, started = ctx.api().call(start.method, start.path, {"task_id": task_id})
    if started.get("status") == "ok" and not ctx.as_json:
        print(f"{task_id}: started")
        return EXIT_OK
    # Keep --json a single answer, including the creation result if starting fails.
    return finish(status, {**started, "create": answer} if ctx.as_json else started, ctx.as_json, ctx.session)


def _run_status(args: argparse.Namespace, ctx: Context) -> int:
    if args.task:
        return _run_task_alias(args, ctx)
    overview: Generated | None = args._overview
    if overview is None:
        raise UsageError("status needs a TASK: Looper's API description has no overview")
    status, answer = ctx.api().call(overview.method, overview.path, {})
    return finish(status, answer, ctx.as_json, ctx.session)


PIPELINE_COLUMNS = ("step", "kind", "status", "depends_on", "role", "instruction")
GATE_COLUMNS = ("gate", "state", "waiting_for", "topic")
WAIT_COLUMNS = ("step", "state", "outcome", "topic", "check", "next_check_at")


def _rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _render_pipeline(result: Mapping[str, Any]) -> None:
    blocks = ["\n".join(f"{key}: {value}" for key, value in result.items() if _is_scalar(value))]
    steps = [{**step, "depends_on": ",".join(map(str, step.get("depends_on") or []))}
             for step in _rows(result.get("steps"))]
    for title, rows, columns in (("steps", steps, PIPELINE_COLUMNS),
                                 ("gates", _rows(result.get("gates")), GATE_COLUMNS),
                                 ("waits", _rows(result.get("waits")), WAIT_COLUMNS)):
        if rows:
            blocks.append("\n".join([f"{title}:", *_table(rows, columns)]))
        elif title == "steps":
            blocks.append("steps: none")
    print("\n\n".join(block for block in blocks if block))


def _run_pipeline(args: argparse.Namespace, ctx: Context) -> int:
    operation: Generated = args._generated
    status, answer = ctx.api().call(operation.method, operation.path, {"task_id": args.task})
    result = answer.get("result")
    if ctx.as_json or answer.get("status") != "ok" or not isinstance(result, dict):
        return finish(status, answer, ctx.as_json, ctx.session)
    _render_pipeline(result)
    return EXIT_OK


def _add_aliases(commands: Any, found: Mapping[tuple[str, str], Generated], taken: set[str]) -> None:
    """The short names of the commands used most; each needs its operation in the document."""

    def alias(name: str, key: tuple[str, str], help_text: str) -> Parser | None:
        if name in taken or key not in found:
            return None
        taken.add(name)
        return commands.add_parser(name, help=_escape(help_text), description=help_text)

    if (sub := alias("create", ("task-create", ""),
                     "Create a task from a requirement; it stays ready until started (use --start)")) is not None:
        _add_operation(sub, found[("task-create", "")], help_texts={
            "requirement": "The task requirement.",
            "title": "Task title (default: requirement's first line, shortened to 60 characters).",
            "project": "Required project name: an existing project or a new one to create.",
            "work_dir": "Absolute working directory (default: the project's directory).",
            "workspace_mode": "worktree: an isolated git worktree; in_place: use the directory itself. "
                              "Omit for the project's default.",
            "base": "Branch, tag or commit for a worktree task (default: the directory's checked-out revision).",
            "manager_id": "Target Manager/Bot id to dispatch this task to (default: project's default_manager_id or 'manager').",
            "profiles": "Agent Profile ids or names for the task's roles (JSON object).",
        }, omit=("start",))  # --start below creates, then starts with task_control.start
        sub.add_argument("--start", dest="start_after", action="store_true",
                         help="start the new task after successful creation")
        sub.add_argument("--on", dest="on_host", metavar="HOST",
                         help="target execution host name (local or registered execution host)")
        sub.set_defaults(_run=_run_create, _start_operation=found.get(("task-control", "start")),
                         _usage=sub.format_usage())
    if (sub := alias("list", ("tasks", "list"), "List tasks (the options of tasks list)")) is not None:
        _add_operation(sub, found[("tasks", "list")])
        sub.set_defaults(_run=_run_generated)
    for name, key, help_text, run in (
            ("start", ("task-control", "start"),
             "Start a ready task; continue stopped, failed or cancelled tasks from their saved plan; "
             "running tasks succeed unchanged; completed tasks are refused", _run_start),
            ("stop", ("task-control", "stop"), "Stop a running task and wait up to 30 seconds (timeout: exit 6)", _run_stop),
            ("delete", ("tasks", "delete"),
             "Delete a ready, stopped, failed, cancelled or completed task and its workspaces; "
             "running tasks are refused; its result branch stays", _run_task_alias),
            ("pipeline", ("task-pipeline", ""), "A task's steps, gates and waits", _run_pipeline)):
        if (sub := alias(name, key, help_text)) is not None:
            sub.add_argument("task", metavar="TASK", help="the task's id")
            if name == "delete":
                _operator_arguments(sub)
            if name in ("start", "stop"):
                sub.set_defaults(_get_operation=found.get(("tasks", "get")))
            if name == "start":
                sub.set_defaults(_restart_operation=found.get(("task-control", "restart")))
            sub.set_defaults(_run=run, _generated=found[key])
    if (sub := alias("status", ("tasks", "get"), "One task's state, or the overview without a TASK")) is not None:
        sub.add_argument("task", metavar="TASK", nargs="?", help="the task's id (without it: the overview)")
        sub.set_defaults(_run=_run_status, _generated=found[("tasks", "get")], _overview=found.get(("overview", "")))


def build_parser(document: Mapping[str, Any] | None) -> Parser:
    """The parser of every command: the hand-written ones, and those the ``document`` (when there is one) generates."""
    parser = Parser(prog="loopercli", description="Operate the Looper on this machine from the command line.",
                    epilog="Global options, in any position: --client-file PATH, --session ID ($LOOPER_SESSION), "
                           "--json, --version. Exit codes: 0 ok, 1 error, 2 usage, 3 needs confirmation "
                           "(run loopercli confirm ID), 4 Looper unreachable or the client file unusable, "
                           "6 wait timed out.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    hand_groups: dict[str, Any] = {}
    for hand in HAND_COMMANDS.values():
        sub = commands.add_parser(hand.name, help=_escape(hand.help), description=hand.help)
        children = hand.add(sub)
        if children is not None:
            hand_groups[hand.name] = children
        sub.set_defaults(_run=hand.run)
    parents: dict[str, Any] = {}
    found: dict[tuple[str, str], Generated] = {}
    task_create_sub: Parser | None = None
    for head, tail, summary, description, operation in generated_operations(document or {"paths": {}}):
        if head in HAND_COMMANDS:
            children = hand_groups.get(head)
            if children is not None and tail and tail not in children.choices:
                sub = children.add_parser(tail, help=_escape(summary), description=description)
                _add_operation(sub, operation)
                if head == "config" and not operation.operator_only:
                    _operator_arguments(sub)
                sub.set_defaults(_run=_run_generated)
            continue
        found[head, tail] = operation
        if not tail:
            sub = commands.add_parser(head, help=_escape(summary), description=description)
            _add_operation(sub, operation)
            sub.set_defaults(_run=_run_generated)
            if head == "task-create":
                task_create_sub = sub
            continue
        if head not in parents:
            group = commands.add_parser(head, help=f"{head} operations (see: loopercli {head} --help)")
            parents[head] = group.add_subparsers(dest=f"{head}__sub", required=True, metavar="OPERATION")
        sub = parents[head].add_parser(tail, help=_escape(summary), description=description)
        _add_operation(sub, operation)
        sub.set_defaults(_run=_run_generated)
    if task_create_sub is not None:
        task_create_sub.set_defaults(_start_operation=found.get(("task-control", "start")))
    _add_aliases(commands, found, set(HAND_COMMANDS) | set(commands.choices))
    return parser


def _global_parser() -> argparse.ArgumentParser:
    parser = Parser(add_help=False, allow_abbrev=False)
    parser.add_argument("--client-file")
    parser.add_argument("--session", default=os.environ.get("LOOPER_SESSION") or None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--version", action="store_true")
    return parser


def _fetch_document(ctx: Context) -> dict[str, Any]:
    status, document = ctx.api().call("GET", f"{API_PREFIX}/openapi.json")
    if status != 200 or not isinstance(document.get("paths"), dict):
        raise Unreachable(f"Looper at {ctx.api().url} did not serve its API description (HTTP {status})")
    return document


def _needs_document(rest: list[str]) -> bool:
    hand = HAND_COMMANDS.get(rest[0]) if rest else None
    if hand is None:
        return True
    children = hand.add(Parser(add_help=False))
    if children is None or len(rest) < 2:
        return False
    child = rest[1]
    # Group help discovers API children; known hand-written children and other flags stay offline.
    return child in ("-h", "--help") or (not child.startswith("-") and child not in children.choices)


def _run(opts: argparse.Namespace, rest: list[str]) -> int:
    ctx = Context(
        client_file(opts.client_file),
        opts.session,
        opts.json,
        explicit_client_file=opts.client_file is not None or bool(os.environ.get("LOOPER_CLIENT_FILE")),
    )
    document = None
    needs_document = _needs_document(rest)
    if needs_document or (rest and rest[0] in ("config", "confirm")):
        # Discover generated operator commands with a transient token, before a client file is needed.
        # A bare --url may be an operation's request field, so only explicit credential flags or an existing
        # local operator token (when no client file exists) select this mode.
        if any(part == "--operator-token-file" or part.startswith("--operator-token-file=") for part in rest):
            bootstrap = Parser(add_help=False, allow_abbrev=False)
            _operator_arguments(bootstrap)
            bootstrap.add_argument("--server-url", dest="_operator_url")
            operator_args, _ = bootstrap.parse_known_args(rest)
            if operator_args._operator_url is not None:
                operator_args.url = operator_args._operator_url
            _use_operator(operator_args, ctx, stdin_payload=_uses_stdin_payload_argv(rest))
        elif (os.environ.get("LOOPER_OPERATOR_TOKEN_FILE") or not ctx.client_file.exists()) and not (
            "-h" in rest or "--help" in rest
        ):
            discovered = _discover_operator_token()
            if discovered is not None:
                bootstrap = Parser(add_help=False, allow_abbrev=False)
                bootstrap.add_argument("--url", default=DEFAULT_URL)
                bootstrap.add_argument("--server-url", dest="_operator_url")
                operator_args, _ = bootstrap.parse_known_args(rest)
                raw_url = operator_args._operator_url or operator_args.url
                if not discovered or discovered.startswith(TOKEN_PREFIX) or any(ch.isspace() for ch in discovered):
                    raise UsageError("an operator token is required; an API client token cannot manage credentials")
                ctx._api = Api(check_url(raw_url), discovered, ctx.session)
                ctx.operator = True
    if needs_document:
        try:
            document = _fetch_document(ctx)
        except CliError as exc:
            hands = build_parser(None)
            if "-h" in rest or "--help" in rest:
                if rest and rest[0] in HAND_COMMANDS:
                    with contextlib.suppress(SystemExit):  # argparse exits after printing the group's help.
                        hands.parse_args([rest[0], "--help"])
                else:
                    hands.print_help()
                print(f"\n(the commands made from Looper's API are not shown: {exc})")
                return EXIT_OK
            hands.print_help(sys.stderr)
            raise
    try:
        args = build_parser(document).parse_args(rest)
    except UsageError:
        if rest and rest[0] in ("auth", "clients"):
            raise UsageError("invalid credential arguments; tokens and passwords are read privately, never as arguments") from None
        raise
    return args._run(args, ctx)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        opts, rest = _global_parser().parse_known_args(list(sys.argv[1:] if argv is None else argv))
        if opts.version:
            print(f"loopercli {__version__}")
            return EXIT_OK
        return _run(opts, rest)
    except CliError as exc:
        if isinstance(exc, UsageError) and exc.usage:
            print(exc.usage, end="", file=sys.stderr)
        _print_error(str(exc))
        return exc.code
    except SystemExit as exc:  # argparse's --help
        return exc.code if isinstance(exc.code, int) else EXIT_OK
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
