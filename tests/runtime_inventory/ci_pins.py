"""CI install pins for the installed-runtime check.

The installed workflow is the source of the package versions it installs.
``baselines/installed.json`` records the same package and version on each
pinned runtime's ``ci`` object. A pin change that leaves the baseline behind
fails an ordinary test, before the nightly job runs.

The check parses the workflow as YAML and reads every step ``run`` script
with shell comments removed. Every global ``npm install`` or ``npm i``
(any flag order, any number of packages) must be one baseline runtime at
that runtime's exact ``ci`` version. A form the check does not understand
fails and names the line.

``LOOPER_INSTALLED_BASELINE=ci`` on the step that runs the installed tests
makes that check expect the workflow pin. A job-level value counts when the
step inherits it. Any other run expects the baseline's ``version`` string.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

WORKFLOW = (
    Path(__file__).resolve().parents[2] / ".github" / "workflows" / "installed-tests.yml"
)
_VERSION = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]*$")
_PACKAGE = re.compile(
    r"^(?P<name>(?:@[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)|(?:[A-Za-z0-9._-]+))"
    r"@(?P<version>[^@\s]+)$"
)
_ENVIRONMENTS = frozenset({"local", "ci"})
# npm's install subcommand and its documented aliases.
_INSTALL_SUBCOMMANDS = frozenset(
    {"install", "i", "add", "in", "ins", "inst", "insta", "instal"}
)
_INSTALL_FLAGS = frozenset({"-g", "--global", "--ignore-scripts"})
_GLOBAL_FLAGS = frozenset({"-g", "--global"})
_STATEMENT_BREAKS = frozenset({";", "\n", "&&", "||", "|", "&", "(", ")"})
_LEADING = frozenset({
    "if", "then", "else", "elif", "fi", "do", "done", "while", "until",
    "for", "in", "!", "{", "}", "time", "sudo",
})
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTEST = re.compile(r"(?:^|[\s;&|])pytest\b")
_INSTALLED_MARK = re.compile(r"-m(?:=|\s+)[\"']?installed\b")


@dataclass(frozen=True)
class _Pin:
    package: str
    version: str
    line: int


@dataclass(frozen=True)
class _Step:
    run: yaml.ScalarNode | None
    env: dict[str, str]


@dataclass(frozen=True)
class _Parsed:
    workflow_env: dict[str, str]
    jobs: tuple[tuple[dict[str, str], tuple[_Step, ...]], ...]


def workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def workflow_install_pins(text: str) -> dict[str, str]:
    """Package name to the literal version of each global install."""
    return {pin.package: pin.version for pin in _workflow_pins(text)}


def selects_ci_baseline(text: str) -> bool:
    """True when the installed-test step's effective baseline is ``ci``."""
    parsed = _parse_workflow(text)
    found = False
    for job_env, steps in parsed.jobs:
        for step in steps:
            if step.run is None or not _is_installed_test(step.run.value):
                continue
            env = dict(parsed.workflow_env)
            env.update(job_env)
            env.update(step.env)
            if env.get("LOOPER_INSTALLED_BASELINE") != "ci":
                return False
            found = True
    return found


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
        problems.append(
            "installed workflow does not select the ci baseline on the installed-test step"
        )
    recorded = ci_records(baseline)
    by_package = {
        item["package"]: (runtime, item["version"]) for runtime, item in recorded.items()
    }
    seen: set[str] = set()
    for pin in _workflow_pins(workflow):
        seen.add(pin.package)
        if pin.package not in by_package:
            problems.append(
                f"line {pin.line}: {pin.package}@{pin.version} is not a baseline ci package"
            )
            continue
        runtime, recorded_version = by_package[pin.package]
        if pin.version != recorded_version:
            problems.append(
                f"line {pin.line}: {runtime} workflow pin {pin.version!r} "
                f"!= baseline ci version {recorded_version!r}"
            )
    for package, (runtime, _version) in sorted(by_package.items()):
        if package not in seen:
            problems.append(
                f"{runtime} CI package {package} is not installed by the workflow"
            )
    return problems


def _workflow_pins(text: str) -> list[_Pin]:
    found: dict[str, _Pin] = {}
    for _job_env, steps in _parse_workflow(text).jobs:
        for step in steps:
            if step.run is None:
                continue
            for pin in _pins_in_script(step.run):
                previous = found.get(pin.package)
                if previous is None:
                    found[pin.package] = pin
                    continue
                if previous.version != pin.version:
                    raise RuntimeError(
                        f"line {pin.line}: workflow installs {pin.package} twice "
                        f"with different versions {previous.version!r} and {pin.version!r} "
                        f"(also line {previous.line})"
                    )
                raise RuntimeError(
                    f"line {pin.line}: workflow installs {pin.package} more than once "
                    f"(also line {previous.line})"
                )
    if not found:
        raise RuntimeError("workflow installs no pinned packages")
    return list(found.values())


