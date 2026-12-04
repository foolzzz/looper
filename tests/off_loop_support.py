"""Notes the thread of the file IO a run start does under chosen directories.

On a machine where ``open()`` stalls for a few hundred milliseconds the event loop must make none of these calls.
``LoopThreadIO`` wraps the filesystem primitives the run-start code uses, notes which thread made each call on a
path under one of ``watch``, and lets a test assert that the loop thread made none while the calls did happen (so
the wrapper is proven to see them).
"""

from __future__ import annotations

import os
import shutil
import threading
from pathlib import Path
from typing import Any

import pytest

_PATH_METHODS = ("open", "mkdir", "unlink", "glob", "read_text")


class LoopThreadIO:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *watch: Path, also: tuple[str, ...] = ()) -> None:
        self.watch = tuple(str(Path(p).absolute()) for p in watch)
        self.loop_thread: int | None = None
        self.on_loop: list[str] = []
        self.seen: set[str] = set()
        # ``also`` opts into "exists" / "resolve": other code of these runs still calls them on the loop (not this batch).
        for name in (*_PATH_METHODS, *also):
            monkeypatch.setattr(Path, name, self._wrap(f"Path.{name}", getattr(Path, name), lambda a: a[0]))
        monkeypatch.setattr(os, "open", self._wrap("os.open", os.open, lambda a: a[0]))
        monkeypatch.setattr(os, "replace", self._wrap("os.replace", os.replace, lambda a: a[1]))
        monkeypatch.setattr(shutil, "rmtree", self._wrap("shutil.rmtree", shutil.rmtree, lambda a: a[0]))

    def _wrap(self, name: str, real: Any, target: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            try:
                path = str(Path(os.fspath(target(args)))) if args else ""
            except (TypeError, IndexError):
                path = ""
            if path and any(path.startswith(root) for root in self.watch):
                self.seen.add(name)
                if threading.get_ident() == self.loop_thread:
                    self.on_loop.append(f"{name} {path}")
            return real(*args, **kwargs)

        return call

    def bind_loop(self) -> None:
        """Call from the coroutine under test: its thread is the loop thread."""
        self.loop_thread = threading.get_ident()
