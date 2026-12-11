"""Per-attempt artifact capture. Disk is cheap; a lost run is not."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .state import atomic_write_json, utc_now


class AttemptArtifacts:
    def __init__(self, team_dir: Path, task_id: str, attempt: int):
        self.task_id = task_id
        self.attempt = attempt
        self.root = team_dir / "runs" / task_id
        self.dir = self.root / f"attempt-{attempt}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.dir / "events.jsonl"

    def file(self, name: str) -> Path:
        return self.dir / name

    def write_text(self, name: str, content: str) -> Path:
        path = self.file(name)
        path.write_text(content, encoding="utf-8")
        return path

    def write_json(self, name: str, payload: Any) -> Path:
        path = self.file(name)
        atomic_write_json(path, payload)
        return path

    def append_event(self, event_type: str, **payload: Any) -> None:
        record = {"ts": utc_now(), "type": event_type, "payload": payload}
        with self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
            handle.flush()

    def events(self) -> list[dict[str, Any]]:
        if not self.events_path.is_file():
            return []
        events = []
        for line in self.events_path.read_text(encoding="utf-8").splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return events

    def quarantine(self) -> Path | None:
        """Move a partial attempt directory aside so a retry starts clean."""
        if not self.dir.exists():
            return None
        stamp = utc_now().replace(":", "").replace("-", "")
        target = self.root / f"attempt-{self.attempt}.partial-{stamp}"
        counter = 1
        while target.exists():
            target = self.root / f"attempt-{self.attempt}.partial-{stamp}-{counter}"
            counter += 1
        self.dir.rename(target)
        return target


def quarantine_attempts(team_dir: Path, task_id: str, attempt: int) -> list[Path]:
    root = team_dir / "runs" / task_id
    moved: list[Path] = []
    if not root.is_dir():
        return moved
    for path in sorted(root.glob(f"attempt-{attempt}*")):
        if ".partial" in path.name:
            continue
        stamp = utc_now().replace(":", "").replace("-", "")
        target = root / f"{path.name}.partial-{stamp}"
        counter = 1
        while target.exists():
            target = root / f"{path.name}.partial-{stamp}-{counter}"
            counter += 1
        path.rename(target)
        moved.append(target)
    return moved
