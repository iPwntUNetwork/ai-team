"""Durable state: atomic JSON writes and the task state machine's data."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

STATUSES = {
    "PENDING",
    "READY",
    "RUNNING",
    "VERIFYING",
    "PASSED",
    "REISSUE",
    "ESCALATED",
    "BLOCKED",
    "SKIPPED",
    "FLAKY",
}
TERMINAL = {"PASSED", "ESCALATED", "SKIPPED", "FLAKY"}

NON_CONSUMING = {
    "SCOPE_VIOLATION": 2,
    "ENV_ERROR": 3,
    "HARNESS_ERROR": 1,
}

HALT_CODES = {
    "SPEC_MUTATED",
    "DIRTY_WORKSPACE",
    "RUN_BUDGET_EXCEEDED",
}


class StateError(ValueError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        _fsync_dir(path.parent)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def read_json(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except OSError as exc:
        raise StateError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise StateError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise StateError(f"{path}: top-level JSON value must be an object")
    return payload


def new_task_state(
    task_id: str,
    spec_hash: str,
    verify_hash: str,
    max_attempts: int,
) -> dict[str, Any]:
    return {
        "id": task_id,
        "spec_hash": spec_hash,
        "verify_hash": verify_hash,
        "status": "PENDING",
        "attempts_used": 0,
        "max_attempts": max_attempts,
        "current_attempt": 0,
        "base_commit": None,
        "branch": None,
        "last_verdict": None,
        "last_reason_code": None,
        "last_failure": None,
        "last_fix_required": None,
        "history": [],
        "totals": {
            "tokens_in": 0,
            "tokens_out": 0,
            "cost_usd": 0.0,
            "wall_seconds": 0,
        },
        "non_consuming": {},
        "lock": None,
    }


class StateStore:
    def __init__(self, team_dir: Path):
        self.team_dir = team_dir
        self.state_dir = team_dir / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def path(self, task_id: str) -> Path:
        return self.state_dir / f"{task_id}.json"

    def load(self, task_id: str) -> dict[str, Any] | None:
        path = self.path(task_id)
        if not path.is_file():
            return None
        state = read_json(path)
        validate_state(state, path)
        if state.get("id") != task_id:
            raise StateError(f"{path}: id mismatch ({state.get('id')!r} != {task_id!r})")
        return state

    def save(self, state: dict[str, Any]) -> None:
        task_id = state.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise StateError("state is missing id")
        path = self.path(task_id)
        validate_state(state, path)
        atomic_write_json(path, state)

    def all(self) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        if not self.state_dir.is_dir():
            return result
        for path in sorted(self.state_dir.glob("*.json")):
            if path.name.startswith("_"):
                continue
            try:
                state = read_json(path)
            except StateError:
                continue
            task_id = state.get("id")
            if isinstance(task_id, str):
                result[task_id] = state
        return result

    def ensure(
        self,
        task_id: str,
        spec_hash: str,
        verify_hash: str,
        max_attempts: int,
    ) -> dict[str, Any]:
        existing = self.load(task_id)
        if existing is None:
            existing = new_task_state(task_id, spec_hash, verify_hash, max_attempts)
            self.save(existing)
        return existing

    def run_state_path(self) -> Path:
        return self.state_dir / "_run.json"

    def load_run_state(self) -> dict[str, Any]:
        path = self.run_state_path()
        if not path.is_file():
            return _new_run_state()
        try:
            state = read_json(path)
        except StateError:
            return _new_run_state()
        base = _new_run_state()
        base.update(state)
        base.setdefault("approved_stages", [])
        base.setdefault("pending_gate", None)
        base.setdefault("halted", None)
        base.setdefault("rollup", base.get("rollup", {}))
        return base

    def save_run_state(self, state: dict[str, Any]) -> None:
        atomic_write_json(self.run_state_path(), state)


def _new_run_state() -> dict[str, Any]:
    return {
        "started_at": None,
        "approved_stages": [],
        "pending_gate": None,
        "halted": None,
        "rollup": {},
    }


def validate_state(state: dict[str, Any], path: Path | None = None) -> None:
    where = f"{path}: " if path else ""
    status = state.get("status")
    if status not in STATUSES:
        raise StateError(f"{where}invalid status {status!r}")
    for key in ("attempts_used", "max_attempts", "current_attempt"):
        value = state.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise StateError(f"{where}{key} must be a non-negative integer")
    if not isinstance(state.get("history"), list):
        raise StateError(f"{where}history must be a list")
    if not isinstance(state.get("totals"), dict):
        raise StateError(f"{where}totals must be an object")


def attempted_states(states: Iterable[dict[str, Any]]) -> int:
    return sum(1 for state in states if state.get("attempts_used", 0) > 0)


def compute_rollup(states: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rollup = {
        "tasks": 0,
        "statuses": {},
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": 0.0,
        "wall_seconds": 0,
    }
    for state in states:
        rollup["tasks"] += 1
        status = state.get("status", "UNKNOWN")
        rollup["statuses"][status] = rollup["statuses"].get(status, 0) + 1
        totals = state.get("totals", {})
        rollup["tokens_in"] += int(totals.get("tokens_in", 0) or 0)
        rollup["tokens_out"] += int(totals.get("tokens_out", 0) or 0)
        rollup["cost_usd"] += float(totals.get("cost_usd", 0.0) or 0.0)
        rollup["wall_seconds"] += int(totals.get("wall_seconds", 0) or 0)
    rollup["cost_usd"] = round(rollup["cost_usd"], 6)
    return rollup
