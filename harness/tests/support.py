"""Shared helpers for end-to-end harness tests (offline mock provider)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

SRC = Path(__file__).resolve().parents[1] / "src"
HARNESS_BIN = Path(__file__).resolve().parents[1] / "bin" / "harness"

CONFIG = """defaults:
  mock: true
  temperature: 0.2
  max_output_tokens: 4096
  max_input_tokens: 200000
  max_tokens_per_attempt: 200000
  request_timeout_seconds: 30
  max_retries: 1
  json_mode: false

roles:
  worker:
    base_url: mock://worker
    api_key: mock
    model: mock-worker
    temperature: 0.2
    max_iterations: 20
  judge:
    base_url: mock://judge
    api_key: mock
    model: mock-judge
    temperature: 0.0
    max_iterations: 10

run:
  workspace: ./workspace
  team_dir: ./ai-team
  integration_branch: main
  max_attempts_default: 3
  task_timeout_seconds: 30
  max_total_cost_usd: 50
  max_wall_clock_hours: 12
  on_escalation: halt_stage
  flake_check: false
  git:
    commit_per_attempt: true
    reset_on_reissue: true

pricing: {}
"""

AGENTS = """# AGENTS.md

## Stack

- Python 3, standard library

## Rules

- Keep changes inside allowed_paths.
- Do not modify tests.
"""


def make_project(
    root: Path,
    tasks: dict[str, str],
    mock: dict[str, Any],
    *,
    files: dict[str, str] | None = None,
    config: str | None = None,
) -> Path:
    if root.exists():
        shutil.rmtree(root)
    (root / "harness" / "config").mkdir(parents=True)
    (root / "harness" / "config" / "base.yaml").write_text(config or CONFIG, encoding="utf-8")
    (root / "harness" / "mock_script.json").write_text(
        json.dumps(mock, indent=2), encoding="utf-8"
    )
    team = root / "ai-team"
    (team / "tasks").mkdir(parents=True)
    (team / "AGENTS.md").write_text(AGENTS, encoding="utf-8")
    for relative, content in tasks.items():
        path = team / "tasks" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    for relative, content in (
        files
        or {
            "README.md": "# fixture\n",
            ".gitignore": "__pycache__/\n*.pyc\n",
        }
    ).items():
        path = workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(workspace, "init", "-b", "main", ".")
    _git(workspace, "config", "user.email", "test@example.invalid")
    _git(workspace, "config", "user.name", "Harness Test")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-m", "initial")
    return root


def run_harness(
    root: Path,
    *args: str,
    timeout: int = 90,
    mock_mode: bool = True,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    if mock_mode:
        env["HARNESS_MOCK"] = "1"
    else:
        env.pop("HARNESS_MOCK", None)
    env["HARNESS_MOCK_SCRIPT"] = str(root / "harness" / "mock_script.json")
    command = [sys.executable, "-m", "ai_team.cli", "--root", str(root), *args]
    extra = {} if input is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run(
        command,
        cwd=str(root),
        env=env,
        input=input,
        capture_output=True,
        text=True,
        timeout=timeout,
        **extra,
    )


def state(root: Path, task_id: str) -> dict[str, Any]:
    return json.loads((root / "ai-team" / "state" / f"{task_id}.json").read_text())


def verdict(root: Path, task_id: str, attempt: int) -> dict[str, Any]:
    return json.loads(
        (root / "ai-team" / "verdicts" / f"{task_id}-attempt-{attempt}.json").read_text()
    )


def git(root: Path, *args: str) -> str:
    return _git(root / "workspace", *args)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True
    )
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")
    return result.stdout


def attempt_dir(root: Path, task_id: str, attempt: int) -> Path:
    return root / "ai-team" / "runs" / task_id / f"attempt-{attempt}"


def worker_report(task_id: str, summary: str = "done", status: str = "done") -> str:
    return json.dumps(
        {
            "task_id": task_id,
            "status": status,
            "summary": summary,
            "files_touched": [],
            "commands_run": [],
            "self_check_passed": status == "done",
            "blockers": [] if status == "done" else [summary],
            "notes": "",
        },
        indent=2,
    )


def judge_pass(task_id: str, attempt: int, evidence: str = "verify command exited 0") -> str:
    return json.dumps(
        {
            "task_id": task_id,
            "attempt": attempt,
            "verdict": "PASS",
            "reason_code": "PASS",
            "checks": {"scope_ok": True, "tamper_ok": True},
            "criteria": [
                {"criterion": "task complete", "met": True, "evidence": evidence}
            ],
            "failure": "",
            "fix_required": "",
            "scope_violations": [],
            "tamper_findings": [],
        },
        indent=2,
    )


def judge_fail(
    task_id: str,
    attempt: int,
    reason: str = "TEST_FAIL",
    failure: str = "verification failed",
    fix: str = "make the verify command pass",
) -> str:
    return json.dumps(
        {
            "task_id": task_id,
            "attempt": attempt,
            "verdict": "REISSUE",
            "reason_code": reason,
            "checks": {"scope_ok": True, "tamper_ok": True},
            "criteria": [
                {
                    "criterion": "task complete",
                    "met": False,
                    "evidence": "verify command exited non-zero",
                }
            ],
            "failure": failure,
            "fix_required": fix,
            "scope_violations": [],
            "tamper_findings": [],
        },
        indent=2,
    )


def write_step(path: str, content: str) -> dict[str, Any]:
    return {"tool_calls": [{"name": "write", "arguments": {"path": path, "content": content}}]}


def bash_step(command: str) -> dict[str, Any]:
    return {"tool_calls": [{"name": "bash", "arguments": {"cmd": command}}]}


def final_step(report: str) -> dict[str, Any]:
    return {"content": "```json\n" + report + "\n```"}