def _parse_workflow(text: str) -> _Parsed:
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError as exc:
        raise RuntimeError(f"installed workflow is not valid YAML: {exc}") from exc
    if not isinstance(root, yaml.MappingNode):
        raise RuntimeError("workflow installs no pinned packages")
    top = _mapping(root)
    jobs_node = top.get("jobs")
    jobs: list[tuple[dict[str, str], tuple[_Step, ...]]] = []
    if isinstance(jobs_node, yaml.MappingNode):
        for _name, job in jobs_node.value:
            if not isinstance(job, yaml.MappingNode):
                raise RuntimeError(
                    f"line {job.start_mark.line + 1}: workflow job is not a mapping"
                )
            fields = _mapping(job)
            steps_node = fields.get("steps")
            steps = _steps(steps_node) if steps_node is not None else ()
            jobs.append((_env_map(fields.get("env")), steps))
    return _Parsed(_env_map(top.get("env")), tuple(jobs))


def _steps(node: yaml.Node) -> tuple[_Step, ...]:
    if not isinstance(node, yaml.SequenceNode):
        raise RuntimeError(f"line {node.start_mark.line + 1}: workflow steps are not a list")
    steps: list[_Step] = []
    for step in node.value:
        if not isinstance(step, yaml.MappingNode):
            raise RuntimeError(f"line {step.start_mark.line + 1}: workflow step is not a mapping")
        fields = _mapping(step)
        run_node = fields.get("run")
        run: yaml.ScalarNode | None = None
        if run_node is not None:
            if not isinstance(run_node, yaml.ScalarNode) or not isinstance(run_node.value, str):
                raise RuntimeError(
                    f"line {run_node.start_mark.line + 1}: step run is not a string"
                )
            run = run_node
        steps.append(_Step(run, _env_map(fields.get("env"))))
    return tuple(steps)


def _mapping(node: yaml.MappingNode) -> dict[str, yaml.Node]:
    found: dict[str, yaml.Node] = {}
    for key, value in node.value:
        if not isinstance(key, yaml.ScalarNode):
            raise RuntimeError(f"line {key.start_mark.line + 1}: workflow key is not a string")
        name = key.value if isinstance(key.value, str) else str(key.value)
        found[name] = value
    return found


def _env_map(node: yaml.Node | None) -> dict[str, str]:
    if node is None:
        return {}
    if not isinstance(node, yaml.MappingNode):
        raise RuntimeError(f"line {node.start_mark.line + 1}: env is not a mapping")
    env: dict[str, str] = {}
    for key, value in node.value:
        if not isinstance(key, yaml.ScalarNode) or not isinstance(key.value, str):
            raise RuntimeError(f"line {key.start_mark.line + 1}: env name is not a string")
        if not isinstance(value, yaml.ScalarNode) or not isinstance(value.value, str):
            raise RuntimeError(
                f"line {key.start_mark.line + 1}: env {key.value} is not a string"
            )
        env[key.value] = value.value
    return env


def _is_installed_test(script: str) -> bool:
    blanked = _blank_comments(script)
    return _PYTEST.search(blanked) is not None and _INSTALLED_MARK.search(blanked) is not None


def _pins_in_script(node: yaml.ScalarNode) -> list[_Pin]:
    blanked = _blank_comments(node.value)
    pins: list[_Pin] = []
    for statement in _statements(_tokens(blanked, node)):
        words = _command_words(statement)
        if not words or words[0][0] != "npm":
            continue
        pins.extend(_global_packages(words, node))
    return pins


def _global_packages(words: list[tuple[str, int]], node: yaml.ScalarNode) -> list[_Pin]:
    args = words[1:]
    if not any(text in _INSTALL_SUBCOMMANDS for text, _offset in args):
        return []
    flags: list[str] = []
    packages: list[tuple[str, int]] = []
    seen_subcommand = False
    for text, offset in args:
        if text in _INSTALL_SUBCOMMANDS and not seen_subcommand:
            seen_subcommand = True
            continue
        if text.startswith("-"):
            if text not in _INSTALL_FLAGS:
                raise RuntimeError(
                    f"line {_file_line(node, offset)}: workflow install is not understood: {text}"
                )
            flags.append(text)
            continue
        packages.append((text, offset))
    if not packages:
        if any(flag in _GLOBAL_FLAGS for flag in flags):
            raise RuntimeError(
                f"line {_file_line(node, words[0][1])}: "
                "workflow install is not understood: no package"
            )
        return []
    parsed = [_package(text, offset, node) for text, offset in packages]
    if not any(flag in _GLOBAL_FLAGS for flag in flags):
        return []
    return [
        _Pin(package, version, line) for package, version, line in parsed
    ]


