"""CI install pins for the installed-runtime check.

The installed workflow is the source of the package versions it installs.
``baselines/installed.json`` records the same package and version on each
pinned runtime's ``ci`` object. A pin change that leaves the baseline behind
fails an ordinary test, before the nightly job runs.

``LOOPER_INSTALLED_BASELINE=ci`` makes the installed check expect the workflow
pin. Any other run expects the baseline's ``version`` string.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

WORKFLOW = (
    Path(__file__).resolve().parents[2] / ".github" / "workflows" / "installed-tests.yml"
)
_INSTALL = re.compile(
    r"npm install -g --ignore-scripts (?P<package>@[A-Za-z0-9._/-]+)@(?P<version>[^\s;]+)"
)
_VERSION = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]*$")
_CI_ENV = re.compile(r"(?m)^[ ]*LOOPER_INSTALLED_BASELINE:[ ]*['\"]?ci['\"]?[ ]*$")
_ENVIRONMENTS = frozenset({"local", "ci"})


def workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def workflow_install_pins(text: str) -> dict[str, str]:
    """Package name to the literal version on each global install line."""
    found: dict[str, str] = {}
    for match in _INSTALL.finditer(text):
        package = match.group("package")
        version = match.group("version")
        if package in found:
            raise RuntimeError(f"workflow installs {package} more than once")
        if _VERSION.fullmatch(version) is None:
            raise RuntimeError(f"workflow pin for {package} is not a literal version")
        found[package] = version
    if not found:
        raise RuntimeError("workflow installs no pinned packages")
    return found


def selects_ci_baseline(text: str) -> bool:
    return _CI_ENV.search(text) is not None


def baseline_environment(name: str | None = None) -> str:
    value = os.environ.get("LOOPER_INSTALLED_BASELINE", "local") if name is None else name
    if value not in _ENVIRONMENTS:
        raise RuntimeError(
            "LOOPER_INSTALLED_BASELINE must be 'local' or 'ci', "
            f"not {value!r}"
        )
    return value


def ci_records(baseline: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    """Runtime to the CI package and version recorded in the baseline."""
    found: dict[str, dict[str, str]] = {}
    packages: dict[str, str] = {}
    for runtime, record in baseline.items():
        if not isinstance(record, Mapping) or "ci" not in record:
            continue
        ci = record["ci"]
        if not isinstance(ci, Mapping):
            raise RuntimeError(f"{runtime} ci record is not an object")
        package = ci.get("package")
        version = ci.get("version")
        if not isinstance(package, str) or not package.startswith("@"):
            raise RuntimeError(f"{runtime} ci package is not an npm package")
        if not isinstance(version, str) or _VERSION.fullmatch(version) is None:
            raise RuntimeError(f"{runtime} ci version is empty")
        if package in packages:
            raise RuntimeError(
                f"{package} is recorded for both {packages[package]} and {runtime}"
            )
        packages[package] = str(runtime)
        found[str(runtime)] = {"package": package, "version": version}
    return found


def expected_version(
    runtime: str,
    record: Mapping[str, Any],
    *,
    environment: str,
    pins: Mapping[str, str],
) -> str:
    """Version string the installed check compares with ``--version``."""
    environment = baseline_environment(environment)
    if environment == "ci" and "ci" in record:
        package = ci_records({runtime: record})[runtime]["package"]
        try:
            return pins[package]
        except KeyError as exc:
            raise RuntimeError(
                f"{runtime} CI package {package} is not installed by the workflow"
            ) from exc
    version = record.get("version")
    if not isinstance(version, str):
        raise RuntimeError(f"{runtime} baseline has no version")
    return version


def mismatch_message(
    runtime: str,
    probe_version: str,
    probe_exit: int,
    record: Mapping[str, Any] | None,
    *,
    environment: str | None = None,
    pins: Mapping[str, str] | None = None,
) -> str | None:
    """Failure text when the probe disagrees, otherwise ``None``."""
    environment = baseline_environment(environment)
    if pins is None:
        pins = workflow_install_pins(workflow_text()) if environment == "ci" else {}
    if not isinstance(record, Mapping):
        return (
            f"{runtime} version changed from None to {probe_version!r} "
            f"(exit {probe_exit}). The installed baseline has no record for it."
        )
    version = expected_version(runtime, record, environment=environment, pins=pins)
    if probe_version == version and probe_exit == record.get("exit_code"):
        return None
    if environment == "ci" and "ci" in record:
        hint = (
            "The CI expected version is the workflow install pin; "
            "the baseline ci record must record that same pin."
        )
    else:
        hint = (
            "The installed check fails until the baseline is refreshed: "
            "python -m tests.runtime_inventory.refresh"
        )
    return (
        f"{runtime} version changed from {version!r} to {probe_version!r} "
        f"(exit {probe_exit}, baseline {environment}). {hint}"
    )


def pin_disagreements(workflow: str, baseline: Mapping[str, Any]) -> list[str]:
    """How the workflow pins differ from the baseline's CI records."""
    problems: list[str] = []
    if not selects_ci_baseline(workflow):
        problems.append("installed workflow does not select the ci baseline")
    pins = workflow_install_pins(workflow)
    recorded = ci_records(baseline)
    by_package = {item["package"]: (runtime, item["version"]) for runtime, item in recorded.items()}
    if set(pins) != set(by_package):
        problems.append(
            "workflow packages "
            f"{sorted(pins)} != baseline ci packages {sorted(by_package)}"
        )
    for package, version in sorted(pins.items()):
        if package not in by_package:
            continue
        runtime, recorded_version = by_package[package]
        if version != recorded_version:
            problems.append(
                f"{runtime} workflow pin {version!r} != baseline ci version {recorded_version!r}"
            )
    return problems


def preserve_ci(previous: Mapping[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    """Keep a recorded CI pin when a local refresh rewrites ``version``."""
    if "ci" in previous:
        record["ci"] = previous["ci"]
    return record
