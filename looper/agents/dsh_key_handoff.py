"""Hand a tool-less DSH provider key to the child on an inherited pipe.

The environment carries a random token, never the key. ``spawn`` writes the key
to a pipe and passes the read end. The child's preload reads that descriptor
and closes it before the application entry loads. The key is dropped as soon as
that launch takes it. A launch that ends without taking its key drops it then.
One that never ends is dropped by a daemon timer 30 seconds after it was armed,
even when nothing else arms or takes. If that timer does not start, the key is
not registered. Dropping a key the timer later reaches does nothing.
The read end stays non-inheritable until ``Popen`` passes it to that one child.
"""
from __future__ import annotations

import os
import secrets
import threading
import time
from collections.abc import Mapping

HANDOFF = "LOOPER_DSH_KEY_HANDOFF"
FD = "LOOPER_DSH_KEY_FD"
MAX_BYTES = 4096
_TTL_SEC = 30.0
_keys: dict[str, tuple[bytes, float]] = {}
_timers: dict[str, threading.Timer] = {}
_lock = threading.Lock()


def _cancel_timer(token: str) -> None:
    timer = _timers.pop(token, None)
    if timer is not None:
        timer.cancel()


def _expire(token: str) -> None:
    """Drop one abandoned handoff. A launch that already took it is unchanged."""
    with _lock:
        _keys.pop(token, None)
        _timers.pop(token, None)


def _watch(token: str) -> None:
    timer = threading.Timer(_TTL_SEC, _expire, args=(token,))
    timer.daemon = True
    _timers[token] = timer
    timer.start()


def _sweep(now: float | None = None) -> None:
    """Drop armed keys older than the bound. The caller holds ``_lock``."""
    moment = time.monotonic() if now is None else now
    stale = [token for token, (_key, armed) in _keys.items() if moment - armed > _TTL_SEC]
    for token in stale:
        _keys.pop(token, None)
        _cancel_timer(token)


def arm(env: dict[str, str], key: str) -> dict[str, str]:
    """Return ``env`` plus a token that ``take`` can turn into an inherited descriptor.

    The expiry timer starts before this returns. If it does not start, the key and
    the timer are both removed and the error propagates.
    """
    if not isinstance(key, str) or not key:
        raise ValueError("a tool-less DSH run needs a provider API key")
    raw = key.encode("utf-8")
    if len(raw) > MAX_BYTES:
        raise ValueError("the provider key is too long to hand off")
    with _lock:
        _sweep()
        previous = env.get(HANDOFF)
        if previous is not None:
            _keys.pop(previous, None)
            _cancel_timer(previous)
        token = secrets.token_hex(16)
        _keys[token] = (raw, time.monotonic())
        try:
            _watch(token)
        except BaseException:
            _keys.pop(token, None)
            _cancel_timer(token)
            raise
    return {**env, HANDOFF: token}


def discard(env: Mapping[str, str] | None) -> None:
    """Drop the handoff ``env`` names when this launch will not take it.

    A token that was already taken, discarded or expired is unchanged. A timer
    that fires afterwards finds nothing to drop.
    """
    if not env:
        return
    token = env.get(HANDOFF)
    if not token:
        return
    with _lock:
        _keys.pop(token, None)
        _cancel_timer(token)


def take(env: dict[str, str]) -> tuple[dict[str, str], int | None]:
    """Copy ``env`` for the child. A handoff token becomes one open read descriptor.

    The token is consumed by this launch. The read end is not inheritable; the
    spawn that passes it is the only process that receives it. The caller closes
    the descriptor after that child has been created.
    """
    token = env.get(HANDOFF)
    if token is None:
        return env, None
    with _lock:
        _sweep()
        stored = _keys.pop(token, None)
        _cancel_timer(token)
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
