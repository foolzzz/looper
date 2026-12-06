"""Hand a tool-less DSH provider key to the child on an inherited pipe.

The environment carries a random token, never the key. ``spawn`` writes the key
to a pipe and passes the read end. The child's preload reads that descriptor
and closes it before the application entry loads. The key is dropped as soon as
that launch takes it, and the read end stays non-inheritable until ``Popen``
passes it to that one child.
"""
from __future__ import annotations

import os
import secrets
import time

HANDOFF = "LOOPER_DSH_KEY_HANDOFF"
FD = "LOOPER_DSH_KEY_FD"
MAX_BYTES = 4096
_TTL_SEC = 30.0
_keys: dict[str, tuple[bytes, float]] = {}


def _sweep(now: float | None = None) -> None:
    moment = time.monotonic() if now is None else now
    stale = [token for token, (_key, armed) in _keys.items() if moment - armed > _TTL_SEC]
    for token in stale:
        _keys.pop(token, None)


def arm(env: dict[str, str], key: str) -> dict[str, str]:
    """Return ``env`` plus a token that ``take`` can turn into an inherited descriptor."""
    if not isinstance(key, str) or not key:
        raise ValueError("a tool-less DSH run needs a provider API key")
    raw = key.encode("utf-8")
    if len(raw) > MAX_BYTES:
        raise ValueError("the provider key is too long to hand off")
    _sweep()
    previous = env.get(HANDOFF)
    if previous is not None:
        _keys.pop(previous, None)
    token = secrets.token_hex(16)
    _keys[token] = (raw, time.monotonic())
    return {**env, HANDOFF: token}


def take(env: dict[str, str]) -> tuple[dict[str, str], int | None]:
    """Copy ``env`` for the child. A handoff token becomes one open read descriptor.

    The token is consumed by this launch. The read end is not inheritable; the
    spawn that passes it is the only process that receives it. The caller closes
    the descriptor after that child has been created.
    """
    token = env.get(HANDOFF)
    if token is None:
        return env, None
    _sweep()
    stored = _keys.pop(token, None)
    if stored is None:
        raise RuntimeError("the provider key handoff is not registered")
    key, _armed = stored
    if len(key) > MAX_BYTES:
        raise RuntimeError("the provider key is too long to hand off")
    read_fd, write_fd = os.pipe()
    try:
        os.set_inheritable(read_fd, False)
        os.set_blocking(write_fd, False)
        view = memoryview(key)
        while view:
            try:
                written = os.write(write_fd, view)
            except BlockingIOError:
                raise RuntimeError("the provider key handoff could not be written") from None
            if written <= 0:
                raise RuntimeError("the provider key handoff could not be written")
            view = view[written:]
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)
    child = {name: value for name, value in env.items() if name != HANDOFF}
    child[FD] = str(read_fd)
    return child, read_fd