def _package(text: str, offset: int, node: yaml.ScalarNode) -> tuple[str, str, int]:
    line = _file_line(node, offset)
    match = _PACKAGE.fullmatch(text)
    if match is None:
        raise RuntimeError(f"line {line}: workflow install is not understood: {text}")
    name = match.group("name")
    version = match.group("version")
    if _VERSION.fullmatch(version) is None:
        raise RuntimeError(f"line {line}: workflow pin for {name} is not a literal version")
    return name, version, line


def _command_words(statement: list[tuple[str, int]]) -> list[tuple[str, int]]:
    words: list[tuple[str, int]] = []
    for text, offset in statement:
        if not words and (text in _LEADING or _ENV_ASSIGNMENT.match(text)):
            continue
        words.append((text, offset))
    return words


def _statements(tokens: list[tuple[str, int]]) -> list[list[tuple[str, int]]]:
    statements: list[list[tuple[str, int]]] = []
    current: list[tuple[str, int]] = []
    for token in tokens:
        if token[0] in _STATEMENT_BREAKS:
            if current:
                statements.append(current)
                current = []
            continue
        current.append(token)
    if current:
        statements.append(current)
    return statements


def _tokens(script: str, node: yaml.ScalarNode) -> list[tuple[str, int]]:
    tokens: list[tuple[str, int]] = []
    index = 0
    length = len(script)
    while index < length:
        character = script[index]
        if character in " \t\r":
            index += 1
            continue
        if character == "\\" and index + 1 < length and script[index + 1] == "\n":
            index += 2
            continue
        if character in "\n;|&()":
            if character in "|&" and index + 1 < length and script[index + 1] == character:
                tokens.append((character + character, index))
                index += 2
            else:
                tokens.append((character, index))
                index += 1
            continue
        start = index
        buf: list[str] = []
        quote = ""
        while index < length:
            character = script[index]
            if quote == "" and character == "\\" and index + 1 < length and script[index + 1] == "\n":
                index += 2
                continue
            if quote == "" and character in " \t\r\n;&|()":
                break
            if quote == "" and character in {"'", '"'}:
                quote = character
                index += 1
                continue
            if quote == '"' and character == "\\" and index + 1 < length:
                buf.append(script[index + 1])
                index += 2
                continue
            if quote and character == quote:
                quote = ""
                index += 1
                continue
            buf.append(character)
            index += 1
        if quote:
            raise RuntimeError(
                f"line {_file_line(node, start)}: workflow install is not understood: unclosed quote"
            )
        tokens.append(("".join(buf), start))
    return tokens


def _blank_comments(script: str) -> str:
    """Replace shell comments with spaces so later offsets still name the source line."""
    chars = list(script)
    index = 0
    length = len(chars)
    quote = ""
    while index < length:
        character = chars[index]
        if quote == "" and character == "\\" and index + 1 < length and chars[index + 1] == "\n":
            index += 2
            continue
        # The shell starts a comment only at the start of a word.
        if (
            quote == ""
            and character == "#"
            and (index == 0 or chars[index - 1] in " \t\n;&|()")
        ):
            while index < length and chars[index] != "\n":
                chars[index] = " "
                index += 1
            continue
        if quote == "" and character in {"'", '"'}:
            quote = character
            index += 1
            continue
        if quote == '"' and character == "\\" and index + 1 < length:
            index += 2
            continue
        if quote and character == quote:
            quote = ""
            index += 1
            continue
        index += 1
    return "".join(chars)


def _file_line(node: yaml.ScalarNode, offset: int) -> int:
    """1-based workflow line for a character offset into a step ``run`` value."""
    prior_newlines = node.value.count("\n", 0, offset)
    if node.style in {"|", ">"}:
        return node.start_mark.line + 2 + prior_newlines
    return node.start_mark.line + 1 + prior_newlines


def preserve_ci(previous: Mapping[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    """Keep a recorded CI pin when a local refresh rewrites ``version``."""
    if "ci" in previous:
        record["ci"] = previous["ci"]
    return record
