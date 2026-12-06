"""``python -m evals.prompt_regression run|dialogs|compare|groups`` (see ``evals/README.md``)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from looper import env

from . import compare, dialogs, resident_profile, runner
from . import spend as spending

# Pinned default real-mode Claude Code model; matches the committed Haiku baselines so alias moves do not drift.
DEFAULT_REAL_MODEL = "claude-haiku-4-5-20251001"


def _reps(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--reps takes a whole number, not {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"--reps must be at least 1, not {value}")
    return value


def _jobs(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--jobs takes a whole number, not {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"--jobs must be at least 1, not {value}")
    return value


def _case_budget(text: str) -> float:
    try:
        value = float(text)
        runner.check_case_budget(value)
    except (ValueError, runner.EvalError):
        raise argparse.ArgumentTypeError("--case-budget-usd must be a finite positive number") from None
    return value


_JOBS_HELP = ("run this many cases at once (default 1: one after another). Rows stay in task/rep order, and "
              "--total-cap-usd still holds: a case starts only when what is spent plus the --case-budget-usd of every "
              "case in flight and of this one is within it (--case-budget-usd, the most one case may spend, is "
              "required with --jobs above 1 in real mode; --max-budget-usd caps each Claude call, not a case)")
_CASE_BUDGET_HELP = "real mode, with --jobs above 1: the most one case may spend, reserved from --total-cap-usd"
_LEDGER_HELP = ("real mode: required; the spend ledger of this approval. One approval is one ledger file: every run "
                "of it, whatever its --out-dir, adds to the same total, and --total-cap-usd may not exceed what the "
                "ledger first recorded")
_REPS_HELP = ("run each case this many times (default 1), rep 1 of every case first; --total-cap-usd covers them "
              "all. A rerun is a new run: never keep the best of several")
_BASELINE_HELP = ("compare with this run file, or with the newest earlier run in --out-dir (previous); default: the "
                  "committed baseline of the mode and model")


class _EvalParser(argparse.ArgumentParser):
    def parse_args(self, args: list[str] | None = None,
                   namespace: argparse.Namespace | None = None) -> argparse.Namespace:
        parsed = super().parse_args(args, namespace)
        if parsed.command == "dialogs" and parsed.manager_agent is not None:
            for option in ("manager_model", "manager_effort", "register_agent"):
                if getattr(parsed, option) is not None:
                    self.error(f"--manager-agent is not allowed with --{option.replace('_', '-')}")
        return parsed


def _parser() -> argparse.ArgumentParser:
    parser = _EvalParser(prog="python -m evals.prompt_regression", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="Run the task set and compare it with the previous run or the baseline.")
    run.add_argument("--mode", choices=("fake", "real"), default="fake",
                     help="fake: the scripted stand-in Claude (free); real: Claude Code (costs money)")
    run.add_argument("--model", default=DEFAULT_REAL_MODEL,
                     help=f"real mode: every role runs Claude Code with this model (default {DEFAULT_REAL_MODEL}; "
                          "ignored with --agent or --register-agent, which choose the runtime too; the `claude` CLI "
                          "is needed only for Claude Code)")
    run.add_argument("--agent", help="every role runs this agent, by name, instead (a registered agent of the "
                                     "eval's new database, such as the built-in claude-code/opus)")
    run.add_argument("--register-agent", type=Path, metavar="SPEC.json",
                     help="register this agent (runtime, provider, agent; the provider's key from the variable "
                          "its api_key_env names) and run every role on it; see evals/README.md")
    run.add_argument("--worker-agent", type=Path, metavar="SPEC.json",
                     help="register this Agent Profile for the Worker role alone; other roles keep the normal profile")
    run.add_argument("--provider-preset",
                     help="every role runs Claude Code with a provider registered from this preset's "
                          f"Anthropic-format API (such as glm-bigmodel), its API key from ${runner.API_KEY_ENV}")
    run.add_argument("--provider-base-url", help="with --provider-preset: this base URL instead of the preset's")
    run.add_argument("--agent-model", help="with --provider-preset: the agent's model (default: that API's first)")
    run.add_argument("--tasks", help="comma-separated task ids or task sets ("
                     + ", ".join(sorted(runner.TASK_SETS)) + "; default: all)")
    run.add_argument("--reps", type=_reps, default=1, help=_REPS_HELP)
    run.add_argument("--jobs", type=_jobs, default=1, help=_JOBS_HELP)
    run.add_argument("--case-budget-usd", type=_case_budget, help=_CASE_BUDGET_HELP)
    run.add_argument("--max-budget-usd", type=float, default=0.25,
                     help="real mode: the cap of every Claude Code run (default 0.25): --max-budget-usd, or the cap "
                          "Looper keeps at the provider's prices with --provider-preset")
    run.add_argument("--ledger", type=Path, help=_LEDGER_HELP)
    run.add_argument("--total-cap-usd", type=float, default=0.80,
                     help="real mode: stop the run once its tasks have spent this much (default 0.80)")
    run.add_argument("--pg-url", default=env.get("LOOPER_EVAL_DATABASE_URL") or env.get("LOOPER_TEST_DATABASE_URL"),
                     help="a PostgreSQL server to create the run's database on "
                          "(default $LOOPER_EVAL_DATABASE_URL, else $LOOPER_TEST_DATABASE_URL)")
    run.add_argument("--out-dir", type=Path, default=runner.DEFAULT_OUT_DIR,
                     help="where the run's JSON and server log go (default evals/runs, ignored by git)")
    run.add_argument("--baseline", metavar="RUN.json|previous", help=_BASELINE_HELP)
    run.add_argument("--task-timeout", type=float, help="seconds before a task is cancelled")
    run.add_argument("--keep-work-dirs", action="store_true", help="keep the temporary root for inspection")
    run.add_argument("--pi-runner", action="store_true",
                     help="run every Pi role on the SDK runner (the default)")
    run.add_argument("--pi-cli", action="store_true",
                     help='run every Pi role on the Pi CLI ([runtimes] pi = "cli")')
    run.add_argument("--dsh-runner", action="store_true",
                     help="run every DSH role on the SDK runner (the default)")
    run.add_argument("--dsh-cli", action="store_true",
                     help='run every DSH role on the DSH CLI ([runtimes] dsh = "cli")')
    run.add_argument("--step-workspaces", choices=("shared", "worktree"),
                     help="make each working directory a git repository and give the task's project this "
                          "step_workspaces setting")
    run.add_argument("--user-gates", choices=("on", "off"),
                     help="give every task's project this user_gates setting, over the task's own (gate tasks "
                          "turn it on)")
    run.add_argument("--planner-roles", choices=("on", "off"),
                     help="override planner_roles on every selected task, including role tasks")
    run.add_argument("--untrusted-fence", action="store_true",
                     help="turn untrusted_fence.enabled on in the run's database (outside content fenced)")

    talk = sub.add_parser("dialogs", help="Run the Manager's dialogs and check what Looper did after each reply.")
    talk.add_argument("--mode", choices=("fake", "real"), default="fake")
    talk.add_argument("--claude", help="the Claude Code executable (default: claude on PATH)")
    talk.add_argument("--model", default=DEFAULT_REAL_MODEL,
                      help=f"real mode: every role runs Claude Code with this model (default {DEFAULT_REAL_MODEL}; "
                           "ignored with --agent or --register-agent)")
    talk.add_argument("--agent", help="every role runs this agent, by name, instead")
    talk.add_argument("--register-agent", type=Path, metavar="SPEC.json",
                      help="register this agent and run every role on it, as for run")
    talk.add_argument("--switch-agent", type=Path, metavar="SPEC.json",
                      help="session_profile_switch: register this agent as eval/switch (other roles keep "
                           "--model/--agent)")
    talk.add_argument("--manager-model", help="the Manager alone runs Claude Code with this model (its role layer)")
    talk.add_argument("--manager-agent", type=Path, metavar="SPEC.json",
                      help="real mode: register this agent and run the Manager alone on it (its role layer); "
                           "the other roles keep --model/--agent")
    talk.add_argument("--manager-effort", help="with --manager-model: its effort, such as xhigh")
    talk.add_argument("--dialogs", help="comma-separated dialog ids (default: all)")
    talk.add_argument("--stable-context", action="store_true",
                      help="turn manager.stable_context on in every dialog's database (the Manager's state block)")
    talk.add_argument("--manager-work-dir", action="store_true",
                      help="set [manager] work_dir in every dialog's ops file (each Manager works in a directory of its "
                           "own outside the checkout; its prompt names the source)")
    talk.add_argument("--leads-fulltext", action="store_true",
                      help="set leads.search_mode to fulltext in every dialog's database (the leads' full-text search)")
    talk.add_argument("--delivery-guard", action="store_true",
                      help="enable delivery recovery in every disposable Manager dialog")
    talk.add_argument("--untrusted-fence", action="store_true",
                      help="turn untrusted_fence.enabled on in every dialog's database (outside content fenced)")
    talk.add_argument("--reps", type=_reps, default=1, help=_REPS_HELP)
    talk.add_argument("--jobs", type=_jobs, default=1, help=_JOBS_HELP)
    talk.add_argument("--case-budget-usd", type=_case_budget, help=_CASE_BUDGET_HELP)
    talk.add_argument("--baseline", metavar="RUN.json|previous", help=_BASELINE_HELP)
    talk.add_argument("--ledger", type=Path, help=_LEDGER_HELP)
    talk.add_argument("--max-budget-usd", type=float, default=0.25, help="real mode: the cap of every run")
    talk.add_argument("--total-cap-usd", type=float, default=0.50,
                      help="real mode: stop once the run has spent this much (default 0.50)")
    talk.add_argument("--pg-url", default=env.get("LOOPER_EVAL_DATABASE_URL") or env.get("LOOPER_TEST_DATABASE_URL"))
    talk.add_argument("--out-dir", type=Path, default=runner.DEFAULT_OUT_DIR)
    talk.add_argument("--timeout", type=float, help="seconds to wait for each reply and each check")
    talk.add_argument("--keep-work-dirs", action="store_true")
    talk.add_argument("--pi-runner", action="store_true",
                      help="run every Pi role on the SDK runner (the default)")
    talk.add_argument("--pi-cli", action="store_true",
                      help='run every Pi role on the Pi CLI ([runtimes] pi = "cli")')
    talk.add_argument("--dsh-runner", action="store_true",
                      help="run every DSH role on the SDK runner (the default)")
    talk.add_argument("--dsh-cli", action="store_true",
                      help='run every DSH role on the DSH CLI ([runtimes] dsh = "cli")')

    profile = sub.add_parser("resident-profile", help="Compare the synthetic Manager profile off/on in fresh sessions.")
    profile.add_argument("--mode", choices=("fake", "real"), default="fake")
    profile.add_argument("--claude", help="absolute path to the approved real Claude Code executable")
    profile.add_argument("--reps", default="2,1", help="Sonnet,Opus repetitions (default 2,1; Opus must be 1)")
    profile.add_argument("--ledger", type=Path, help=_LEDGER_HELP)
    profile.add_argument("--total-cap-usd", type=_case_budget, default=12)
    profile.add_argument("--sonnet-cap-usd", type=_case_budget, default=.5)
    profile.add_argument("--opus-cap-usd", type=_case_budget, default=1)
    profile.add_argument("--pg-url", default=env.get("LOOPER_EVAL_DATABASE_URL"))
    profile.add_argument("--out-dir", type=Path, default=runner.DEFAULT_OUT_DIR / "resident-profile")
    profile.add_argument("--timeout", type=_case_budget)
    profile.add_argument("--rescore", type=Path, metavar="RUN.json", help="recheck saved replies offline; no model or database calls")
    profile.add_argument("--out", type=Path, metavar="NEW.json", help="save the rescored report (requires --rescore)")

    cmp = sub.add_parser("compare", help="Print the comparison table of two run files.")
    cmp.add_argument("new", type=Path)
    cmp.add_argument("base", type=Path, nargs="?")
    groups = sub.add_parser("groups", help="Summarize labelled task runs as comparable groups.")
    groups.add_argument("groups", nargs="+", metavar="LABEL=RUN.json")
    groups.add_argument("--ignore-flow-assertions", action="store_true",
                        help="score completion and checks, ignoring only the flow_problems count assertions")
    return parser


def exit_code(result: dict[str, Any]) -> int:
    """0 only when every row ran and passed (no fail, no error, nothing skipped); 2 when the run stopped midway."""
    if result.get("aborted"):
        return 2
    return 0 if all(compare.outcome(row) == runner.Outcome.PASS for row in compare.rows(result)) else 1


def _report(result: dict[str, Any], path: Path, args: argparse.Namespace, *, is_dialogs: bool) -> None:
    """The run's file, its cost, the base it is compared with (its commit and reps) and the table."""
    base, where = runner.comparison_base(args.baseline, out_dir=args.out_dir, current=path, mode=args.mode,
                                         model=runner.compared_model(result), dialogs=is_dialogs)
    print(f"Run written to {path}")
    print(f"Total cost: {result['total_cost_usd']:.4f} USD")
    if base is None:
        print(f"Base: none ({where})\n")
    else:
        commit = str((base.get("git") or {}).get("commit") or "?")[:9]
        print(f"Base: {where} @ {commit}, {compare.reps(base)} rep(s) per case\n")
    print(compare.markdown(result, base))


