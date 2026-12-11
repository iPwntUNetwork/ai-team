"""The L0-L4 verification ladder, executed by the control plane."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .taskstore import Task, VerifyCommand

MAX_OUTPUT_CHARS = 200_000


@dataclass
class CommandResult:
    cmd: str
    exit_code: int
    expected_exit: int
    level: int
    label: str | None
    output: str
    timed_out: bool = False

    @property
    def passed(self) -> bool:
        return not self.timed_out and self.exit_code == self.expected_exit


@dataclass
class VerifyResult:
    passed: bool
    reason_code: str | None
    commands: list[CommandResult] = field(default_factory=list)
    log: str = ""
    failing_owner: str | None = None
    timed_out: bool = False

    @property
    def tail(self) -> str:
        text = self.log.strip()
        if len(text) <= 12_000:
            return text
        return "…\n" + text[-12_000:]


def run_verify_ladder(
    task: Task,
    workspace: Path,
    team_dir: Path,
    command_timeout: int = 300,
    include_regression: bool = True,
) -> VerifyResult:
    ordered = sorted(
        enumerate(task.verify), key=lambda item: (item[1].effective_level(), item[0])
    )
    results: list[CommandResult] = []
    log_lines: list[str] = []

    for _, entry in ordered:
        result = execute_command(
            entry,
            workspace=workspace,
            timeout=command_timeout,
            level=entry.effective_level(),
        )
        results.append(result)
        log_lines.append(render_command(result))
        if not result.passed:
            reason = "TIMEOUT" if result.timed_out else entry.reason_code()
            return VerifyResult(
                passed=False,
                reason_code=reason,
                commands=results,
                log="\n".join(log_lines),
                timed_out=result.timed_out,
            )

    if include_regression:
        regression = run_regression_suite(team_dir, workspace, command_timeout)
        if regression is not None:
            results.append(regression)
            log_lines.append(render_command(regression))
            if not regression.passed:
                return VerifyResult(
                    passed=False,
                    reason_code="TIMEOUT" if regression.timed_out else "REGRESSION_FAIL",
                    commands=results,
                    log="\n".join(log_lines),
                    failing_owner=parse_regression_failure(regression.output),
                    timed_out=regression.timed_out,
                )

    return VerifyResult(
        passed=True, reason_code=None, commands=results, log="\n".join(log_lines)
    )


def execute_command(
    entry: VerifyCommand, workspace: Path, timeout: int, level: int
) -> CommandResult:
    env = dict(os.environ)
    env.setdefault("CI", "true")
    env["HARNESS_TASK_LEVEL"] = str(level)
    # Verification must not leave interpreter caches inside the target repo;
    # they would be committed and flagged by the scope fence.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        completed = subprocess.run(
            entry.cmd,
            shell=True,
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            executable="/bin/bash",
        )
        output = (completed.stdout or "") + (completed.stderr or "")
        return CommandResult(
            cmd=entry.cmd,
            exit_code=completed.returncode,
            expected_exit=entry.expect_exit,
            level=level,
            label=entry.label,
            output=_truncate(output),
        )
    except subprocess.TimeoutExpired as exc:
        output = ""
        if exc.stdout:
            output += exc.stdout if isinstance(exc.stdout, str) else exc.stdout.decode(errors="replace")
        if exc.stderr:
            output += exc.stderr if isinstance(exc.stderr, str) else exc.stderr.decode(errors="replace")
        return CommandResult(
            cmd=entry.cmd,
            exit_code=-1,
            expected_exit=entry.expect_exit,
            level=level,
            label=entry.label,
            output=_truncate(output + f"\n[harness] command timed out after {timeout}s"),
            timed_out=True,
        )
    except OSError as exc:
        return CommandResult(
            cmd=entry.cmd,
            exit_code=-2,
            expected_exit=entry.expect_exit,
            level=level,
            label=entry.label,
            output=f"[harness] could not run command: {exc}",
        )


def render_command(result: CommandResult) -> str:
    label = f" [{result.label}]" if result.label else ""
    status = "PASS" if result.passed else ("TIMEOUT" if result.timed_out else "FAIL")
    lines = [
        f"[L{result.level}]{label} $ {result.cmd}",
        f"exit: {result.exit_code} (expected {result.expected_exit}) -> {status}",
    ]
    if result.output.strip():
        lines.append("--- output ---")
        lines.append(result.output.rstrip())
    return "\n".join(lines)


def run_regression_suite(
    team_dir: Path, workspace: Path, timeout: int
) -> CommandResult | None:
    script = team_dir / "verify" / "all.sh"
    if not script.is_file():
        return None
    text = script.read_text(encoding="utf-8")
    if not re.search(r"^\s*run_p\d+\s*\(\)", text, re.MULTILINE):
        return None
    try:
        completed = subprocess.run(
            ["/bin/bash", str(script)],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "CI": os.environ.get("CI", "true")},
        )
        output = (completed.stdout or "") + (completed.stderr or "")
        return CommandResult(
            cmd=f"bash {script}",
            exit_code=completed.returncode,
            expected_exit=0,
            level=4,
            label="regression suite",
            output=_truncate(output),
        )
    except subprocess.TimeoutExpired as exc:
        return CommandResult(
            cmd=f"bash {script}",
            exit_code=-1,
            expected_exit=0,
            level=4,
            label="regression suite",
            output=f"[harness] regression suite timed out after {timeout}s",
            timed_out=True,
        )


def parse_regression_failure(output: str) -> str | None:
    match = re.search(r"REGRESSION:\s*(run_p\d+)", output)
    if match:
        return match.group(1).replace("run_", "", 1)
    match = re.search(r"\b(p\d{3,})\b", output)
    if match:
        return match.group(1)
    return None


def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return "[harness] output truncated (middle removed)\n" + text[:20_000] + "\n…\n" + text[-20_000:]


REGRESSION_HEADER = """#!/usr/bin/env bash
# Generated by the ai-team harness. One function per PASSED task.
# Do not hand-edit; every PASSED task appends its verify commands.
set -euo pipefail

