"""Hand a tool-less DSH provider key to the child on an inherited pipe.

The environment carries a random token, never the key. ``spawn`` writes the key
to a pipe and passes the read end. The child's preload reads that descriptor
and closes it before the application entry loads.
"""
from __future__ import annotations

import os
import secrets

HANDOFF = "LOOPER_DSH_KEY_HANDOFF"
FD = "LOOPER_DSH_KEY_FD"
_keys: dict[str, bytes] = {}


def arm(env: dict[str, str], key: str) -> dict[str, str]:
    """Return ``env`` plus a token that ``take`` can turn into an inherited descriptor."""
    if not isinstance(key, str) or not key:
        raise ValueError("a tool-less DSH run needs a provider API key")
    token = secrets.token_hex(16)
    _keys[token] = key.encode("utf-8")
    return {**env, HANDOFF: token}


def take(env: dict[str, str]) -> tuple[dict[str, str], int | None]:
    """Copy ``env`` for the child. A handoff token becomes an open read descriptor.

    The token stays registered so a failed start can be retried with the same
    environment. The caller closes the descriptor after the child has inherited it.
    """
    token = env.get(HANDOFF)
    if token is None:
        return env, None
    key = _keys.get(token)
    if key is None:
        raise RuntimeError("the provider key handoff is not registered")
    read_fd, write_fd = os.pipe()
    try:
        os.set_inheritable(read_fd, True)
        view = memoryview(key)
        while view:
            written = os.write(write_fd, view)
            view = view[written:]
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)
    child = {name: value for name, value in env.items() if name != HANDOFF}
    child[FD] = str(read_fd)
    return child, read_fd
