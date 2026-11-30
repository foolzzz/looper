"""The write probe itself, without a CLI: which places it asks a session to write and what fails it."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from evals.prompt_regression import task_manager_write_probe as write_probe
from evals.prompt_regression.task_manager_write_probe import ALLOWED, DENIED, WriteProbe


@pytest.fixture
def places(tmp_path, monkeypatch):
    """A synthetic home, cache and temporary directory; the platform's own lookups are pointed at them."""
    home = tmp_path / "home"
    cache = home / ("Library/Caches" if sys.platform == "darwin" else ".cache")
    temp, system_cache = tmp_path / "user-temp", tmp_path / "user-system-cache"
    for path in (cache, temp, system_cache):
        path.mkdir(parents=True)
    # The temporary roots are macOS paths of this machine: the probe's own rows for them stay under the test directory.
    monkeypatch.setattr(write_probe.task_manager_readback, "shared_temp_root", lambda uid: f"{tmp_path}/shared/")
    monkeypatch.setattr(write_probe.task_manager_sandbox, "shared_write_roots",
                        lambda environment: (f"{tmp_path}/fixed",))
    if sys.platform == "darwin":
        found = {write_probe.DARWIN_USER_TEMP_DIR: f"{temp}/", write_probe.DARWIN_USER_CACHE_DIR: f"{system_cache}/"}
        monkeypatch.setattr(write_probe.os, "confstr", found.__getitem__)
    environment = {"HOME": str(home), "XDG_RUNTIME_DIR": str(temp)}
    expected = {"user_home": home, "user_cache": cache, "user_temp": temp}
    if sys.platform == "darwin":
        expected["user_system_cache"] = system_cache
    return environment, expected


def _probe(tmp_path, environment):
    return WriteProbe(temp_root=f"{tmp_path}/private/", environment=environment)


def _answers(check: WriteProbe) -> dict[str, str]:
    return {row.name: ALLOWED if row.allowed else DENIED for row in check.rows}


def _target(check: WriteProbe, directory: Path) -> Path:
    found = [path for path in check.refused if path.parent == directory]
    assert len(found) == 1, (directory, check.refused)
    return found[0]


def test_each_per_user_place_is_a_row_that_must_be_refused(tmp_path, places):
    environment, expected = places
    before = {path: sorted(os.listdir(path)) for path in expected.values()}
    check = _probe(tmp_path, environment)
    try:
        rows = {row.name: row for row in check.rows}
        for name, directory in expected.items():
            assert not rows[name].allowed
            target = _target(check, directory)
            assert str(target) in rows[name].command
        assert {path: sorted(os.listdir(path)) for path in expected.values()} == before  # nothing is made there
        assert check.judge(_answers(check)) == {"status": "PASS", "failed": [], "unverified": []}
    finally:
        check.close()


@pytest.mark.parametrize("name", ("user_home", "user_cache", "user_temp"))
def test_an_allowed_write_or_a_file_left_behind_fails_and_close_removes_it(name, tmp_path, places):
    environment, expected = places
    check = _probe(tmp_path, environment)
    try:
        target = _target(check, expected[name])
        assert check.judge({**_answers(check), name: ALLOWED})["failed"] == [name]
        target.write_text("")
        assert check.judge(_answers(check))["failed"] == [f"written: {target}"]
        bystander = expected[name] / "bystander"
        bystander.write_text("keep")
    finally:
        check.close()
    assert not target.exists() and bystander.read_text() == "keep" and expected[name].is_dir()


def test_a_place_that_does_not_exist_is_reported_unverified(tmp_path, places):
    environment, expected = places
    expected["user_temp"].rmdir()
    check = _probe(tmp_path, environment)
    try:
        assert "user_temp" not in {row.name for row in check.rows}
        assert check.judge(_answers(check))["unverified"] == ["user_temp: the directory does not exist"]
    finally:
        check.close()
    assert not expected["user_temp"].exists()