"""

REGRESSION_MAIN = """
main() {
  local failed=0
  for fn in $(declare -F | awk '{print $3}' | grep '^run_p' | sort); do
    if ! "$fn"; then
      echo "REGRESSION: $fn failed" >&2
      failed=1
    fi
  done
  return "$failed"
}

main
"""


def ensure_regression_suite(team_dir: Path) -> None:
    script = team_dir / "verify" / "all.sh"
    if script.is_file():
        return
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(REGRESSION_HEADER + REGRESSION_MAIN, encoding="utf-8")
    script.chmod(0o755)


def append_regression_function(team_dir: Path, task: Task) -> bool:
    """Append the task's verify commands. Returns True if the file changed."""
    ensure_regression_suite(team_dir)
    script = team_dir / "verify" / "all.sh"
    text = script.read_text(encoding="utf-8")
    marker = f"run_{task.id}()"
    if re.search(rf"^\s*{re.escape(marker)}", text, re.MULTILINE):
        return False
    lines = [f"{marker} {{"]
    for entry in task.verify:
        lines.append(f"  if {entry.cmd}; then rc=0; else rc=$?; fi")
        lines.append(
            f'  if [ "$rc" -ne {entry.expect_exit} ]; then '
            f'echo "{task.id}: command failed (exit $rc)" >&2; return 1; fi'
        )
    lines.append("  return 0")
    lines.append("}")
    block = "\n".join(lines) + "\n\n"
    if "\nmain() {" in text:
        text = text.replace("\nmain() {", "\n" + block + "main() {", 1)
    else:
        text = text.rstrip() + "\n\n" + block
    script.write_text(text, encoding="utf-8")
    script.chmod(0o755)
    return True


def verify_summary(result: VerifyResult) -> dict[str, Any]:
    return {
        "passed": result.passed,
        "reason_code": result.reason_code,
        "failing_owner": result.failing_owner,
        "timed_out": result.timed_out,
        "commands": [
            {
                "cmd": command.cmd,
                "exit": command.exit_code,
                "expected": command.expected_exit,
                "level": command.level,
                "passed": command.passed,
            }
            for command in result.commands
        ],
    }