def _selected_runtime(args: argparse.Namespace, kind: str) -> str:
    """``runner`` unless ``--<kind>-cli`` is set. ``--<kind>-runner`` selects the runner explicitly."""
    if getattr(args, f"{kind}_cli") and getattr(args, f"{kind}_runner"):
        raise runner.EvalError(f"pass only one of --{kind}-cli and --{kind}-runner")
    return "cli" if getattr(args, f"{kind}_cli") else "runner"


def _ledger(args: argparse.Namespace, model: str | None, manager_model: str | None) -> spending.SpendLedger | None:
    """The real run's ledger. Required unless no agent the flags choose is Claude Code (a run that then starts it
    anyway has every model call refused)."""
    specs = [json.loads(path.read_text(encoding="utf-8")) for path in (
        args.register_agent, getattr(args, "manager_agent", None), getattr(args, "switch_agent", None),
        getattr(args, "worker_agent", None)) if path]
    types = runner.planned_runtime_types(
        specs=specs, agent=args.agent or ("registered" if args.register_agent else None),
        model=model, manager_model=manager_model)
    if args.ledger is None and runner.CLAUDE_CODE not in types:
        return None
    return spending.open_ledger(args.ledger, args.total_cap_usd)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "groups":
        try:
            labelled = {}
            for entry in args.groups:
                label, separator, filename = entry.partition("=")
                if not separator or not label or not filename or label in labelled:
                    raise runner.EvalError("groups needs unique LABEL=RUN.json arguments")
                labelled[label] = runner.validate_report(json.loads(Path(filename).read_text(encoding="utf-8")),
                                                          dialogs=False)
            print(compare.groups_markdown(labelled, ignore_flow_assertions=args.ignore_flow_assertions))
        except (OSError, ValueError, runner.EvalError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        return 0
    if args.command == "compare":
        try:
            new = runner.validate_report(json.loads(args.new.read_text(encoding="utf-8")))
            base = runner.validate_report(json.loads(args.base.read_text(encoding="utf-8")),
                                          dialogs="dialogs" in new) if args.base else None
        except runner.EvalError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(compare.markdown(new, base))
        if "dialogs" in new:
            print("\n" + dialogs.markdown(new))
        return 0

    if args.command == "resident-profile" and args.rescore:
        try:
            if args.out and (args.out.resolve() == args.rescore.resolve()
                             or args.out.exists() and args.out.samefile(args.rescore)):
                raise ValueError("--out must differ from the saved run; preserve the original evidence")
            saved = json.loads(args.rescore.read_text(encoding="utf-8"))
            result = resident_profile.rescore(saved)
            if args.out:
                args.out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                print(f"Rescore written to {args.out}")
        except (ValueError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(compare.markdown(result, saved))
        return 2 if result.get("stopped_by_cap") else exit_code(result)
    if args.command == "resident-profile" and args.out:
        print("error: --out requires --rescore", file=sys.stderr)
        return 2
    if not args.pg_url:
        print("error: give --pg-url (or set LOOPER_EVAL_DATABASE_URL)", file=sys.stderr)
        return 2
    if args.command == "resident-profile":
        try:
            if args.mode == "real" and not args.claude:
                raise ValueError("resident-profile real mode requires an explicit --claude executable")
            ledger = spending.open_ledger(args.ledger, args.total_cap_usd) if args.mode == "real" else None
            result, path = resident_profile.run(
                ledger=ledger,
                mode=args.mode, admin_url=args.pg_url, out_dir=args.out_dir, claude_bin=args.claude,
                reps=tuple(int(n) for n in args.reps.split(",")), total_cap_usd=args.total_cap_usd,
                sonnet_cap_usd=args.sonnet_cap_usd, opus_cap_usd=args.opus_cap_usd, timeout=args.timeout)
        except (ValueError, runner.EvalError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"Run written to {path}\nTotal cost: {result['total_cost_usd']:.4f} USD")
        print(compare.markdown(result))
        return 2 if result["stopped_by_cap"] else exit_code(result)
    if args.command == "dialogs":
        return _dialogs(args)
    try:
        selected = runner.select_tasks(args.tasks.split(",") if args.tasks else None)
        real = args.mode == "real"
        provider = runner.ProviderChoice(args.provider_preset, args.agent_model, args.provider_base_url,
                                         env.get(runner.API_KEY_ENV)) if args.provider_preset else None
        ledger = _ledger(args, args.model, None) if real else None
        result, path = runner.run(
            ledger=ledger,
            mode=args.mode,
            tasks=selected,
            admin_url=args.pg_url,
            out_dir=args.out_dir,
            model=args.model if real and not args.agent and provider is None and not args.register_agent else None,
            agent=args.agent,
            provider=provider,
            register=json.loads(args.register_agent.read_text(encoding="utf-8")) if args.register_agent else None,
            worker_agent=json.loads(args.worker_agent.read_text(encoding="utf-8")) if args.worker_agent else None,
            max_budget_usd=args.max_budget_usd if real else None,
            total_cap_usd=args.total_cap_usd if real else None,
            task_timeout=args.task_timeout,
            keep_work_dirs=args.keep_work_dirs,
            step_workspaces=args.step_workspaces,
            reps=args.reps,
            user_gates=args.user_gates,
            planner_roles=args.planner_roles,
            jobs=args.jobs,
            case_budget_usd=args.case_budget_usd if real else None,
            pi_runtime=_selected_runtime(args, "pi"),
            dsh_runtime=_selected_runtime(args, "dsh"),
            untrusted_fence=args.untrusted_fence,
        )
    except (ValueError, runner.EvalError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        if real and not result.get("aborted"):
            pinned = args.model if not args.agent and provider is None and not args.register_agent else None
            worker_override = {"worker": None} if args.worker_agent else {}
            runner.check_run_pinned_models(
                result,
                default_model=pinned,
                role_models=worker_override,
                role_models_by_id={
                    task.id: runner._task_role_overrides(task, worker_agent=args.worker_agent) for task in selected
                },
            )
        _report(result, path, args, is_dialogs=False)
    except runner.EvalError as exc:
        print(f"Run written to {path}", file=sys.stderr)
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return exit_code(result)


def _dialogs(args: argparse.Namespace) -> int:
    real = args.mode == "real"
    try:
        if args.manager_agent is not None and not real:
            raise runner.EvalError("--manager-agent needs --mode real; the api runtime's fake runs are its own tests")
        ledger = _ledger(args, args.model, args.manager_model) if real else None
        result, path = dialogs.run(
            ledger=ledger,
            mode=args.mode, dialogs=dialogs.select(args.dialogs.split(",") if args.dialogs else None),
            admin_url=args.pg_url, out_dir=args.out_dir,
            model=args.model if real and not args.agent and not args.register_agent else None, agent=args.agent,
            register=json.loads(args.register_agent.read_text(encoding="utf-8")) if args.register_agent else None,
            max_budget_usd=args.max_budget_usd if real else None, total_cap_usd=args.total_cap_usd if real else None,
            timeout=args.timeout, keep_work_dirs=args.keep_work_dirs,
            manager_model=args.manager_model if real else None, manager_effort=args.manager_effort, reps=args.reps,
            manager_agent=json.loads(args.manager_agent.read_text(encoding="utf-8")) if args.manager_agent else None,
            jobs=args.jobs,
            case_budget_usd=args.case_budget_usd if real else None,
            switch_agent=json.loads(args.switch_agent.read_text(encoding="utf-8")) if args.switch_agent else None,
            pi_runtime=_selected_runtime(args, "pi"),
            dsh_runtime=_selected_runtime(args, "dsh"),
            stable_context=args.stable_context,
            leads_fulltext=args.leads_fulltext,
            delivery_guard=args.delivery_guard,
            untrusted_fence=args.untrusted_fence,
            manager_work_dir=args.manager_work_dir,
            claude_bin=args.claude,
        )
    except (ValueError, runner.EvalError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        if real and not result.get("aborted"):
            pinned = args.model if not args.agent and not args.register_agent else None
            role_models: dict[str, str | None] = {}
            if args.manager_agent:
                role_models["manager"] = None
            elif args.manager_model:
                role_models["manager"] = args.manager_model
            runner.check_run_pinned_models(
                result,
                default_model=pinned,
                role_models=role_models,
                ignored_by_id=dialogs.SEEDED_DIALOG_MODELS,
                role_models_by_id={"session_profile_switch": {"manager": None}} if args.switch_agent else {},
            )
        _report(result, path, args, is_dialogs=True)
    except runner.EvalError as exc:
        print(f"Run written to {path}", file=sys.stderr)
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print("\n" + dialogs.markdown(result))
    return exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
