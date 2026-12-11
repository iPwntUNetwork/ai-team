"""The control plane: attempt lifecycle, run loop, recovery and resolutions."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import scheduler
from .artifacts import AttemptArtifacts, quarantine_attempts
from .config import Config, ConfigError, load_config
from .gitops import DirtyWorkspace, Git, GitError, ensure_initial_commit
from .guard import GuardResult, run_guard
from .judge import JudgeError, run_judge
from .llm import Usage
from .lock import LockError, RunLock, lock_is_live, read_lock, remove_stale_lock
from .prompts import (
    PromptTooLarge,
    approximate_tokens,
    build_judge_prompt,
    build_worker_prompt,
    full_prompt,
)
from .report import (
    append_attempt_log,
    cost_report,
    render_cost,
    update_run_rollup,
    write_escalation,
    write_status,
)
from .router import route
from .state import (
    StateError,
    StateStore,
    atomic_write_json,
    compute_rollup,
    utc_now,
    validate_state,
)
from .taskstore import Task, TaskError, TaskSet, load_tasks, parse_task
from .verifier import (
    VerifyResult,
    append_regression_function,
    ensure_regression_suite,
    run_verify_ladder,
    verify_summary,
)
from .worker_agent import extract_json_block


class HarnessHalt(RuntimeError):
    def __init__(self, reason_code: str, message: str):
        super().__init__(message)
        self.reason_code = reason_code


class RunSummary:
    def __init__(self) -> None:
        self.reason: str = "unknown"
        self.attempts: int = 0
        self.halt_reason: str | None = None
        self.pending_gate: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "attempts": self.attempts,
            "halt_reason": self.halt_reason,
            "pending_gate": self.pending_gate,
        }


class Engine:
    def __init__(self, config: Config):
        self.config = config
        self.team_dir = config.run.team_dir
        self.workspace = config.run.workspace
        self.git = Git(self.workspace)
        self.store = StateStore(self.team_dir)
        self.taskset: TaskSet | None = None
        self.states: dict[str, dict[str, Any]] = {}
        self.run_state: dict[str, Any] = {}
        self.lock: RunLock | None = None
        self._attempt_counter = 0

    # ------------------------------------------------------------------ load

    def load(self, require_workspace: bool = True) -> None:
        if not self.team_dir.is_dir():
            raise HarnessHalt(
                "HARNESS_ERROR",
                f"{self.team_dir} does not exist; run `harness init <path>` first",
            )
        try:
            self.taskset = load_tasks(self.team_dir)
        except TaskError as exc:
            raise HarnessHalt("HARNESS_ERROR", f"task validation failed: {exc}") from exc
        if require_workspace:
            self.git.assert_repo()
        self.states = self.store.all()
        for task in self.taskset:
            max_attempts = task.effective_max_attempts(
                self.config.run.max_attempts_default
            )
            existing = self.states.get(task.id)
            if existing is None:
                continue
            if existing.get("spec_hash") != task.spec_hash:
                raise HarnessHalt(
                    "SPEC_MUTATED",
                    f"{task.path} changed after the run started "
                    f"({existing.get('spec_hash')} -> {task.spec_hash}); "
                    f"use `harness resolve {task.id} --action edit-spec` after reviewing the change",
                )
            if existing.get("verify_hash") != task.verify_hash:
                raise HarnessHalt(
                    "SPEC_MUTATED",
                    f"{task.path}: verify block changed mid-run",
                )
            existing.setdefault("max_attempts", max_attempts)
        self.run_state = self.store.load_run_state()

    def initialize_state(self) -> None:
        assert self.taskset is not None
        for task in self.taskset:
            max_attempts = task.effective_max_attempts(
                self.config.run.max_attempts_default
            )
            state = self.store.ensure(
                task.id, task.spec_hash, task.verify_hash, max_attempts
            )
            state.setdefault("max_attempts", max_attempts)
            state.setdefault("non_consuming", {})
            state.setdefault("last_failure", None)
            state.setdefault("last_fix_required", None)
            self.states[task.id] = state

    # ------------------------------------------------------------------- run

    def run(self, dry_run: bool = False) -> RunSummary:
        summary = RunSummary()
        self.load(require_workspace=not dry_run)
        ensure_regression_suite(self.team_dir)
        self._ensure_directories()

        if dry_run:
            summary.reason = "dry-run"
            self._dry_run()
            return summary

        self.initialize_state()
        self.config.validate_roles()
        if not (self.team_dir / "AGENTS.md").is_file():
            raise HarnessHalt(
                "HARNESS_ERROR",
                f"{self.team_dir / 'AGENTS.md'} is missing; project rules are mandatory",
            )

        self.lock = RunLock(self.team_dir)
        try:
            self.lock.acquire()
        except LockError as exc:
            raise HarnessHalt("HARNESS_ERROR", str(exc)) from exc

        started = time.monotonic()
        try:
            try:
                self.git.assert_clean()
                self._checkout_integration()
            except DirtyWorkspace as exc:
                self.run_state["halted"] = f"DIRTY_WORKSPACE: {exc}"
                self.store.save_run_state(self.run_state)
                raise HarnessHalt("DIRTY_WORKSPACE", str(exc)) from exc
            self.run_state["halted"] = None
            if not self.run_state.get("started_at"):
                self.run_state["started_at"] = utc_now()
                self.run_state["cost_baseline"] = float(
                    cost_report(self.team_dir)["total"]["cost_usd"]
                )
            self.run_state["pending_gate"] = None
            self.store.save_run_state(self.run_state)

            while True:
                self._check_run_budget(started)
                gate = scheduler.stage_gate_pending(
                    self.taskset,
                    self.states,
                    self.run_state.get("approved_stages", []),
                )
                if gate is not None:
                    self.run_state["pending_gate"] = gate
                    summary.pending_gate = gate
                    summary.reason = "stage-gate"
                    self.store.save_run_state(self.run_state)
                    break
                task_id = scheduler.next_task(
                    self.taskset,
                    self.states,
                    self.run_state.get("approved_stages", []),
                )
                if task_id is None:
                    summary.reason = self._no_task_reason()
                    break

                task = self.taskset.tasks[task_id]
                state = self.states[task_id]
                summary.attempts += 1
                try:
                    final_status = self._run_attempt(task, state)
                except HarnessHalt as exc:
                    self.run_state["halted"] = f"{exc.reason_code}: {exc}"
                    summary.halt_reason = exc.reason_code
                    summary.reason = "halted"
                    self.store.save_run_state(self.run_state)
                    break
                except (DirtyWorkspace, GitError) as exc:
                    code = "DIRTY_WORKSPACE" if isinstance(exc, DirtyWorkspace) else "HARNESS_ERROR"
                    self.run_state["halted"] = f"{code}: {exc}"
                    summary.halt_reason = code
                    summary.reason = "halted"
                    self.store.save_run_state(self.run_state)
                    break

                update_run_rollup(self.team_dir, self.run_state)
                self._write_status()

                if final_status == "HALT":
                    summary.halt_reason = self.run_state.get("halted") or "HALT"
                    summary.reason = "halted"
                    break
                if final_status in ("ESCALATED", "FLAKY", "BLOCKED"):
                    policy = self.config.run.on_escalation
                    if policy == "halt_run":
                        summary.reason = "escalated"
                        break
                    if policy == "halt_stage":
                        summary.reason = "escalated"
                        break
                    # continue: block all dependents, then keep going
                    for dependent in scheduler.dependents_of(self.taskset, task.id):
                        dep_state = self.states[dependent]
                        if dep_state.get("status") not in ("PASSED", "SKIPPED"):
                            dep_state["status"] = "BLOCKED"
                            dep_state["last_reason_code"] = "DEPENDENCY_BLOCKED"
                            self.store.save(dep_state)
                # READY / REISSUE -> scheduler picks it up next iteration

            summary.reason = summary.reason if summary.reason != "unknown" else "done"
        finally:
            if self.lock is not None:
                self.lock.release()
                self.lock = None
            try:
                if self.git.is_repo() and not self.git.status_porcelain().strip():
                    self._checkout_integration()
            except GitError:
                pass
            update_run_rollup(self.team_dir, self.run_state)
            self._write_status()
        return summary

    def _no_task_reason(self) -> str:
        assert self.taskset is not None
        statuses = [
            self.states.get(task.id, {}).get("status", "PENDING")
            for task in self.taskset
        ]
        if all(status in ("PASSED", "SKIPPED") for status in statuses):
            return "complete"
        if any(status in ("ESCALATED", "FLAKY", "BLOCKED") for status in statuses):
            return "stalled"
        return "no-eligible-task"

    def _check_run_budget(self, started: float) -> None:
        elapsed_hours = (time.monotonic() - started) / 3600.0
        if elapsed_hours > self.config.run.max_wall_clock_hours:
            raise HarnessHalt(
                "RUN_BUDGET_EXCEEDED",
                f"wall clock {elapsed_hours:.2f}h exceeded "
                f"{self.config.run.max_wall_clock_hours}h",
            )
        total_cost = float(cost_report(self.team_dir)["total"]["cost_usd"])
        baseline = float(self.run_state.get("cost_baseline", 0.0) or 0.0)
        run_cost = max(0.0, total_cost - baseline)
        if run_cost >= self.config.run.max_total_cost_usd:
            raise HarnessHalt(
                "RUN_BUDGET_EXCEEDED",
                f"run cost ${run_cost:.2f} exceeded "
                f"${self.config.run.max_total_cost_usd:.2f}",
            )

    def _ensure_directories(self) -> None:
        for name in (
            "tasks",
            "state",
            "logs",
            "verdicts",
            "runs",
            "escalations",
            "verify",
        ):
            (self.team_dir / name).mkdir(parents=True, exist_ok=True)

    def _checkout_integration(self) -> None:
        branch = self.config.run.integration_branch
        if not self.git.has_ref(branch):
            raise HarnessHalt(
                "HARNESS_ERROR",
                f"integration branch {branch!r} not found in {self.workspace}",
            )
        if self.git.current_branch() != branch:
            self.git.checkout(branch)

    # --------------------------------------------------------------- attempt

    def _run_attempt(self, task: Task, state: dict[str, Any]) -> str:
        assert self.taskset is not None
        started_at = utc_now()
        started_monotonic = time.monotonic()
        attempt = int(state.get("current_attempt", 0)) + 1
        max_attempts = task.effective_max_attempts(
            self.config.run.max_attempts_default
        )
        timeout = task.effective_timeout(self.config.run.task_timeout_seconds)

        # Re-read the spec: never run against a file that changed mid-run.
        current = parse_task(task.path)
        if current.spec_hash != state.get("spec_hash"):
            raise HarnessHalt(
                "SPEC_MUTATED",
                f"{task.path} changed mid-run; halting",
            )
        if current.verify_hash != state.get("verify_hash"):
            raise HarnessHalt("SPEC_MUTATED", f"{task.path}: verify block changed mid-run")
        task = current

        self.git.assert_clean()

        state["status"] = "RUNNING"
        state["current_attempt"] = attempt
        state["base_commit"] = self._base_for_attempt(task, state)
        state["branch"] = f"task/{task.id}"
        state["lock"] = {"attempt": attempt, "started_at": started_at}
        state["max_attempts"] = max_attempts
        self.store.save(state)

        base_commit = state["base_commit"]
        assert base_commit is not None
        self.git.checkout_new_branch(state["branch"], base_commit)

        artifacts = AttemptArtifacts(self.team_dir, task.id, attempt)
        for stale in artifacts.root.glob(f"attempt-{attempt}"):
            if stale.is_dir() and stale.name == f"attempt-{attempt}":
                artifacts.quarantine()
                artifacts = AttemptArtifacts(self.team_dir, task.id, attempt)
                break
        artifacts.append_event(
            "attempt_start", task_id=task.id, attempt=attempt, base_commit=base_commit
        )

        worker_result: dict[str, Any] | None = None
        report: dict[str, Any] | None = None
        guard: GuardResult | None = None
        verify: VerifyResult | None = None
        verdict: dict[str, Any] = self._synthesize_verdict(
            task,
            attempt,
            "HARNESS_ERROR",
            "attempt aborted before a verdict was produced",
            "Inspect the attempt artifacts and retry.",
        )
        halt_code: str | None = None
        judge_responses: list[dict[str, Any]] = []
        worker_usage = Usage()
        judge_usage = Usage()
        limits_hit: list[str] = []
        attempt_commit: str | None = None

        try:
            system, user = build_worker_prompt(
                self.config, task, self.team_dir, self.workspace, state, attempt
            )
            prompt_text = full_prompt(system, user)
            max_input = int(self.config.defaults.get("max_input_tokens", 200000))
            if approximate_tokens(prompt_text) > max_input:
                raise PromptTooLarge(
                    f"assembled prompt is ~{approximate_tokens(prompt_text)} tokens "
                    f"(limit {max_input})"
                )
            artifacts.write_text("prompt.md", prompt_text)
            artifacts.append_event(
                "prompt_written",
                path="prompt.md",
                approx_tokens=approximate_tokens(prompt_text),
            )

            worker_result = self._run_worker_subprocess(
                task, attempt, artifacts, timeout
            )
            worker_usage = Usage(
                tokens_in=int(worker_result.get("usage", {}).get("tokens_in", 0)),
                tokens_out=int(worker_result.get("usage", {}).get("tokens_out", 0)),
                cost_usd=float(worker_result.get("usage", {}).get("cost_usd", 0.0)),
            )
            report = worker_result.get("report")
            artifacts.write_json(
                "response.json",
                {
                    "worker": {
                        "ok": worker_result.get("ok"),
                        "report": report,
                        "error_kind": worker_result.get("error_kind"),
                        "error": worker_result.get("error"),
                        "responses": worker_result.get("responses", []),
                        "tool_events": worker_result.get("tool_events", []),
                    },
                    "judge": {"responses": []},
                },
            )
            artifacts.append_event(
                "worker_end",
                ok=bool(worker_result.get("ok")),
                error_kind=worker_result.get("error_kind"),
                iterations=worker_result.get("iterations", 0),
                tokens_in=worker_usage.tokens_in,
                tokens_out=worker_usage.tokens_out,
            )
            if worker_result.get("tool_events"):
                for tool_event in worker_result["tool_events"]:
                    artifacts.append_event("tool", **tool_event)

            if worker_result.get("error_kind") == "timeout":
                limits_hit.append("timeout")
            elif worker_result.get("error_kind") == "budget_exceeded":
                limits_hit.append("token_budget")
            elif worker_result.get("error_kind") == "iteration_cap":
                limits_hit.append("iteration_cap")

            # Commit whatever the Worker produced, even on failure.
            self.git.add_all()
            commit_status = (
                (report or {}).get("status")
                or worker_result.get("error_kind")
                or "attempt"
            )
            attempt_commit = self.git.commit(
                f"{task.id} attempt {attempt}: {commit_status}"
            )
            state["attempts_used"] = int(state.get("attempts_used", 0))
            artifacts.append_event("commit", commit=attempt_commit)
            diff_text = self.git.diff(base_commit, attempt_commit)
            artifacts.write_text("diff.patch", diff_text)
            file_list = self.git.diff_name_status(base_commit, attempt_commit)

            if worker_result.get("error_kind") and worker_result.get("error_kind") != "timeout":
                reason = self._worker_error_reason(worker_result)
                verdict = self._synthesize_verdict(
                    task,
                    attempt,
                    reason,
                    f"Worker failed before reporting: {worker_result.get('error')}",
                    "Retry the attempt; if the error persists, fix the environment.",
                )
                artifacts.write_text(
                    "verify.log", "(verification skipped: worker did not report)\n"
                )
            elif worker_result.get("error_kind") == "timeout":
                verdict = self._synthesize_verdict(
                    task,
                    attempt,
                    "TIMEOUT",
                    f"Worker exceeded the {timeout}s wall clock limit.",
                    "Reduce the task scope or raise timeout_seconds.",
                )
                artifacts.write_text(
                    "verify.log", "(verification skipped: attempt timed out)\n"
                )
            else:
                guard = run_guard(
                    task, self.git, base_commit, attempt_commit, state.get("verify_hash")
                )
                if not guard.verify_ok:
                    halt_code = "SPEC_MUTATED"
                    verdict = self._synthesize_verdict(
                        task,
                        attempt,
                        "SPEC_MUTATED",
                        "The verify block changed during the attempt.",
                        "Restore the task file and resolve with `--action edit-spec`.",
                    )
                    artifacts.write_text(
                        "verify.log", "(verification skipped: spec mutated)\n"
                    )
                else:
                    artifacts.append_event(
                        "guard",
                        scope_ok=guard.scope_ok,
                        tamper_ok=guard.tamper_ok,
                        scope_violations=guard.scope_violations,
                        tamper_findings=guard.tamper_findings,
                        warnings=guard.warnings,
                    )
                if not guard.verify_ok:
                    pass
                elif not guard.scope_ok or not guard.tamper_ok:
                    reason = guard.reason_code() or "SCOPE_VIOLATION"
                    verdict = self._synthesize_verdict(
                        task,
                        attempt,
                        reason,
                        "; ".join(guard.scope_violations + guard.tamper_findings),
                        (
                            "Stay within allowed_paths and do not modify tests or "
                            "verification commands."
                        ),
                        scope_violations=guard.scope_violations,
                        tamper_findings=guard.tamper_findings,
                    )
                    artifacts.write_text(
                        "verify.log",
                        "(verification skipped: guard checks failed)\n"
                        + "\n".join(guard.tamper_findings),
                    )
                else:
                    state["status"] = "VERIFYING"
                    self.store.save(state)
                    verify = run_verify_ladder(
                        task,
                        self.workspace,
                        self.team_dir,
                        command_timeout=max(30, min(timeout, 900)),
                    )
                    artifacts.write_text("verify.log", verify.log + "\n")
                    artifacts.append_event("verify", **verify_summary(verify))
                    # Restore the committed tree; verification may have written files.
                    self.git.restore_clean(attempt_commit)

                    judge_system, judge_user = build_judge_prompt(
                        self.config,
                        task,
                        diff_text,
                        verify.log,
                        file_list,
                        self._base_hashes(guard, state),
                        attempt,
                    )
                    artifacts.write_text(
                        "judge.prompt.md", full_prompt(judge_system, judge_user)
                    )
                    try:
                        judge_result = run_judge(
                            self.config,
                            task,
                            attempt,
                            diff_text,
                            verify.log,
                            file_list,
                            self._base_hashes(guard, state),
                        )
                        verdict = judge_result.verdict
                        judge_usage = judge_result.usage
                        judge_responses = judge_result.responses
                    except JudgeError as exc:
                        if exc.kind == "env":
                            reason = "ENV_ERROR"
                        else:
                            reason = "HARNESS_ERROR"
                        verify_reason = verify.reason_code if not verify.passed else None
                        if verify_reason:
                            reason = verify_reason
                        verdict = self._synthesize_verdict(
                            task,
                            attempt,
                            reason,
                            f"Judge unavailable: {exc}",
                            "Check the judge endpoint/configuration and retry.",
                        )
                        artifacts.append_event(
                            "judge_error", kind=exc.kind, error=str(exc)
                        )

                    if guard.warnings:
                        verdict.setdefault("warnings", []).extend(guard.warnings)
                    verdict["scope_violations"] = (
                        guard.scope_violations + list(verdict.get("scope_violations", []))
                    )
                    verdict["tamper_findings"] = (
                        guard.tamper_findings + list(verdict.get("tamper_findings", []))
                    )

                    if not verify.passed:
                        objective_reason = verify.reason_code or "TEST_FAIL"
                        if verdict.get("verdict") == "PASS" or verdict.get(
                            "reason_code"
                        ) != objective_reason:
                            verdict["verdict"] = (
                                "REISSUE"
                                if verdict.get("verdict") != "ESCALATE"
                                else "ESCALATE"
                            )
                            verdict["reason_code"] = objective_reason
                        if not verdict.get("failure"):
                            verdict["failure"] = _failure_from_verify(verify)
                        if not verdict.get("fix_required"):
                            verdict["fix_required"] = (
                                "Make the failing verification command pass: "
                                + (verify.commands[-1].cmd if verify.commands else "see verify.log")
                            )
                    elif verdict.get("verdict") == "PASS" and self.config.run.flake_check:
                        rerun = run_verify_ladder(
                            task,
                            self.workspace,
                            self.team_dir,
                            command_timeout=max(30, min(timeout, 900)),
                        )
                        artifacts.write_text(
                            "verify.flake.log", rerun.log + "\n"
                        )
                        if not rerun.passed:
                            verdict = self._synthesize_verdict(
                                task,
                                attempt,
                                "FLAKY",
                                "Verification passed once and failed on the required flake re-run.",
                                "Stabilize the test or the implementation; flaky is not done.",
                            )
                            state["flaky"] = True
                        self.git.restore_clean(attempt_commit)

                artifacts.write_json(
                    "response.json",
                    {
                        "worker": {
                            "ok": worker_result.get("ok") if worker_result else False,
                            "report": report,
                            "error_kind": worker_result.get("error_kind") if worker_result else None,
                            "error": worker_result.get("error") if worker_result else None,
                            "responses": worker_result.get("responses", []) if worker_result else [],
                            "tool_events": worker_result.get("tool_events", []) if worker_result else [],
                        },
                        "judge": {
                            "responses": judge_responses,
                            "verdict": verdict,
                        },
                    },
                )
        except HarnessHalt as exc:
            halt_code = exc.reason_code
            verdict = self._synthesize_verdict(
                task,
                attempt,
                exc.reason_code,
                str(exc),
                "Resolve the halt condition, then run `harness run` again.",
            )
            artifacts.write_text(
                "verify.log", f"(verification skipped: {exc.reason_code})\n"
            )
        except PromptTooLarge as exc:
            verdict = self._synthesize_verdict(
                task,
                attempt,
                "BUDGET_EXCEEDED",
                f"Prompt too large: {exc}",
                "Decompose the task or reduce the files it needs.",
            )
            artifacts.write_text("verify.log", "(verification skipped: prompt too large)\n")
            try:
                self.git.add_all()
                attempt_commit = self.git.commit(
                    f"{task.id} attempt {attempt}: prompt_too_large"
                )
                artifacts.write_text(
                    "diff.patch", self.git.diff(base_commit, attempt_commit)
                )
            except GitError:
                attempt_commit = None
        finally:
            ended_at = utc_now()
            ended_monotonic = time.monotonic()
            if attempt_commit is None:
                try:
                    self.git.add_all()
                    attempt_commit = self.git.commit(
                        f"{task.id} attempt {attempt}: aborted"
                    )
                except GitError:
                    attempt_commit = state.get("base_commit") or ""

            assert verdict is not None
            verdict = self._finalize_verdict(
                task, attempt, verdict, guard, verify, state, max_attempts
            )
            decision = route(
                verdict.get("verdict", "REISSUE"),
                verdict.get("reason_code", "HARNESS_ERROR"),
                state,
                max_attempts,
            )
            if verdict.get("verdict") == "ESCALATE":
                status = "ESCALATED"
            elif verdict.get("reason_code") == "FLAKY":
                status = "FLAKY"
            else:
                status = decision.status
            if halt_code:
                status = "HALT"

            if decision.consumes_attempt:
                state["attempts_used"] = int(state.get("attempts_used", 0)) + 1
            if decision.non_consuming_code:
                counts = state.setdefault("non_consuming", {})
                counts[decision.non_consuming_code] = decision.non_consuming_count
            state["status"] = "READY" if halt_code else status
            state["last_verdict"] = f"verdicts/{task.id}-attempt-{attempt}.json"
            state["last_reason_code"] = verdict.get("reason_code")
            state["last_failure"] = verdict.get("failure") or ""
            state["last_fix_required"] = verdict.get("fix_required") or ""
            state["lock"] = None

            verdict_path = self.team_dir / "verdicts" / f"{task.id}-attempt-{attempt}.json"
            atomic_write_json(verdict_path, verdict)
            artifacts.write_json("verdict.json", verdict)

            wall_seconds = int(ended_monotonic - started_monotonic)
            tokens_in = worker_usage.tokens_in + judge_usage.tokens_in
            tokens_out = worker_usage.tokens_out + judge_usage.tokens_out
            cost_usd = round(worker_usage.cost_usd + judge_usage.cost_usd, 6)
            state.setdefault("history", []).append(
                {
                    "attempt": attempt,
                    "started_at": started_at,
                    "ended_at": ended_at,
                    "commit": attempt_commit,
                    "base_commit": base_commit,
                    "verdict": verdict.get("verdict"),
                    "reason_code": verdict.get("reason_code"),
                    "failure": verdict.get("failure") or "",
                    "fix_required": verdict.get("fix_required") or "",
                    "consumed": decision.consumes_attempt,
                    "tokens_in": worker_usage.tokens_in + judge_usage.tokens_in,
                    "tokens_out": worker_usage.tokens_out + judge_usage.tokens_out,
                    "cost_usd": cost_usd,
                    "wall_seconds": wall_seconds,
                    "model": {
                        "worker": self.config.roles["worker"].model or "mock",
                        "judge": self.config.roles["judge"].model or "mock",
                    },
                }
            )
            totals = state.setdefault(
                "totals",
                {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "wall_seconds": 0},
            )
            totals["tokens_in"] = int(totals.get("tokens_in", 0)) + tokens_in
            totals["tokens_out"] = int(totals.get("tokens_out", 0)) + tokens_out
            totals["cost_usd"] = round(float(totals.get("cost_usd", 0.0)) + cost_usd, 6)
            totals["wall_seconds"] = int(totals.get("wall_seconds", 0)) + wall_seconds

            meta = {
                "task_id": task.id,
                "attempt": attempt,
                "commit": attempt_commit,
                "base_commit": base_commit,
                "model": {
                    "worker": self.config.roles["worker"].model or "mock",
                    "judge": self.config.roles["judge"].model or "mock",
                },
                "started_at": started_at,
                "ended_at": ended_at,
                "wall_seconds": wall_seconds,
                "tokens": {"in": tokens_in, "out": tokens_out},
                "cost_usd": cost_usd,
                "iterations": int((worker_result or {}).get("iterations", 0)) + (1 if judge_responses else 0),
                "exit": "ok" if (worker_result or {}).get("ok") else ((worker_result or {}).get("error_kind") or "unknown"),
                "limits_hit": limits_hit,
            }
            artifacts.write_json("meta.json", meta)
            artifacts.append_event(
                "verdict",
                verdict=verdict.get("verdict"),
                reason_code=verdict.get("reason_code"),
                status=state["status"],
                attempts_used=state.get("attempts_used"),
                cost_usd=cost_usd,
            )

            self._finish_git(task, state, status, attempt_commit, verdict)
            if status == "PASSED":
                append_regression_function(self.team_dir, task)
            if status in ("ESCALATED", "FLAKY"):
                write_escalation(
                    self.team_dir, task, state, verdict.get("reason_code", "UNKNOWN")
                )
            if halt_code:
                self.run_state["halted"] = f"{halt_code}: {verdict.get('failure', '')}"
                self.store.save_run_state(self.run_state)
            self.store.save(state)
            append_attempt_log(
                self.team_dir,
                task,
                attempt,
                state,
                (report or {}).get("summary", "") if report else "",
                guard,
                verify,
                verdict,
                verdict_path,
                ended_at,
            )
            self.states[task.id] = state
            self._write_status()
        if halt_code:
            return "HALT"
        return state["status"]

    def _base_for_attempt(self, task: Task, state: dict[str, Any]) -> str:
        integration = self.git.rev_parse(self.config.run.integration_branch)
        if (
            not self.config.run.reset_on_reissue
            and state.get("base_commit")
            and state.get("branch")
            and self.git.has_ref(state["branch"])
        ):
            return self.git.rev_parse(state["branch"])
        return integration

    def _run_worker_subprocess(
        self,
        task: Task,
        attempt: int,
        artifacts: AttemptArtifacts,
        timeout: int,
    ) -> dict[str, Any]:
        config_path = self.config.config_path
        if config_path is None:
            raise HarnessHalt(
                "HARNESS_ERROR",
                "a config file is required to spawn the Worker agent",
            )
        prompt_path = artifacts.file("prompt.md")
        result_path = artifacts.file(".worker-result.json")
        command = [
            sys.executable,
            "-m",
            "ai_team.worker_agent",
            "--config",
            str(config_path),
            "--root",
            str(self.config.root),
            "--workspace",
            str(self.workspace),
            "--prompt",
            str(prompt_path),
            "--task-id",
            task.id,
            "--result",
            str(result_path),
            "--deadline-seconds",
            str(max(5, timeout - 10)),
            "--max-tokens",
            str(task.max_tokens or int(self.config.defaults.get("max_tokens_per_attempt", 200000))),
        ]
        env = dict(os.environ)
        src = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        started = time.monotonic()
        process = subprocess.Popen(
            command,
            cwd=str(self.workspace),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
        timed_out = False
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            self._terminate_process_group(process)
            try:
                stdout, stderr = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                stdout, stderr = "", ""
        wall = round(time.monotonic() - started, 3)
        artifacts.write_text(
            "worker.log",
            f"# worker process\nwall_seconds: {wall}\nexit: {process.returncode}\n"
            f"timed_out: {timed_out}\n\n## stdout\n{stdout}\n\n## stderr\n{stderr}\n",
        )
        artifacts.append_event(
            "worker_process",
            exit=process.returncode,
            wall_seconds=wall,
            timed_out=timed_out,
        )
        if timed_out:
            return {
                "ok": False,
                "report": None,
                "error_kind": "timeout",
                "error": f"worker exceeded {timeout}s",
                "iterations": 0,
                "usage": {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0},
                "responses": [],
                "tool_events": [],
            }
        if result_path.is_file():
            try:
                payload = json.loads(result_path.read_text(encoding="utf-8"))
                try:
                    result_path.unlink()
                except OSError:
                    pass
                return payload
            except (OSError, json.JSONDecodeError) as exc:
                return {
                    "ok": False,
                    "report": None,
                    "error_kind": "harness_error",
                    "error": f"worker result was unreadable: {exc}",
                    "iterations": 0,
                    "usage": {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0},
                    "responses": [],
                    "tool_events": [],
                }
        return {
            "ok": False,
            "report": None,
            "error_kind": "harness_error",
            "error": f"worker exited {process.returncode} without writing a result; "
            f"stderr: {stderr[-2000:]}",
            "iterations": 0,
            "usage": {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0},
            "responses": [],
            "tool_events": [],
        }

    def _terminate_process_group(self, process: subprocess.Popen) -> None:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if process.poll() is not None:
                return
            time.sleep(0.1)
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def _worker_error_reason(self, result: dict[str, Any]) -> str:
        kind = result.get("error_kind")
        return {
            "llm_error": "ENV_ERROR",
            "budget_exceeded": "BUDGET_EXCEEDED",
            "iteration_cap": "ITERATION_CAP",
            "invalid_report": "MISSING_LOG",
            "harness_error": "HARNESS_ERROR",
            "timeout": "TIMEOUT",
        }.get(str(kind), "HARNESS_ERROR")

    def _synthesize_verdict(
        self,
        task: Task,
        attempt: int,
        reason_code: str,
        failure: str,
        fix_required: str,
        scope_violations: list[str] | None = None,
        tamper_findings: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "task_id": task.id,
            "attempt": attempt,
            "verdict": "REISSUE" if reason_code not in ("AMBIGUOUS_SPEC",) else "ESCALATE",
            "reason_code": reason_code,
            "checks": {},
            "criteria": [],
            "failure": failure,
            "fix_required": fix_required,
            "scope_violations": scope_violations or [],
            "tamper_findings": tamper_findings or [],
        }

    def _finalize_verdict(
        self,
        task: Task,
        attempt: int,
        verdict: dict[str, Any],
        guard: GuardResult | None,
        verify: VerifyResult | None,
        state: dict[str, Any],
        max_attempts: int,
    ) -> dict[str, Any]:
        verdict = dict(verdict)
        verdict["task_id"] = task.id
        verdict["attempt"] = attempt
        verdict["verdict"] = str(verdict.get("verdict", "REISSUE")).upper()
        verdict.setdefault("checks", {})
        verdict.setdefault("criteria", [])
        verdict.setdefault("failure", "")
        verdict.setdefault("fix_required", "")
        verdict.setdefault("scope_violations", [])
        verdict.setdefault("tamper_findings", [])
        if guard is not None:
            verdict["checks"].update(guard.checks())
        if verify is not None:
            verdict["checks"].update(
                {
                    "ladder_passed": verify.passed,
                    "verify_reason": verify.reason_code,
                }
            )
        # Evidence rule, enforced again after any judge/control-plane edits.
        for criterion in verdict.get("criteria", []):
            if criterion.get("met") and not str(criterion.get("evidence", "")).strip():
                criterion["met"] = False
                verdict.setdefault("evidence_downgrades", []).append(
                    criterion.get("criterion", "")
                )
        # A PASS is impossible if any objective gate failed.
        if verdict["verdict"] == "PASS":
            if guard is not None and (not guard.scope_ok or not guard.tamper_ok):
                verdict["verdict"] = "REISSUE"
                verdict["reason_code"] = guard.reason_code()
            elif verify is not None and not verify.passed:
                verdict["verdict"] = "REISSUE"
                verdict["reason_code"] = verify.reason_code or "TEST_FAIL"
            elif any(not c.get("met") for c in verdict.get("criteria", [])):
                verdict["verdict"] = "REISSUE"
                verdict["reason_code"] = "CRITERIA_UNMET"
        if (
            verdict["verdict"] != "PASS"
            and verify is not None
            and not verify.passed
            and verdict.get("reason_code") in (None, "", "PASS")
        ):
            verdict["reason_code"] = verify.reason_code or "TEST_FAIL"
        if verdict["verdict"] != "PASS" and not verdict.get("reason_code"):
            verdict["reason_code"] = "HARNESS_ERROR"
        return verdict

    def _base_hashes(self, guard: GuardResult, state: dict[str, Any]) -> str:
        lines = [f"verify_block: {state.get('verify_hash')}"]
        for path, hashes in sorted(guard.test_hashes.items()):
            lines.append(
                f"{path}: base={hashes.get('base')} attempt={hashes.get('attempt')}"
            )
        return "\n".join(lines)

    def _finish_git(
        self,
        task: Task,
        state: dict[str, Any],
        status: str,
        attempt_commit: str | None,
        verdict: dict[str, Any],
    ) -> None:
        branch = state.get("branch") or f"task/{task.id}"
        base = state.get("base_commit")
        if status == "PASSED":
            self.git.assert_clean()
            self.git.checkout(self.config.run.integration_branch)
            self.git.merge_no_ff(branch, f"Merge {task.id}: {task.title}")
            self.git.tag(f"{task.id}-pass")
            self.git.restore_clean(self.git.head())
            return
        if attempt_commit and self.git.has_ref(attempt_commit):
            self.git.restore_clean(attempt_commit)
        if self.config.run.reset_on_reissue and base and self.git.has_ref(base):
            self.git.checkout(branch)
            self.git.reset_hard(base)
            self.git.clean()
        if self.git.current_branch() != self.config.run.integration_branch:
            self.git.checkout(self.config.run.integration_branch)

    # -------------------------------------------------------------- dry run

    def _dry_run(self) -> None:
        assert self.taskset is not None
        for task in self.taskset:
            state = self.states.get(task.id)
            system, user = build_worker_prompt(
                self.config, task, self.team_dir, self.workspace, state,
                int((state or {}).get("current_attempt", 0)) + 1,
            )
            prompt = full_prompt(system, user)
            run_dir = self.team_dir / "runs" / task.id / "dry-run"
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "prompt.md").write_text(prompt, encoding="utf-8")
            judge_system, judge_user = build_judge_prompt(
                self.config, task, "(dry run: no diff)", "(dry run)", "(dry run)", "(dry run)",
                int((state or {}).get("current_attempt", 0)) + 1,
            )
            (run_dir / "judge.prompt.md").write_text(
                full_prompt(judge_system, judge_user), encoding="utf-8"
            )
            self._write_status()

    # -------------------------------------------------------------- commands

    def _write_status(self) -> None:
        assert self.taskset is not None
        write_status(
            self.team_dir,
            self.taskset,
            self.states,
            self.run_state,
            self.config.run.integration_branch,
        )

    def plan(self) -> list[dict[str, Any]]:
        self.load(require_workspace=False)
        return scheduler.execution_plan(self.taskset, self.states)

    def status(self, as_json: bool = False) -> str:
        self.load(require_workspace=False)
        self.run_state = self.store.load_run_state()
        if as_json:
            return json.dumps(
                {
                    "tasks": scheduler.execution_plan(self.taskset, self.states),
                    "rollup": compute_rollup(self.states.values()),
                    "run": self.run_state,
                },
                indent=2,
            )
        self._write_status()
        return (self.team_dir / "STATUS.md").read_text(encoding="utf-8")

    def cost(self, as_json: bool = False) -> str:
        report = cost_report(self.team_dir)
        if as_json:
            return json.dumps(report, indent=2)
        return render_cost(report)

    def recover(self) -> list[str]:
        self.load(require_workspace=True)
        existing = read_lock(self.team_dir)
        if existing and lock_is_live(existing):
            raise HarnessHalt(
                "HARNESS_ERROR",
                f"a live harness process owns the lock (pid {existing.pid}); refusing to recover",
            )
        actions: list[str] = []
        removed = remove_stale_lock(self.team_dir)
        if removed:
            actions.append(f"removed stale lock from pid {removed.pid}")
        for task in self.taskset:
            state = self.states.get(task.id)
            if not state:
                continue
            if state.get("status") not in ("RUNNING", "VERIFYING"):
                continue
            attempt = int(state.get("current_attempt", 0))
            moved = quarantine_attempts(self.team_dir, task.id, attempt)
            for path in moved:
                actions.append(f"quarantined {path}")
            base = state.get("base_commit")
            branch = state.get("branch")
            try:
                if branch and self.git.has_ref(branch) and base and self.git.has_ref(base):
                    self.git.checkout(branch)
                    self.git.reset_hard(base)
                    self.git.clean()
            except GitError as exc:
                actions.append(f"warning: could not reset {branch}: {exc}")
            try:
                if self.git.current_branch() != self.config.run.integration_branch:
                    self.git.checkout(self.config.run.integration_branch)
            except GitError:
                pass
            state["status"] = "PENDING"
            state["lock"] = None
            self.store.save(state)
            self.states[task.id] = state
            actions.append(f"{task.id}: RUNNING -> PENDING (attempt {attempt} reset)")
        self.run_state["halted"] = None
        self.store.save_run_state(self.run_state)
        self._write_status()
        return actions

    def unblock(self, task_id: str) -> str:
        self.load(require_workspace=False)
        task = self.taskset.tasks.get(task_id)
        if task is None:
            raise HarnessHalt("HARNESS_ERROR", f"unknown task {task_id}")
        state = self.states.get(task_id)
        if state is None:
            raise HarnessHalt("HARNESS_ERROR", f"no state for {task_id}")
        if state.get("status") != "BLOCKED":
            raise HarnessHalt(
                "HARNESS_ERROR",
                f"{task_id} is {state.get('status')}, not BLOCKED",
            )
        state["status"] = "PENDING"
        state.setdefault("non_consuming", {})["ENV_ERROR"] = 0
        state["last_reason_code"] = None
        self.store.save(state)
        return f"{task_id}: BLOCKED -> PENDING"

    def approve(self, stage: str) -> str:
        self.load(require_workspace=False)
        if stage not in self.taskset.stages():
            raise HarnessHalt("HARNESS_ERROR", f"unknown stage {stage!r}")
        approved = self.run_state.setdefault("approved_stages", [])
        if stage not in approved:
            approved.append(stage)
        if self.run_state.get("pending_gate") == stage:
            self.run_state["pending_gate"] = None
        self.store.save_run_state(self.run_state)
        return f"stage {stage} approved"

    def resolve(self, task_id: str, action: str) -> str:
        self.load(require_workspace=False)
        task = self.taskset.tasks.get(task_id)
        if task is None:
            raise HarnessHalt("HARNESS_ERROR", f"unknown task {task_id}")
        state = self.states.get(task_id)
        if state is None:
            raise HarnessHalt("HARNESS_ERROR", f"no state for {task_id}")
        if action == "skip":
            state["status"] = "SKIPPED"
            state["last_reason_code"] = "SKIPPED_BY_HUMAN"
        elif action in ("retry", "edit-spec"):
            current = parse_task(task.path)
            if action == "edit-spec" and current.spec_hash == state.get("spec_hash"):
                raise HarnessHalt(
                    "HARNESS_ERROR",
                    f"{task.path} is unchanged; edit the spec first or use --action retry",
                )
            if action == "retry" and current.spec_hash != state.get("spec_hash"):
                current = None
            if current is not None:
                state["spec_hash"] = current.spec_hash
                state["verify_hash"] = current.verify_hash
                state["max_attempts"] = current.effective_max_attempts(
                    self.config.run.max_attempts_default
                )
            state["status"] = "PENDING"
            state["attempts_used"] = 0
            state["non_consuming"] = {}
            state["last_reason_code"] = None
            state["last_failure"] = None
            state["last_fix_required"] = None
            state["lock"] = None
        else:
            raise HarnessHalt("HARNESS_ERROR", f"unknown action {action!r}")
        self.store.save(state)
        return f"{task_id}: -> {state['status']}"

    def replay(self, task_id: str, attempt: int) -> dict[str, Any]:
        self.load(require_workspace=False)
        task = self.taskset.tasks.get(task_id)
        if task is None:
            raise HarnessHalt("HARNESS_ERROR", f"unknown task {task_id}")
        run_dir = self.team_dir / "runs" / task_id / f"attempt-{attempt}"
        diff_path = run_dir / "diff.patch"
        verify_path = run_dir / "verify.log"
        if not diff_path.is_file() or not verify_path.is_file():
            raise HarnessHalt(
                "HARNESS_ERROR",
                f"artifacts for {task_id} attempt {attempt} are missing",
            )
        meta_path = run_dir / "meta.json"
        meta = {}
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                meta = {}
        base_commit = (meta.get("base_commit") or "")
        file_list = ""
        if base_commit and self.git.has_ref(base_commit):
            head = meta.get("commit") or base_commit
            if self.git.has_ref(head):
                file_list = self.git.diff_name_status(base_commit, head)
        result = run_judge(
            self.config,
            task,
            attempt,
            diff_path.read_text(encoding="utf-8"),
            verify_path.read_text(encoding="utf-8"),
            file_list,
            f"verify_block: {(self.states.get(task_id) or {}).get('verify_hash')}",
        )
        payload = result.verdict
        out = run_dir / "verdict.replay.json"
        atomic_write_json(out, payload)
        return {
            "verdict": payload,
            "usage": {
                "tokens_in": result.usage.tokens_in,
                "tokens_out": result.usage.tokens_out,
                "cost_usd": result.usage.cost_usd,
            },
            "path": str(out),
        }


# ------------------------------------------------------------------- helpers


def _failure_from_verify(verify: VerifyResult) -> str:
    if verify.failing_owner:
        return f"Regression suite failed in {verify.failing_owner}."
    if verify.commands:
        command = verify.commands[-1]
        output = command.output.strip().splitlines()
        tail = " | ".join(output[-4:]) if output else "(no output)"
        return f"Verification command failed ({command.exit_code}): {command.cmd} — {tail}"
    return "Verification failed."


def init_project(config: Config, path: Path | None = None) -> list[str]:
    root = path.resolve() if path else config.root
    team_dir = root / "ai-team"
    workspace = root / "workspace"
    actions: list[str] = []
    if team_dir == config.run.team_dir and config.root == root:
        team_dir = config.run.team_dir
        workspace = config.run.workspace
    for name in ("tasks", "state", "logs", "verdicts", "runs", "escalations", "verify"):
        (team_dir / name).mkdir(parents=True, exist_ok=True)
    agents = team_dir / "AGENTS.md"
    if not agents.is_file():
        agents.write_text(AGENTS_TEMPLATE, encoding="utf-8")
        actions.append(f"created {agents}")
    status = team_dir / "STATUS.md"
    if not status.is_file():
        status.write_text(
            "# Run status\n\n> No run yet. Generated by `harness status`.\n",
            encoding="utf-8",
        )
        actions.append(f"created {status}")
    gitignore = team_dir / ".gitignore"
    if not gitignore.is_file():
        gitignore.write_text(".lock\n", encoding="utf-8")
    ensure_regression_suite(team_dir)
    workspace.mkdir(parents=True, exist_ok=True)
    git = Git(workspace)
    if not git.is_repo():
        subprocess.run(
            ["git", "init", "-b", "main", str(workspace)],
            check=True,
            capture_output=True,
            text=True,
        )
        actions.append(f"initialized git repository at {workspace}")
    ensure_initial_commit(workspace)
    actions.append("ai-team scaffold ready")
    return actions


AGENTS_TEMPLATE = """# AGENTS.md — project rules

