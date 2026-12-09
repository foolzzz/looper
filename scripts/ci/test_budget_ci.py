"""Report the pytest shard's time budget and deadline interruptions."""

import argparse
import os

_EXHAUSTED_STATUSES = frozenset({124, 128 + 2})


def budget_lines(remaining: int, floor: int, setup: int) -> list[str]:
    lines = [f"Test budget: remaining={remaining}s setup={setup}s"]
    if remaining < floor:
        lines.append(f"TESTS_BUDGET_SHORT: remaining={remaining}s floor={floor}s setup={setup}s")
    return lines


def exhaustion_line(status: int, remaining: int, elapsed: int, shard: str) -> str | None:
    # GNU timeout can also forward the child's status when it exits early.
    if status not in _EXHAUSTED_STATUSES or remaining <= 0 or elapsed < remaining:
        return None
    label = shard.replace("\r", "\\r").replace("\n", "\\n")
    return f"TESTS_BUDGET_EXHAUSTED: remaining={remaining}s elapsed={elapsed}s shard={label}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    before = commands.add_parser("before")
    before.add_argument("deadline", type=int)
    before.add_argument("started", type=int)
    before.add_argument("now", type=int)
    before.add_argument("floor", type=int)
    after = commands.add_parser("after")
    after.add_argument("status", type=int)
    after.add_argument("remaining", type=int)
    after.add_argument("elapsed", type=int)
    after.add_argument("shard")
    args = parser.parse_args()
    if args.command == "before":
        for line in budget_lines(args.deadline - args.now, args.floor, args.now - args.started):
            print(line)
        return 0

    line = exhaustion_line(args.status, args.remaining, args.elapsed, args.shard)
    if line is not None:
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as out:
                out.write(line + "\n")
        print(line)
        print("::error::" + line.replace("%", "%25"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
