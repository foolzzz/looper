"""Check the confinement plan shared by direct and keeper-owned runs."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .agent_settings import Launch


async def prepare(command: list[str], *, runtime_root: Path | None, project_id: str | None,
                  cwd: str | Path, launch: Launch, env: dict[str, str],
                  prompt_file: Path | None, session_dir: Path | None):
    from . import process_confinement
    from .process_confinement import ConfinementError, ConfinementReason

    plan = await process_confinement.wrap(
        command, runtime_root=runtime_root, project_id=project_id, cwd=cwd, launch=launch,
        env=env, prompt_file=prompt_file, session_dir=session_dir)
    if not plan.record or plan.record["mode"] != "enforced":
        return plan
    if len(plan.argv) <= len(command) or not Path(plan.argv[0]).is_absolute():
        raise ConfinementError(ConfinementReason.SANDBOX_UNAVAILABLE,
                               "The required process launcher is missing.")
    if plan.record.get("mechanism") == "macos-seatbelt":
        from .runtimes.codex import CodexRuntime

        if launch.shell_sandbox is not None or (
                isinstance(launch.runtime, CodexRuntime) and launch.read_only and not launch.steers):
            raise ConfinementError(ConfinementReason.CONFINEMENT_CONFLICT,
                                   "This runtime already applies a Seatbelt policy.")
    return plan


def acp_rules(plan, command: list[str]) -> str:
    """Use the engine's restrictions inside the ACP Reviewer's one Seatbelt profile."""
    if not plan.record or plan.record["mode"] != "enforced":
        return ""
    from .process_confinement import ConfinementError, ConfinementReason

    prefix = plan.argv[:len(plan.argv) - len(command)]
    if (plan.record.get("mechanism") != "macos-seatbelt" or len(prefix) != 3
            or prefix[:2] != ["/usr/bin/sandbox-exec", "-p"]):
        raise ConfinementError(ConfinementReason.CONFINEMENT_CONFLICT,
                               "The process policy cannot share the ACP Reviewer's Seatbelt launcher.")
    header = "(version 1)\n(allow default)\n"
    if not prefix[2].startswith(header) or not prefix[2][len(header):].strip():
        raise ConfinementError(ConfinementReason.PREFLIGHT_FAILED,
                               "The process policy has no compatible Seatbelt rules.")
    return prefix[2][len(header):]


def launcher_environment(plan) -> dict[str, str]:
    if not plan.record or plan.record["mode"] != "enforced":
        return plan.environment
    # The dynamic loader runs before the launcher can apply its policy.
    return {name: value for name, value in plan.environment.items()
            if not name.startswith(("LD_", "DYLD_"))
            and name not in {"GLIBC_TUNABLES", "GCONV_PATH", "LOCPATH", "NLSPATH"}}
