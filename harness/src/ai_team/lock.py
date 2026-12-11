"""Run-level lock with heartbeat, used for crash detection and recovery."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .state import atomic_write_json, utc_now

DEFAULT_STALE_SECONDS = 60


class LockError(RuntimeError):
    pass


@dataclass
class Lock:
    pid: int
    host: str
    started_at: str
    heartbeat_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "host": self.host,
            "started_at": self.started_at,
            "heartbeat_at": self.heartbeat_at,
        }


def lock_path(team_dir: Path) -> Path:
    return team_dir / ".lock"


def read_lock(team_dir: Path) -> Lock | None:
    path = lock_path(team_dir)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return Lock(
            pid=int(payload["pid"]),
            host=str(payload["host"]),
            started_at=str(payload["started_at"]),
            heartbeat_at=str(payload["heartbeat_at"]),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _parse_time(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def lock_age_seconds(lock: Lock) -> float:
    stamp = _parse_time(lock.heartbeat_at)
    if stamp is None:
        return float("inf")
    return (datetime.now(timezone.utc) - stamp).total_seconds()


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def lock_is_live(lock: Lock, stale_after: int = DEFAULT_STALE_SECONDS) -> bool:
    if lock_age_seconds(lock) > stale_after:
        return False
    if lock.host == socket.gethostname():
        return pid_alive(lock.pid)
    return True


class RunLock:
    """Exclusive lock file plus a background heartbeat thread."""

    def __init__(
        self,
        team_dir: Path,
        heartbeat_seconds: float = 10.0,
        stale_after: int = DEFAULT_STALE_SECONDS,
    ):
        self.team_dir = team_dir
        self.path = lock_path(team_dir)
        self.heartbeat_seconds = heartbeat_seconds
        self.stale_after = stale_after
        self.lock: Lock | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def acquire(self) -> Lock:
        self.team_dir.mkdir(parents=True, exist_ok=True)
        existing = read_lock(self.team_dir)
        if existing and lock_is_live(existing, self.stale_after):
            raise LockError(
                f"another harness process owns {self.path} "
                f"(pid {existing.pid} on {existing.host}, heartbeat {existing.heartbeat_at})"
            )
        now = utc_now()
        lock = Lock(
            pid=os.getpid(),
            host=socket.gethostname(),
            started_at=now,
            heartbeat_at=now,
        )
        atomic_write_json(self.path, lock.to_dict())
        self.lock = lock
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._heartbeat_loop, name="harness-lock-heartbeat", daemon=True
        )
        self._thread.start()
        return lock

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self.heartbeat_seconds):
            self.heartbeat()

    def heartbeat(self) -> None:
        if self.lock is None:
            return
        current = read_lock(self.team_dir)
        if current is not None and current.pid != self.lock.pid:
            return
        self.lock.heartbeat_at = utc_now()
        try:
            atomic_write_json(self.path, self.lock.to_dict())
        except OSError:
            pass

    def release(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        current = read_lock(self.team_dir)
        if current is not None and self.lock is not None and current.pid == self.lock.pid:
            try:
                self.path.unlink()
            except OSError:
                pass
        self.lock = None

    def __enter__(self) -> "RunLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def remove_stale_lock(team_dir: Path, stale_after: int = DEFAULT_STALE_SECONDS) -> Lock | None:
    existing = read_lock(team_dir)
    if existing and not lock_is_live(existing, stale_after):
        try:
            lock_path(team_dir).unlink()
        except OSError:
            pass
        return existing
    return None