## Stack

- Language: <fill in>
- Build: <command>
- Test: <command>

## Commands

- Build: `<build command>`
- Test: `<test command>`
- Lint: `<lint command>`

## Rules

- Do not modify files outside the task's allowed_paths.
- Do not modify test files, CI configuration, or dependencies.
- Do not reformat unrelated code.
- Keep changes minimal and focused on the task.

## Do not touch

- <generated files, vendored code, secrets>
"""


def lint_project(config: Config) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    team_dir = config.run.team_dir
    if not team_dir.is_dir():
        return [f"{team_dir} does not exist; run `harness init`"], warnings
    try:
        taskset = load_tasks(team_dir)
    except TaskError as exc:
        return [str(exc)], warnings
    ids = set(taskset.tasks)
    for task in taskset:
        for dependency in task.depends_on:
            if dependency not in ids:
                errors.append(f"{task.path}: unknown dependency {dependency}")
        if any(len(pattern) > 200 for pattern in task.allowed_paths):
            warnings.append(f"{task.path}: unusually long allowed_paths pattern")
        parent = task.path.parent.name
        if parent.startswith("stage-") and parent != task.stage:
            warnings.append(
                f"{task.path}: parent directory {parent!r} != stage {task.stage!r}"
            )
    return errors, warnings


def lint_summary(config: Config) -> str:
    errors, warnings = lint_project(config)
    lines = []
    if errors:
        lines.append(f"{len(errors)} error(s):")
        lines.extend(f"  - {error}" for error in errors)
    else:
        lines.append("task lint: OK")
    if warnings:
        lines.append(f"{len(warnings)} warning(s):")
        lines.extend(f"  - {warning}" for warning in warnings)
    return "\n".join(lines)
