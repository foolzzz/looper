"""Unit tests for scripts/build-standalone-runtime.py helper functions and audit rules."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "build-standalone-runtime.py"
PINS_PATH = REPO_ROOT / "desktop" / "scripts" / "standalone-pins.json"


def _load_builder_module():
    spec = importlib.util.spec_from_file_location("build_standalone_runtime", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_standalone_pins_schema_and_hashes():
    pins = json.loads(PINS_PATH.read_text(encoding="utf-8"))
    assert pins["schemaVersion"] == 1
    assert pins["arch"] == "arm64"
    for key in ("python", "postgres"):
        entry = pins[key]
        assert entry["url"].startswith("https://")
        assert len(entry["sha256"]) == 64
        int(entry["sha256"], 16)
    assert pins["postgres"]["major"] >= 17


def test_parse_otool_deps_and_allowed_checks():
    mod = _load_builder_module()
    sample = (
        "/tmp/postgres:\n"
        "\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0, current version 1356.0.0)\n"
        "\t@loader_path/../lib/libssl.3.dylib (compatibility version 3.0.0, current version 3.0.0)\n"
        "\t/opt/homebrew/opt/zstd/lib/libzstd.1.dylib (compatibility version 1.0.0, current version 1.5.7)\n"
    )
    deps = mod.parse_otool_deps(sample)
    assert deps == [
        "/usr/lib/libSystem.B.dylib",
        "@loader_path/../lib/libssl.3.dylib",
        "/opt/homebrew/opt/zstd/lib/libzstd.1.dylib",
    ]
    assert mod.is_allowed_dep(deps[0]) is True
    assert mod.is_allowed_dep(deps[1]) is True
    assert mod.is_allowed_dep(deps[2]) is False


def test_parse_otool_deps_handles_universal2_multi_arch_headers():
    mod = _load_builder_module()
    universal_out = (
        "/Users/dev/site-packages/_rust.abi3.so (architecture x86_64):\n"
        "\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0, current version 1351.0.0)\n"
        "/Users/dev/site-packages/_rust.abi3.so (architecture arm64):\n"
        "\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0, current version 1351.0.0)\n"
    )
    assert mod.parse_otool_deps(universal_out) == ["/usr/lib/libSystem.B.dylib"]


def test_wrapper_templates_use_relative_python_and_no_hardcoded_paths():
    mod = _load_builder_module()
    for name in ("looper", "loopercli", "looper-edit"):
        script = mod.WRAPPER_TEMPLATES[name]
        assert script.startswith("#!/bin/sh\n")
        assert '"$SCRIPT_DIR/python3"' in script
        assert "/Users/" not in script
        assert "/opt/homebrew/" not in script


def test_compute_tree_digest_ignores_manifest_and_is_deterministic(tmp_path: Path):
    mod = _load_builder_module()
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "manifest.json").write_text('{"v": 1}', encoding="utf-8")
    d1 = mod.compute_tree_digest(tmp_path)
    (tmp_path / "manifest.json").write_text('{"v": 2}', encoding="utf-8")
    d2 = mod.compute_tree_digest(tmp_path)
    assert d1 == d2
    (tmp_path / "a.txt").write_text("changed", encoding="utf-8")
    assert mod.compute_tree_digest(tmp_path) != d1


def test_safe_extract_tar_rejects_path_traversal(tmp_path: Path):
    import io
    import tarfile

    mod = _load_builder_module()
    bad_tar = tmp_path / "bad.tar.gz"
    with tarfile.open(bad_tar, "w:gz") as tf:
        info = tarfile.TarInfo(name="../escape.txt")
        data = b"nope"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

    with pytest.raises(RuntimeError, match="Unsafe tar member path"):
        mod.safe_extract_tar(bad_tar, tmp_path / "out")
