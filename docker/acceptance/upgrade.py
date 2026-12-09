"""Exercise interruption and replay using two installed images and persistent volumes."""

import argparse
from collections import Counter
from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
from threading import Thread
import time
from urllib.parse import parse_qs

ROOT = "/var/lib/looper"
STATE = f"{ROOT}/acceptance"


class Receiver(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        method = self.path.removeprefix("/")
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        fields = parse_qs(raw)
        sequence = self.server.counts[method] + 1
        with self.server.journal.open("a") as stream:
            stream.write(json.dumps({"method": method, "sequence": sequence, "fields": fields}) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        self.server.counts[method] = sequence
        result = True
        if method == "getMe":
            result = {"id": 987, "is_bot": True, "first_name": "Synthetic", "username": "synthetic_bot"}
        elif method == "getUpdates":
            time.sleep(0.2)
            result = []
        elif method == "sendMessage":
            result = {
                "message_id": sequence, "date": 1, "text": fields.get("text", [""])[0],
                "chat": {"id": 1234, "type": "private"},
            }
        reply = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        try:
            self.wfile.write(reply)
        except BrokenPipeError:
            pass


@contextmanager
def receiver(directory):
    with HTTPServer(("0.0.0.0", 0), Receiver) as server:
        server.counts = Counter()
        server.journal = directory / "receiver.jsonl"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)


def report(line):
    print(line, flush=True)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as stream:
            stream.write(line + "\n\n")


def wait_for(description, predicate, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := predicate():
            return value
        time.sleep(0.5)
    raise AssertionError(f"Timed out waiting for {description}")


class Stack:
    def __init__(self, directory):
        self.env = os.environ | {
            "LOOPER_SECRETS_DIR": str(directory), "LOOPER_PULL_POLICY": "never",
            "LOOPER_PORT": str(20000 + secrets.randbelow(20000)),
            "LOOPER_INSTALL_CLAUDE_CODE": "0", "LOOPER_INSTALL_AGY": "0",
        }
        self.project = f"looper-acceptance-{secrets.token_hex(5)}"
        self.base_url = f"http://127.0.0.1:{self.env['LOOPER_PORT']}"
        for name in ("postgres_admin_password", "looper_db_password"):
            secret = directory / name
            secret.write_text(secrets.token_hex(32) + "\n")
            secret.chmod(0o444)
        self.token = None

    def docker(self, *args, timeout=20, check=True, data=None):
        return subprocess.run(["docker", *args], env=self.env, input=data, capture_output=True,
                              text=True, timeout=timeout, check=check)

    def compose(self, *args, fixture=False, **kwargs):
        files = ["-f", "compose.yaml"]
        if fixture:
            files += ["-f", "docker/acceptance/compose.yaml"]
        return self.docker("compose", "-p", self.project, *files, *args, **kwargs)

    def start(self, image, phase=None, *, fault=None, expected_error=None):
        self.env["LOOPER_IMAGE"] = image
        if phase:
            self.env["ACCEPTANCE_PHASE"] = phase
        self.env["ACCEPTANCE_FAULT"] = fault or ""
        result = self.compose("up", "-d", "--no-build", "--wait", "--wait-timeout", "150",
                              fixture=bool(phase), timeout=170, check=False)
        if expected_error:
            container = self.compose("ps", "-aq", "looper").stdout.strip()
            exit_code = self.docker("inspect", "-f", "{{.State.ExitCode}}", container).stdout.strip()
            logs = self.docker("logs", container)
            output = logs.stdout + logs.stderr
            assert result.returncode and exit_code not in {"0", "137"} and expected_error in output, output
            return output
        if result.returncode:
            raise AssertionError(result.stderr)
        self.token = self.exec("cat", f"{ROOT}/operator-token").stdout.strip()

    def exec(self, *args, **kwargs):
        return self.compose("exec", "-T", "looper", *args, **kwargs)

    def sql(self, statement):
        return self.compose("exec", "-T", "postgres", "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
                            "-U", "postgres", "-d", "looper", "-c", statement).stdout.strip()

    def http(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", int(self.env["LOOPER_PORT"]), timeout=5)
        try:
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def api(self, path, body):
        data = self.exec("python", "-c", """
from pathlib import Path
import sys
from urllib.request import ProxyHandler, Request, build_opener
token = Path("/var/lib/looper/operator-token").read_text().strip()
request = Request("http://127.0.0.1:8767/api/v1/" + sys.argv[1], data=sys.stdin.buffer.read(),
                  headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
with build_opener(ProxyHandler({})).open(request, timeout=10) as response:
    sys.stdout.buffer.write(response.read())
""", path, data=json.dumps(body), check=False)
        assert data.returncode == 0, (path, data.stderr)
        result = json.loads(data.stdout)
        assert result["status"] == "ok", (path, result)
        return result["result"]

    def events(self):
        output = self.exec("cat", f"{STATE}/submissions.jsonl", check=False)
        return [json.loads(line) for line in output.stdout.splitlines()]

    def stop(self, force):
        container = self.compose("ps", "-q", "looper").stdout.strip()
        assert container
        started = time.monotonic()
        operation = ("kill", "--signal=SIGKILL") if force else ("stop", "-t", "30")
        self.docker(*operation, container, timeout=40)
        elapsed = time.monotonic() - started
        code = self.docker("inspect", "-f", "{{.State.ExitCode}}", container).stdout.strip()
        logs = self.docker("logs", container)
        output = logs.stdout + logs.stderr
        if code == "137":
            category = "forced SIGKILL" if force else "Docker SIGKILL"
        elif "shutdown did not finish within 15 s" in output:
            category = "application deadline"
        elif code == "0":
            category = "normal exit"
        else:
            category = "unexpected exit"
        grace = self.docker("inspect", "-f", "{{.Config.StopTimeout}}", container).stdout.strip()
        report(f"{'SIGKILL' if force else 'SIGTERM'} to exit: {elapsed:.3f}s "
               f"({category}, code {code}, configured grace {grace})")
        assert category == ("forced SIGKILL" if force else "normal exit"), output[-5000:]
        if not force:
            assert "shutdown mode=" in output
            assert elapsed < 30.0
        assert grace == "30", f"expected 30 seconds of configured grace, got {grace}"

    def close(self):
        self.compose("down", "-v", "--remove-orphans", fixture="ACCEPTANCE_PHASE" in self.env, timeout=60)


def interruption(previous, candidate, force):
    with tempfile.TemporaryDirectory(prefix="looper-upgrade-") as tmp:
        directory = Path(tmp)
        with receiver(directory) as fake:
            stack = Stack(directory)
            stack.env["ACCEPTANCE_RECEIVER_PORT"] = str(fake.server_port)
            try:
                verify_interruption(stack, fake, previous, candidate, force)
            except Exception:
                logs = stack.compose("logs", "--tail", "250", check=False)
                errors = stack.exec("cat", f"{STATE}/agent-errors.log", check=False)
                print(logs.stdout + logs.stderr + errors.stdout, flush=True)
                raise
            finally:
                stack.close()


def verify_interruption(stack, fake, previous, candidate, force):
    stack.start(previous, "previous")
    token = stack.token
    prove_migration = os.getenv("ACCEPTANCE_PROVE_LADDER") == "1"
    marker = "SELECT applied_at FROM schema_migrations WHERE name='ladder'"
    column = ("SELECT count(*) FROM information_schema.columns "
              "WHERE table_schema='public' AND table_name='projects' AND column_name='ladder'")
    if prove_migration:
        assert stack.sql(marker) == "" and stack.sql(column) == "0"
    workspace = "/home/looper/project"
    stack.exec("mkdir", "-p", workspace)
    created = stack.api("tasks/create", {"requirement": "Send one confirmation", "project": {
        "name": "Upgrade acceptance", "work_dir": workspace,
    }})
    task = created["task_id"]
    stack.exec("tee", f"{STATE}/task-id", data=task)
    stack.api("ops/task_control/start", {"task_id": task})

    def workers():
        return [run for run in stack.api("runs/for_task", {"task_id": task})["runs"] if run["role"] == "worker"]

    def barrier():
        if stack.exec("test", "-s", f"{STATE}/agent-errors.log", check=False).returncode == 0:
            raise AssertionError("the synthetic runtime exited before the send barrier")
        if stack.exec("test", "-f", f"{STATE}/worker-blocked", check=False).returncode:
            return None
        runs = workers()
        return runs[0] if len(runs) == 1 and runs[0]["status"] == "running" else None

    old = wait_for("the previous Worker at the send barrier", barrier)
    sent = stack.events()
    assert [event["event"] for event in sent] == ["submit", "receipt"], sent
    initial = sent[-1]
    assert initial["task_id"] == task
    assert fake.counts["sendMessage"] == 1
    report(f"Barrier reached by task {task}, step {old['step_id']}, old run {old['id']}, "
           f"key {initial['key']}, external ID {initial['external_id']}")
    stack.stop(force)

    fail_online = prove_migration and not force
    if fail_online:
        stack.start(candidate, "candidate", fault="backup", expected_error="acceptance: simulated backup failure")
        assert stack.sql(marker) == "" and stack.sql(column) == "0"
        logs = stack.start(candidate, "candidate", fault="online",
                           expected_error="acceptance: simulated online validation failure")
        assert "backed up the database to" in logs
        assert stack.sql(marker) and stack.sql(column) == "1"
        assert not stack.sql("SELECT name FROM schema_migrations WHERE name='host_overload_failure_online'")
    stack.start(candidate, "candidate")
    assert stack.token == token, "operator token changed across the upgrade"

    def finished():
        detail = stack.api("tasks/detail", {"task_id": task})
        return detail if detail["status"] in {"completed", "failed", "stopped"} else None

    detail = wait_for("the resumed task to finish", finished)
    assert detail["status"] == "completed", detail
    assert [(step["step_key"], step["status"]) for step in detail["steps"]] == [("notify", "verified")]
    record = stack.api("runs/get", {"record_id": old["id"]})["record"]
    assert record["status"] == "interrupted" and record["finished_at"], record
    runs = workers()
    assert len(runs) == 2 and runs[0]["status"] == "interrupted", runs
    assert runs[0]["id"] == old["id"] != runs[1]["id"]
    assert runs[1]["step_id"] == old["step_id"] and runs[1]["status"] == "completed", runs
    sends = [row for row in map(json.loads, fake.journal.read_text().splitlines())
             if row["method"] == "sendMessage"]
    events = stack.events()
    submits = [event for event in events if event["event"] == "submit"]
    receipts = [event for event in events if event["event"] == "receipt"]
    assert len(sends) == 1, f"expected one actual Telegram HTTP send, got {len(sends)}"
    assert [event["phase"] for event in submits] == ["previous", "candidate"], submits
    assert [event["key"] for event in submits] == [initial["key"]] * 2, submits
    assert [event["external_id"] for event in receipts] == [initial["external_id"]] * 2, receipts
    rows = stack.sql("SELECT idempotency_key, state, external_id FROM channel_outbox "
                     "WHERE channel_id = 'channel-telegram' AND source = 'post' ORDER BY id")
    assert rows == f"{initial['key']}|sent|{initial['external_id']}", rows
    report(f"{'SIGKILL' if force else 'SIGTERM'}: 2 logical submissions, 1 sent outbox row, "
           "1 Telegram HTTP send, 1 interrupted run and 1 completed replacement")
    if prove_migration:
        stamp = stack.sql(marker)
        assert stamp and stack.sql(column) == "1"
        assert stack.sql("SELECT name FROM schema_migrations WHERE name='host_overload_failure_online'")
        if not fail_online:
            assert "backed up the database to" in stack.compose("logs", "looper").stdout
        stack.stop(False)
        stack.start(candidate, "candidate")
        assert stack.sql(marker) == stamp and stack.sql(column) == "1"
        assert stack.api("tasks/detail", {"task_id": task})["status"] == "completed"
        report("The candidate backed up the database, applied the ladder migration and preserved "
               "the migrated schema and task on a second start")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous-image", required=True)
    parser.add_argument("--candidate-image", required=True)
    args = parser.parse_args()
    for force in (False, True):
        interruption(args.previous_image, args.candidate_image, force)


if __name__ == "__main__":
    main()
