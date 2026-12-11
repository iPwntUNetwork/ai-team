"""CLI surface. CLI and files only; no web UI."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .config import ConfigError, load_config
from .engine import (
    Engine,
    HarnessHalt,
    init_project,
    lint_project,
)
from .gitops import GitError
from .llm import LLMError
from .lock import LockError
from .planner import PlannerError, run_authoring
from .state import StateError
from .taskstore import TaskError


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="path to config/base.yaml (default: <root>/harness/config/base.yaml)",
    )
    common.add_argument(
        "--root",
        default=argparse.SUPPRESS,
        help="project root containing harness/, ai-team/ and workspace/",
    )

    parser = argparse.ArgumentParser(
        prog="harness",
        description="Deterministic multi-agent coding harness.",
        parents=[common],
    )
    parser.add_argument("--version", action="version", version=f"harness {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", parents=[common], help="scaffold ai-team/ and validate workspace")
    init.add_argument("path", nargs="?", help="project root (default: current directory)")

    lint = sub.add_parser("lint", parents=[common], help="validate every task file")
    lint.add_argument("--fix", action="store_true", help="create missing scaffold directories")

    author = sub.add_parser(
        "author",
        aliases=["plan-chat"],
        parents=[common],
        help="chat with the Planner to author task files",
    )
    author.add_argument(
        "--out",
        default=None,
        help="output directory (default: <team_dir>/tasks; relative to project root)",
    )
    author.add_argument(
        "--force", action="store_true", help="overwrite existing task files"
    )
    author.add_argument(
        "--yes", action="store_true", help="write the guide without confirmation"
    )

    sub.add_parser("plan", parents=[common], help="print the execution plan")

    run = sub.add_parser("run", parents=[common], help="execute eligible tasks")
    run.add_argument(
        "--dry-run", action="store_true", help="write prompts, make zero model calls"
    )

    status = sub.add_parser("status", parents=[common], help="regenerate and print STATUS.md")
    status.add_argument("--json", action="store_true")

    sub.add_parser("recover", parents=[common], help="clear a stale lock and reset interrupted tasks")

    resolve = sub.add_parser("resolve", parents=[common], help="resolve an escalated task")
    resolve.add_argument("id")
    resolve.add_argument(
        "--action", required=True, choices=["retry", "skip", "edit-spec"]
    )

    unblock = sub.add_parser("unblock", parents=[common], help="BLOCKED -> PENDING")
    unblock.add_argument("id")

    approve = sub.add_parser("approve", parents=[common], help="release a stage gate")
    approve.add_argument("stage")

    cost = sub.add_parser("cost", parents=[common], help="per-task and total cost report")
    cost.add_argument("--json", action="store_true")

    replay = sub.add_parser("replay", parents=[common], help="re-run the Judge on stored artifacts")
    replay.add_argument("id")
    replay.add_argument("--attempt", type=int, required=True)
    replay.add_argument("--json", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            target = Path(args.path).expanduser().resolve() if args.path else None
            config = load_config(
                config_path=getattr(args, "config", None),
                root=getattr(args, "root", None) or (target if target else None),
            )
            actions = init_project(config, path=target)
            for action in actions:
                print(action)
            return 0

        config = load_config(
            config_path=getattr(args, "config", None), root=getattr(args, "root", None)
        )

        if args.command in ("author", "plan-chat"):
            return run_authoring(
                config,
                out_dir=Path(args.out) if args.out else None,
                force=args.force,
                assume_yes=args.yes,
            )

        engine = Engine(config)

        if args.command == "lint":
            if args.fix:
                init_project(config)
            errors, warnings = lint_project(config)
            for warning in warnings:
                print(f"warning: {warning}")
            for error in errors:
                print(f"error: {error}", file=sys.stderr)
            if errors:
                print(f"{len(errors)} task error(s)", file=sys.stderr)
                return 1
            print("task lint: OK")
            return 0

        if args.command == "plan":
            plan = engine.plan()
            print("| id | stage | status | depends_on | title |")
            print("|---|---|---|---|---|")
            for item in plan:
                deps = ", ".join(item["depends_on"]) or "—"
                title = str(item["title"]).replace("|", "\\|")
                print(
                    f"| {item['id']} | {item['stage']} | {item['status']} "
                    f"| {deps} | {title} |"
                )
            print(f"\n{len(plan)} task(s), dependency order shown.")
            return 0

        if args.command == "run":
            summary = engine.run(dry_run=args.dry_run)
            print(json.dumps(summary.as_dict(), indent=2))
            plan = engine.plan()
            counts: dict[str, int] = {}
            for item in plan:
                counts[item["status"]] = counts.get(item["status"], 0) + 1
            print(
                "statuses: "
                + ", ".join(f"{key}={value}" for key, value in sorted(counts.items()))
            )
            return 0

        if args.command == "status":
            print(engine.status(as_json=args.json), end="")
            return 0

        if args.command == "recover":
            actions = engine.recover()
            if actions:
                for action in actions:
                    print(action)
            else:
                print("nothing to recover")
            return 0

        if args.command == "resolve":
            print(engine.resolve(args.id, args.action))
            return 0

        if args.command == "unblock":
            print(engine.unblock(args.id))
            return 0

        if args.command == "approve":
            print(engine.approve(args.stage))
            return 0

        if args.command == "cost":
            print(engine.cost(as_json=args.json), end="")
            return 0

        if args.command == "replay":
            result = engine.replay(args.id, args.attempt)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(
                    f"replay {args.id} attempt {args.attempt}: "
                    f"{result['verdict'].get('verdict')} "
                    f"({result['verdict'].get('reason_code')})"
                )
                print(f"written: {result['path']}")
            return 0

    except (
        ConfigError,
        HarnessHalt,
        TaskError,
        StateError,
        LockError,
        GitError,
        PlannerError,
        LLMError,
        OSError,
    ) as exc:
        print(f"harness: error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("harness: interrupted", file=sys.stderr)
        return 130
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
