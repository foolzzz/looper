"""A small stateful stand-in for obs-srv's HTTP API (final names): notes with sha256, all-or-nothing ``/v1/apply``
with one commit and a one-line subject, per-note ``/v1/history``, and ``/v1/status``. Synthetic data only."""

from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

TOKEN = "synthetic-obs-token"
REASON_MAX = 200  # obs-srv rejects a longer commit reason with 400


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class FakeObs:
    def __init__(self, notes: dict[str, str] | None = None) -> None:
        self.notes: dict[str, str] = dict(notes or {})
        self.commits: list[dict[str, Any]] = []  # newest last: hash, subject, files {path: content or None}
        if self.notes:  # the vault's first commit, as obs-srv's git history has it
            self.commits.append({"hash": "0" * 40, "subject": "Seed", "before": {},
                                 "files": dict(self.notes)})
        self.requests: list[tuple[str, dict, dict]] = []
        self.timeout_next_apply = 0.0  # seconds to hold the answer to the next apply (after applying it)
        self.refuse_apply: tuple[int, str, str] | None = None  # status, code, message (nothing is applied)
        self.no_commit = False
        self.hold_apply = 0.0  # seconds to wait before applying the next apply (the write lands late)
        self.history_status: int | None = None  # answer every /v1/history* with this status while set
        self.history_requests = 0
        self.token_rejected = False  # answer 401 whatever the token
        self._closed = False
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # like obs-srv: /v1/status is a GET and the other routes are POST only
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.requests.append((self.path, {}, dict(self.headers)))
                if fake.token_rejected or self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    status, payload = 401, {"error": {"code": "unauthorized", "message": "missing or invalid bearer token"}}
                elif self.path == "/v1/status":
                    status, payload = fake.handle(self.path, {})
                else:
                    status, payload = 400, {"error": {"code": "bad_request", "message": "method GET not allowed"}}
                self.reply(status, payload)

            def reply(self, status: int, payload: dict, delay: float = 0.0) -> None:
                if delay:
                    threading.Event().wait(delay)
                data = json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                fake.requests.append((self.path, body, dict(self.headers)))
                delay = 0.0
                if fake.token_rejected or self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    status, payload = 401, {"error": {"code": "unauthorized", "message": "missing or invalid bearer token"}}
                elif self.path == "/v1/status":
                    status, payload = 400, {"error": {"code": "bad_request", "message": "method POST not allowed"}}
                else:
                    if self.path == "/v1/apply" and fake.hold_apply:
                        hold, fake.hold_apply = fake.hold_apply, 0.0
                        threading.Event().wait(hold)
                    status, payload = fake.handle(self.path, body)
                    if self.path == "/v1/apply" and fake.timeout_next_apply and status == 200:
                        delay, fake.timeout_next_apply = fake.timeout_next_apply, 0.0
                self.reply(status, payload, delay)

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.server.shutdown()
        self.server.server_close()

    def applies(self) -> list[dict]:
        return [body for path, body, _ in self.requests if path == "/v1/apply"]

    # -- routes --
    def handle(self, route: str, body: dict) -> tuple[int, dict]:
        if route == "/v1/status":
            return 200, {"version": "fake", "notes": len(self.notes), "files": len(self.notes), "read_only": False,
                         "caller": "looper", "key": "looper", "vault": "default"}
        if route == "/v1/read":
            path = body["paths"][0]
            if path not in self.notes:
                return 404, {"error": {"code": "not_found", "message": f'no file or link target matches "{path}"'}}
            text = self.notes[path]
            return 200, {"results": [{"path": path, "content": text, "sha256": sha(text), "size": len(text.encode())}]}
        if route == "/v1/search":
            return 200, {"total": 0, "hits": []}
        if route.startswith("/v1/history"):
            self.history_requests += 1
            if self.history_status:
                return self.history_status, {"error": {"code": "unavailable", "message": "history is not available"}}
        if route == "/v1/history":
            entries = [{"hash": c["hash"], "subject": c["subject"], "change": "A" if c["before"].get(body["path"]) is None else "M"}
                       for c in reversed(self.commits) if body["path"] in c["files"]]
            if not entries:  # like obs-srv: a path no commit ever touched has no history to list
                return 404, {"error": {"code": "not_found", "message": f'no history for "{body["path"]}"'}}
            return 200, {"path": body["path"], "entries": entries[: body.get("limit", 20)]}
        if route == "/v1/history/read":
            for c in self.commits:
                if c["hash"].startswith(body["commit"]) and body["path"] in c["files"]:
                    text = c["files"][body["path"]]
                    return 200, {"path": body["path"], "commit": c["hash"], "content": text, "sha256": sha(text)}
            return 404, {"error": {"code": "not_found", "message": "no such commit for that path"}}
        if route == "/v1/apply":
            return self.apply(body)
        return 404, {"error": {"code": "not_found", "message": route}}

    def apply(self, body: dict) -> tuple[int, dict]:
        reason = body.get("reason") or ""
        if len(reason) > REASON_MAX or "\n" in reason or "\r" in reason:  # characters, like obs-srv
            return 400, {"error": {"code": "bad_request", "message": f"reason must be one line of at most {REASON_MAX} characters"}}
        if self.refuse_apply:
            status, code, message = self.refuse_apply
            return status, {"error": {"code": code, "message": message}}
        staged = dict(self.notes)
        results = []
        for index, op in enumerate(body["ops"]):
            path, expected = op["path"], op.get("sha256")
            if op["op"] != "write":
                return 400, {"error": {"code": "bad_request", "message": f"unsupported op {op['op']}"}}
            exists = path in staged
            if (expected in (None, "") and exists) or (expected and (not exists or sha(staged[path]) != expected)):
                message = "file already exists" if exists and not expected else "sha256 mismatch: the file changed since it was read"
                return 409, {"error": {"code": "conflict", "message": f"op {index} (write {path}): {message}"}}
            staged[path] = op["content"]
            results.append({"op": "write", "path": path, "sha256": sha(op["content"])})
        before = {path: self.notes.get(path) for path in {op["path"] for op in body["ops"]}}
        self.notes = staged
        commit = "" if self.no_commit else hashlib.sha256(f"{len(self.commits)}{body['reason']}".encode()).hexdigest()[:40]
        if commit:
            space = body["ops"][0]["path"].split("/", 1)[0]  # obs-srv prefixes the subject with the space
            self.commits.append({"hash": commit, "subject": f"{space}: {body['reason']}", "before": before,
                                 "files": {op["path"]: staged[op["path"]] for op in body["ops"]}})
        return 200, {"commit": commit, "results": results}
