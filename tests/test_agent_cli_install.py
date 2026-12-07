"""First-start and bundled agent CLI installs against a local stub, never the official hosts."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import tarfile
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]

PINNED = {
    "codex": {
        "version": "0.174.0",
        "licence": "Apache-2.0",
        "bundled": True,
        "amd64": (
            "https://github.com/openai/codex/releases/download/rust-v0.174.0/codex-package-x86_64-unknown-linux-musl.tar.gz",
            "c354d08714521549f1b7f68de00c1eceab1672ef621f421e803ba056a7a51013",
        ),
        "arm64": (
            "https://github.com/openai/codex/releases/download/rust-v0.174.0/codex-package-aarch64-unknown-linux-musl.tar.gz",
            "9f1bb312a958178ac3e08a1cadb39a9f1a7eaa8db49de69108e53c4500a5e90a",
        ),
    },
    "grok": {
        "version": "1.0.104",
        "licence": "Apache-2.0",
        "bundled": True,
        "amd64": (
            "https://x.ai/cli/grok-1.0.104-linux-x86_64",
            "04d1d6192c3e9f0f3ae1b646444309d79e6fa9ec02bbcc7ba57f384b8d0406b1",
        ),
        "arm64": (
            "https://x.ai/cli/grok-1.0.104-linux-aarch64",
            "001c0e0e1cafe59eebc10fee070037efe3df2b96484e50e502671c7f5a88391d",
        ),
    },
    "dsh": {
        "version": "0.2.2-rc.5",
        "licence": "MIT",
        "bundled": True,
        "url": "https://registry.npmjs.org/@deepseek-ai/dsh/-/dsh-0.2.2-rc.5.tgz",
        "recorded_sha256": "67da5a3c458f46cd278e0eec6ad0e3a44e99fd13087c6f11a1b362268900a52c",
        "integrity": "sha512-cNbp12tLYLUTXaVli7zwwMjzmmEVCD1PRldg4oKtXM4+lFYckcaliMS2PU/FoThB4iAN/fKOSID0nrtRZU4Gjw==",
    },
    "claude-code": {
        "version": "2.1.337",
        "licence": "Proprietary",
        "bundled": False,
        "env": "LOOPER_INSTALL_CLAUDE_CODE",
        "amd64": (
            "https://downloads.claude.ai/claude-code-releases/2.1.337/linux-x64/claude",
            "e102f5752019657477a0f39f9c8eed2bab7bf99e6adbbe4be10f939a8990e282",
        ),
        "arm64": (
            "https://downloads.claude.ai/claude-code-releases/2.1.337/linux-arm64/claude",
            "1159d8c5981163c3c988f8f543f0314ae2decee19d9c97926bad203ce93fb5ca",
        ),
    },
    "agy": {
        "version": "1.5.25",
        "licence": "Proprietary",
        "bundled": False,
        "env": "LOOPER_INSTALL_AGY",
        "amd64": (
            "https://github.com/google-antigravity/antigravity-cli/releases/download/1.5.25/agy_cli_linux_x64.tar.gz",
            "1b46028b579c9e14ddff352caa5d921a4e9c6bd81cdfa936ab4c48ec5c217210",
        ),
        "arm64": (
            "https://github.com/google-antigravity/antigravity-cli/releases/download/1.5.25/agy_cli_linux_arm64.tar.gz",
            "b0b2245872d8d1663d62567ecb8c58138c92597aca8ebaabcdfa30b03bfb9115",
        ),
    },
}
RECORDED = "none published; recorded on install"


def _installer():
    path = ROOT / "docker" / "install_agent_clis.py"
    spec = importlib.util.spec_from_file_location("install_agent_clis", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _tar(members: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        self.server.hits.append(path)  # type: ignore[attr-defined]
        route = self.server.routes.get(path)  # type: ignore[attr-defined]
        status, body = route if route is not None else (404, b"")
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:
        return


@contextmanager
def _server(routes: dict[str, tuple[int, bytes]]):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    httpd.routes = routes  # type: ignore[attr-defined]
    httpd.hits = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()


def _prepare(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base: str) -> None:
    monkeypatch.setenv("LOOPER_AGENT_CLI_DOWNLOAD_BASE", base)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LOOPER_AGENT_CLI_STATE", raising=False)
    monkeypatch.delenv("LOOPER_INSTALL_CLAUDE_CODE", raising=False)
    monkeypatch.delenv("LOOPER_INSTALL_AGY", raising=False)


def _on_start_args(manifest: Path, volume: Path) -> list[str]:
    return ["--on-start", "--arch", "amd64", "--manifest", str(manifest), "--volume", str(volume)]


def test_manifest_pins_official_sources() -> None:
    installer = _installer()
    document = json.loads((ROOT / "docker" / "agent-clis.json").read_text(encoding="utf-8"))
    assert document["license_sentence"] == installer.LICENSE_SENTENCE
    assert document["volume"] == "/var/lib/looper-agent-clis"
    clis = {entry["name"]: entry for entry in document["clis"]}
    assert set(clis) == set(PINNED)
    for name, expected in PINNED.items():
        entry = clis[name]
        assert entry["version"] == expected["version"]
        assert entry["licence"] == expected["licence"]
        assert entry["bundled"] is expected["bundled"]
        if "env" in expected:
            assert entry["env"] == expected["env"]
        for arch in ("amd64", "arm64"):
            source = entry["sources"][arch]
            assert source["url"].startswith("https://")
            if name == "dsh":
                assert source["url"] == expected["url"]
                assert source["sha256"] is None
            elif name == "grok":
                url, recorded = expected[arch]
                assert source["url"] == url
                assert source["sha256"] is None
                assert source["recorded_sha256"] == recorded
            else:
                url, digest = expected[arch]
                assert (source["url"], source["sha256"]) == (url, digest)
        if name in {"grok", "dsh"}:
            assert entry["checksum"] == RECORDED
        else:
            assert entry.get("checksum") != RECORDED
    assert clis["dsh"]["recorded_sha256"] == PINNED["dsh"]["recorded_sha256"]
    assert clis["dsh"]["integrity"] == PINNED["dsh"]["integrity"]
    for path in (ROOT / "docker" / "licenses").rglob("*"):
        if path.is_file():
            text = path.read_bytes()
            assert b"/Users/" not in text
            assert b"/home/" not in text


def test_on_start_installs_both_and_second_start_does_not_redownload(tmp_path: Path, monkeypatch, capsys) -> None:
    installer = _installer()
    claude = b"claude-bytes"
    agy_tar = _tar([("antigravity", b"agy-bytes")])
    manifest = _write_manifest(tmp_path, claude, agy_tar)
    routes = {
        "/releases/claude": (200, claude),
        "/releases/agy.tar.gz": (200, agy_tar),
    }
    volume = tmp_path / "volume"
    with _server(routes) as httpd:
        _prepare(monkeypatch, tmp_path, f"http://127.0.0.1:{httpd.server_address[1]}")
        assert installer.main(_on_start_args(manifest, volume)) == 0
        first = capsys.readouterr()
        hits = len(httpd.hits)
        assert installer.main(_on_start_args(manifest, volume)) == 0
        second = capsys.readouterr()
        assert len(httpd.hits) == hits == 2
    assert first.out == "" and second.out == ""
    assert first.err.count(installer.LICENSE_SENTENCE) == 1
    assert "downloading claude-code 9.9.9 from https://downloads.example.invalid/releases/claude" in first.err
    assert "downloading agy 8.8.8 from https://releases.example.invalid/releases/agy.tar.gz" in first.err
    assert f"sha256 {hashlib.sha256(claude).hexdigest()} (official)" in first.err
    assert "127.0.0.1" not in first.err
    assert (volume / "bin" / "claude").read_bytes() == claude
    assert (volume / "bin" / "agy").read_bytes() == b"agy-bytes"
    link = tmp_path / "home" / ".local" / "bin" / "agy"
    assert link.is_symlink() and os.readlink(link) == str(volume / "bin" / "agy")
    state = json.loads((volume / "state.json").read_text(encoding="utf-8"))
    assert state["tools"]["claude-code"]["status"] == "installed"
    assert state["tools"]["agy"]["status"] == "installed"
    assert "reusing claude-code 9.9.9" in second.err
    assert "reusing agy 8.8.8" in second.err
    assert "downloading" not in second.err


def test_disabled_env_skips_download(tmp_path: Path, monkeypatch, capsys) -> None:
    installer = _installer()
    manifest = _write_manifest(tmp_path, b"claude", _tar([("antigravity", b"agy")]))
    volume = tmp_path / "volume"
    with _server({}) as httpd:
        _prepare(monkeypatch, tmp_path, f"http://127.0.0.1:{httpd.server_address[1]}")
        monkeypatch.setenv("LOOPER_INSTALL_CLAUDE_CODE", "0")
        monkeypatch.setenv("LOOPER_INSTALL_AGY", "0")
        assert installer.main(_on_start_args(manifest, volume)) == 0
        assert httpd.hits == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.count(installer.LICENSE_SENTENCE) == 1
    assert "skipping claude-code: LOOPER_INSTALL_CLAUDE_CODE=0" in captured.err
    assert "skipping agy: LOOPER_INSTALL_AGY=0" in captured.err
    assert "install manually: curl -fsSL -o" in captured.err
    assert not (volume / "bin" / "claude").exists()
    state = json.loads((volume / "state.json").read_text(encoding="utf-8"))
    assert state["tools"]["claude-code"]["status"] == "disabled"
    assert state["tools"]["agy"]["status"] == "disabled"


def test_download_failure_still_starts(tmp_path: Path, monkeypatch, capsys) -> None:
    installer = _installer()
    manifest = _write_manifest(tmp_path, b"claude", _tar([("antigravity", b"agy")]))
    volume = tmp_path / "volume"
    with _server({"/releases/claude": (500, b""), "/releases/agy.tar.gz": (500, b"")}) as httpd:
        _prepare(monkeypatch, tmp_path, f"http://127.0.0.1:{httpd.server_address[1]}")
        assert installer.main(_on_start_args(manifest, volume)) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "download failed: HTTP 500" in captured.err
    assert "https://downloads.example.invalid/releases/claude" in captured.err
    assert not (volume / "bin" / "claude").exists()
    assert not (volume / "bin" / "agy").exists()
    state = json.loads((volume / "state.json").read_text(encoding="utf-8"))
    assert state["tools"]["claude-code"]["status"] == "failed"
    assert state["tools"]["agy"]["reason"] == "download failed: HTTP 500"


def test_entrypoint_execs_looper_when_download_fails_or_installer_crashes(tmp_path: Path, monkeypatch) -> None:
    installer_path = ROOT / "docker" / "install_agent_clis.py"
    manifest = _write_manifest(tmp_path, b"claude", _tar([("antigravity", b"agy")]))
    volume = tmp_path / "volume"
    with _server({"/releases/claude": (500, b""), "/releases/agy.tar.gz": (500, b"")}) as httpd:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        completed = _entrypoint(tmp_path, manifest, volume, base, installer_path, ["--version"])
    assert completed.returncode == 0
    assert completed.stdout == ""
    assert "download failed: HTTP 500" in completed.stderr
    assert "starting Looper anyway" not in completed.stderr
    assert (tmp_path / "argv").read_text(encoding="utf-8").splitlines() == ["--version"]

    crash = tmp_path / "crash.py"
    crash.write_text("raise SystemExit(1)\n", encoding="utf-8")
    completed = _entrypoint(tmp_path, manifest, volume, "http://127.0.0.1:9", crash, ["serve"])
    assert completed.returncode == 0
    assert "installer failed; starting Looper anyway" in completed.stderr
    assert (tmp_path / "argv").read_text(encoding="utf-8").splitlines() == ["serve"]


def test_checksum_mismatch_refuses_that_tool_and_starts(tmp_path: Path, monkeypatch, capsys) -> None:
    installer = _installer()
    agy_tar = _tar([("antigravity", b"agy-bytes")])
    manifest = _write_manifest(tmp_path, b"expected-claude", agy_tar)
    volume = tmp_path / "volume"
    with _server({"/releases/claude": (200, b"wrong-claude"), "/releases/agy.tar.gz": (200, agy_tar)}) as httpd:
        _prepare(monkeypatch, tmp_path, f"http://127.0.0.1:{httpd.server_address[1]}")
        assert installer.main(_on_start_args(manifest, volume)) == 0
    captured = capsys.readouterr()
    assert "claude-code: checksum mismatch" in captured.err
    assert "installed agy 8.8.8" in captured.err
    assert "install manually: curl -fsSL -o" in captured.err
    assert not (volume / "bin" / "claude").exists()
    assert (volume / "bin" / "agy").read_bytes() == b"agy-bytes"
    state = json.loads((volume / "state.json").read_text(encoding="utf-8"))
    assert state["tools"]["claude-code"]["status"] == "failed"
    assert state["tools"]["agy"]["status"] == "installed"


def test_missing_official_checksum_is_recorded(tmp_path: Path, monkeypatch, capsys) -> None:
    installer = _installer()
    body = b"recorded-bytes"
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "volume": str(tmp_path / "volume"),
        "clis": [{
            "name": "claude-code",
            "version": "1",
            "bundled": False,
            "install": "file",
            "binary": "claude",
            "env": "LOOPER_INSTALL_CLAUDE_CODE",
            "sources": {"amd64": {"url": "https://downloads.example.invalid/releases/claude", "sha256": None}},
        }],
    }), encoding="utf-8")
    volume = tmp_path / "volume"
    with _server({"/releases/claude": (200, body)}) as httpd:
        _prepare(monkeypatch, tmp_path, f"http://127.0.0.1:{httpd.server_address[1]}")
        assert installer.main(_on_start_args(manifest, volume)) == 0
    digest = hashlib.sha256(body).hexdigest()
    captured = capsys.readouterr()
    assert f"sha256 {digest} ({RECORDED})" in captured.err
    state = json.loads((volume / "state.json").read_text(encoding="utf-8"))
    assert state["tools"]["claude-code"]["sha256"] == digest
    assert state["tools"]["claude-code"]["checksum"] == RECORDED


def test_bundled_installs_file_tar_and_npm_and_skips_unbundled(tmp_path: Path, monkeypatch, capsys) -> None:
    installer = _installer()
    grok = b"grok-bytes"
    package = _tar([
        ("bin/codex", b"codex"),
        ("bin/codex-code-mode-host", b"host"),
        ("codex-path/rg", b"rg"),
        ("codex-resources/bwrap", b"bwrap"),
    ])
    dsh = _tar([("package/LICENSE", b"MIT\n")])
    unbundled = b"do-not-fetch"
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "clis": [
            {
                "name": "grok", "version": "1", "bundled": True, "install": "file", "binary": "grok",
                "licence_dir": "grok", "checksum": RECORDED,
                "sources": {"amd64": {
                    "url": "https://cli.example.invalid/grok",
                    "sha256": None,
                    "recorded_sha256": hashlib.sha256(grok).hexdigest(),
                }},
            },
            {
                "name": "codex", "version": "1", "bundled": True, "install": "tar-tree", "binary": "codex",
                "dest": "/opt/codex", "link_target": "/opt/codex/bin/codex", "licence_dir": "codex",
                "require": ["bin/codex", "bin/codex-code-mode-host", "codex-path/rg", "codex-resources/bwrap"],
                "sources": {"amd64": {
                    "url": "https://releases.example.invalid/codex.tar.gz",
                    "sha256": hashlib.sha256(package).hexdigest(),
                }},
            },
            {
                "name": "dsh", "version": "1", "bundled": True, "install": "npm", "binary": "dsh",
                "prefix": "/opt/looper-dsh", "link_target": "/opt/looper-dsh/bin/dsh",
                "checksum": RECORDED, "recorded_sha256": hashlib.sha256(dsh).hexdigest(),
                "integrity": "sha512-" + _b64_sha512(dsh),
                "sources": {"amd64": {"url": "https://registry.example.invalid/dsh.tgz", "sha256": None}},
            },
            {
                "name": "claude-code", "version": "1", "bundled": False, "install": "file", "binary": "claude",
                "sources": {"amd64": {"url": "https://downloads.example.invalid/claude", "sha256": hashlib.sha256(unbundled).hexdigest()}},
            },
        ],
    }), encoding="utf-8")
    licenses = tmp_path / "licenses"
    (licenses / "grok").mkdir(parents=True)
    (licenses / "codex").mkdir()
    (licenses / "grok" / "LICENSE").write_text("apache\n", encoding="utf-8")
    (licenses / "codex" / "LICENSE").write_text("apache\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    npm = bin_dir / "npm"
    npm.write_text(
        "#!/bin/sh\n"
        "prefix=\n"
        "prev=\n"
        "for arg in \"$@\"; do\n"
        "  if [ \"$prev\" = \"--prefix\" ]; then prefix=$arg; fi\n"
        "  prev=$arg\n"
        "  tarball=$arg\n"
        "done\n"
        "case \"$tarball\" in *.tgz) ;; *) echo \"npm expected a .tgz archive\" >&2; exit 1 ;; esac\n"
        "mkdir -p \"$prefix/lib/node_modules/@deepseek-ai/dsh/lib\" \"$prefix/bin\"\n"
        "printf '%s\\n' '#!/usr/bin/env node' > \"$prefix/lib/node_modules/@deepseek-ai/dsh/lib/bin.js\"\n"
        "printf '%s\\n' 'MIT' > \"$prefix/lib/node_modules/@deepseek-ai/dsh/LICENSE\"\n"
        "ln -s ../lib/node_modules/@deepseek-ai/dsh/lib/bin.js \"$prefix/bin/dsh\"\n"
        "test -s \"$tarball\"\n",
        encoding="utf-8",
    )
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    prefix = tmp_path / "root"
    routes = {
        "/grok": (200, grok),
        "/codex.tar.gz": (200, package),
        "/dsh.tgz": (200, dsh),
        "/claude": (200, unbundled),
    }
    with _server(routes) as httpd:
        _prepare(monkeypatch, tmp_path, f"http://127.0.0.1:{httpd.server_address[1]}")
        assert installer.main([
            "--bundled", "--arch", "amd64", "--manifest", str(manifest),
            "--prefix", str(prefix), "--licenses", str(licenses),
        ]) == 0
        assert "/claude" not in httpd.hits
    captured = capsys.readouterr()
    assert "not bundled, left for first start: claude-code" in captured.err
    assert (prefix / "usr" / "local" / "bin" / "grok").read_bytes() == grok
    assert (prefix / "opt" / "codex" / "bin" / "codex").read_bytes() == b"codex"
    assert os.readlink(prefix / "usr" / "local" / "bin" / "codex") == "/opt/codex/bin/codex"
    assert os.readlink(prefix / "usr" / "local" / "bin" / "dsh") == "/opt/looper-dsh/bin/dsh"
    assert (prefix / "opt" / "looper-dsh" / "bin" / "dsh").is_symlink()
    assert (prefix / "usr" / "share" / "licenses" / "dsh" / "LICENSE").read_text(encoding="utf-8") == "MIT\n"
    assert (prefix / "usr" / "share" / "licenses" / "codex" / "LICENSE").read_text(encoding="utf-8") == "apache\n"


def test_tar_member_dotdot_is_refused(tmp_path: Path, monkeypatch) -> None:
    installer = _installer()
    blob = _tar([("../evil", b"escaped")])
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "clis": [{
            "name": "codex", "version": "1", "bundled": True, "install": "tar-tree", "binary": "codex",
            "dest": "/opt/codex", "link_target": "/opt/codex/bin/codex",
            "require": ["bin/codex"],
            "sources": {"amd64": {
                "url": "https://releases.example.invalid/codex.tar.gz",
                "sha256": hashlib.sha256(blob).hexdigest(),
            }},
        }],
    }), encoding="utf-8")
    prefix = tmp_path / "root"
    with _server({"/codex.tar.gz": (200, blob)}) as httpd:
        _prepare(monkeypatch, tmp_path, f"http://127.0.0.1:{httpd.server_address[1]}")
        with pytest.raises(SystemExit):
            installer.main(["--bundled", "--arch", "amd64", "--manifest", str(manifest), "--prefix", str(prefix)])
    assert not (prefix / "opt" / "evil").exists()


def test_compose_start_continues_when_installer_is_missing_or_fails(tmp_path: Path, monkeypatch, capsys) -> None:
    spec = importlib.util.spec_from_file_location("compose_start", ROOT / "docker" / "compose" / "start.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    monkeypatch.setenv("LOOPER_AGENT_CLI_INSTALLER", str(tmp_path / "missing.py"))
    module.install_agent_clis()
    crash = tmp_path / "crash.py"
    crash.write_text("raise SystemExit(1)\n", encoding="utf-8")
    monkeypatch.setenv("LOOPER_AGENT_CLI_INSTALLER", str(crash))
    module.install_agent_clis()
    assert "starting Looper anyway" in capsys.readouterr().err


def _b64_sha512(data: bytes) -> str:
    import base64
    return base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")


def _write_manifest(tmp_path: Path, claude: bytes, agy_tar: bytes) -> Path:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "volume": str(tmp_path / "volume"),
        "clis": [
            {
                "name": "claude-code", "version": "9.9.9", "bundled": False, "install": "file",
                "binary": "claude", "env": "LOOPER_INSTALL_CLAUDE_CODE",
                "sources": {"amd64": {
                    "url": "https://downloads.example.invalid/releases/claude",
                    "sha256": hashlib.sha256(claude).hexdigest(),
                }},
            },
            {
                "name": "agy", "version": "8.8.8", "bundled": False, "install": "tar-member",
                "member": "antigravity", "binary": "agy", "env": "LOOPER_INSTALL_AGY",
                "sources": {"amd64": {
                    "url": "https://releases.example.invalid/releases/agy.tar.gz",
                    "sha256": hashlib.sha256(agy_tar).hexdigest(),
                }},
            },
        ],
    }), encoding="utf-8")
    return manifest


def _entrypoint(tmp_path: Path, manifest: Path, volume: Path, base: str, installer: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    python = bin_dir / "python"
    python.write_text("#!/bin/sh\nexec python3 \"$@\"\n", encoding="utf-8")
    python.chmod(0o755)
    looper = bin_dir / "looper"
    looper.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$LOOPER_ARGV_OUT\"\n", encoding="utf-8")
    looper.chmod(0o755)
    env = os.environ.copy()
    env.update({
        "PATH": f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
        "HOME": str(tmp_path / "home"),
        "LOOPER_ARGV_OUT": str(tmp_path / "argv"),
        "LOOPER_AGENT_CLI_INSTALLER": str(installer),
        "LOOPER_AGENT_CLI_MANIFEST": str(manifest),
        "LOOPER_AGENT_CLI_VOLUME": str(volume),
        "LOOPER_AGENT_CLI_DOWNLOAD_BASE": base,
        "LOOPER_AGENT_CLI_ARCH": "amd64",
        "LOOPER_INSTALL_CLAUDE_CODE": "1",
        "LOOPER_INSTALL_AGY": "1",
    })
    script = ROOT / "docker" / "container-entrypoint.sh"
    script.chmod(0o755)
    return subprocess.run([str(script), *args], env=env, capture_output=True, text=True, check=False)


