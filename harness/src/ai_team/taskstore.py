"""Task specs: parsing, validation, hashing and the dependency graph."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from . import miniyaml

ID_RE = re.compile(r"^p\d{3,}$")
STAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
KNOWN_FIELDS = {
    "id",
    "title",
    "stage",
    "depends_on",
    "allowed_paths",
    "verify",
    "max_attempts",
    "timeout_seconds",
    "max_tokens",
    "human_review",
}
KNOWN_VERIFY_FIELDS = {"cmd", "expect_exit", "level", "label"}


class TaskError(ValueError):
    pass


@dataclass(frozen=True)
class VerifyCommand:
    cmd: str
    expect_exit: int = 0
    level: int | None = None
    label: str | None = None

    def effective_level(self) -> int:
        if self.level is not None:
            return self.level
        return infer_level(self.cmd)

    def reason_code(self) -> str:
        return reason_for_level(self.effective_level(), self.cmd)

    def as_dict(self) -> dict[str, Any]:
        return {
            "cmd": self.cmd,
            "expect_exit": self.expect_exit,
            "level": self.level,
            "label": self.label,
        }


@dataclass
class Task:
    id: str
    title: str
    stage: str
    depends_on: list[str]
    allowed_paths: list[str]
    verify: list[VerifyCommand]
    body: str
    path: Path
    spec_hash: str
    verify_hash: str
    max_attempts: int | None = None
    timeout_seconds: int | None = None
    max_tokens: int | None = None
    human_review: bool = False
    frontmatter: dict[str, Any] = field(default_factory=dict)

    def effective_max_attempts(self, default: int) -> int:
        return self.max_attempts or default

    def effective_timeout(self, default: int) -> int:
        return self.timeout_seconds or default

    def verify_text(self) -> str:
        return "\n".join(
            f"$ {entry.cmd}  (expect exit {entry.expect_exit})" for entry in self.verify
        )


@dataclass
class TaskSet:
    tasks: dict[str, Task]
    order: list[str]

    def __iter__(self):
        return (self.tasks[task_id] for task_id in self.order)

    def __len__(self) -> int:
        return len(self.tasks)

    def get(self, task_id: str) -> Task:
        return self.tasks[task_id]

    def stages(self) -> list[str]:
        seen: list[str] = []
        for task in self:
            if task.stage not in seen:
                seen.append(task.stage)
        return seen


def parse_task(path: Path) -> Task:
    try:
        raw_bytes = path.read_bytes()
        text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TaskError(f"{path}: cannot read task file: {exc}") from exc

    frontmatter, body = _split_frontmatter(text, path)
    spec_hash = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()

    if not isinstance(frontmatter, dict):
        raise TaskError(f"{path}: frontmatter must be a mapping")
    unknown = sorted(set(frontmatter) - KNOWN_FIELDS)
    if unknown:
        raise TaskError(f"{path}: unknown frontmatter field(s): {', '.join(unknown)}")

    for required in ("id", "title", "stage", "depends_on", "allowed_paths", "verify"):
        if required not in frontmatter:
            raise TaskError(f"{path}: missing required field '{required}'")

    task_id = frontmatter["id"]
    if not isinstance(task_id, str) or not ID_RE.match(task_id):
        raise TaskError(
            f"{path}: id must match ^p\\d{{3,}}$ (global, zero-padded), got {task_id!r}"
        )

    title = frontmatter["title"]
    if not isinstance(title, str) or not title.strip():
        raise TaskError(f"{path}: title must be a non-empty string")
    if len(title) > 80:
        raise TaskError(f"{path}: title must be at most 80 characters (got {len(title)})")

    stage = frontmatter["stage"]
    if not isinstance(stage, str) or not STAGE_RE.match(stage):
        raise TaskError(
            f"{path}: stage must be a non-empty label like stage-01-foundation"
        )

    depends_on = frontmatter["depends_on"]
    if not isinstance(depends_on, list) or not all(isinstance(d, str) for d in depends_on):
        raise TaskError(f"{path}: depends_on must be a list of task ids")
    for dependency in depends_on:
        if not ID_RE.match(dependency):
            raise TaskError(f"{path}: depends_on entry {dependency!r} is not a valid id")
    if task_id in depends_on:
        raise TaskError(f"{path}: task cannot depend on itself")

    allowed_paths = frontmatter["allowed_paths"]
    if not isinstance(allowed_paths, list) or not allowed_paths:
        raise TaskError(f"{path}: allowed_paths is mandatory and must be a non-empty list")
    for pattern in allowed_paths:
        if not isinstance(pattern, str):
            raise TaskError(f"{path}: allowed_paths entries must be strings")
        _validate_glob(pattern, path)

    verify_raw = frontmatter["verify"]
    if not isinstance(verify_raw, list) or not verify_raw:
        raise TaskError(f"{path}: verify must contain at least one command")
    verify: list[VerifyCommand] = []
    for index, entry in enumerate(verify_raw, 1):
        if not isinstance(entry, dict):
            raise TaskError(f"{path}: verify[{index}] must be a mapping with cmd/expect_exit")
        unknown_verify = sorted(set(entry) - KNOWN_VERIFY_FIELDS)
        if unknown_verify:
            raise TaskError(
                f"{path}: verify[{index}] has unknown field(s): {', '.join(unknown_verify)}"
            )
        cmd = entry.get("cmd")
        if not isinstance(cmd, str) or not cmd.strip():
            raise TaskError(f"{path}: verify[{index}].cmd must be a non-empty string")
        expect_exit = entry.get("expect_exit", 0)
        if isinstance(expect_exit, bool) or not isinstance(expect_exit, int):
            raise TaskError(f"{path}: verify[{index}].expect_exit must be an integer")
        level = entry.get("level")
        if level is not None and (isinstance(level, bool) or not isinstance(level, int)):
            raise TaskError(f"{path}: verify[{index}].level must be an integer 0-4")
        if level is not None and not 0 <= level <= 4:
            raise TaskError(f"{path}: verify[{index}].level must be between 0 and 4")
        label = entry.get("label")
        if label is not None and not isinstance(label, str):
            raise TaskError(f"{path}: verify[{index}].label must be a string")
        verify.append(
            VerifyCommand(cmd=cmd.strip(), expect_exit=expect_exit, level=level, label=label)
        )

    body_clean = body.strip()
    if not body_clean:
        raise TaskError(f"{path}: task body is empty (the instruction is required)")
    if "## Context" not in body and "## Requirements" not in body:
        raise TaskError(
            f"{path}: task body must contain a '## Context' or '## Requirements' section"
        )

    max_attempts = frontmatter.get("max_attempts")
    if max_attempts is not None and (
        isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1
    ):
        raise TaskError(f"{path}: max_attempts must be an integer >= 1")
    timeout_seconds = frontmatter.get("timeout_seconds")
    if timeout_seconds is not None and (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or timeout_seconds < 1
    ):
        raise TaskError(f"{path}: timeout_seconds must be an integer >= 1")
    max_tokens = frontmatter.get("max_tokens")
    if max_tokens is not None and (
        isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1
    ):
        raise TaskError(f"{path}: max_tokens must be an integer >= 1")
    human_review = frontmatter.get("human_review", False)
    if not isinstance(human_review, bool):
        raise TaskError(f"{path}: human_review must be true or false")

    verify_hash = "sha256:" + hashlib.sha256(
        json.dumps([v.as_dict() for v in verify], sort_keys=True).encode("utf-8")
    ).hexdigest()

    return Task(
        id=task_id,
        title=title,
        stage=stage,
        depends_on=list(depends_on),
        allowed_paths=list(allowed_paths),
        verify=verify,
        body=body_clean,
        path=path,
        spec_hash=spec_hash,
        verify_hash=verify_hash,
        max_attempts=max_attempts,
        timeout_seconds=timeout_seconds,
        max_tokens=max_tokens,
        human_review=human_review,
        frontmatter=frontmatter,
    )


def load_tasks(team_dir: Path) -> TaskSet:
    tasks_dir = team_dir / "tasks"
    if not tasks_dir.is_dir():
        raise TaskError(f"{tasks_dir}: tasks directory not found")
    paths = sorted(tasks_dir.rglob("*.md"))
    if not paths:
        raise TaskError(f"{tasks_dir}: no task files found")

    tasks: dict[str, Task] = {}
    for path in paths:
        task = parse_task(path)
        if task.id in tasks:
            raise TaskError(
                f"duplicate task id {task.id}: {tasks[task.id].path} and {path}"
            )
        tasks[task.id] = task

    for task in tasks.values():
        for dependency in task.depends_on:
            if dependency not in tasks:
                raise TaskError(
                    f"{task.path}: depends_on references unknown task {dependency!r}"
                )

    order = _topological_order(tasks)
    return TaskSet(tasks=tasks, order=order)


def _topological_order(tasks: dict[str, Task]) -> list[str]:
    """Deterministic topological order: dependencies first, then global id."""
    remaining = set(tasks)
    placed: set[str] = set()
    order: list[str] = []
    while remaining:
        ready = sorted(
            task_id
            for task_id in remaining
            if all(dep in placed for dep in tasks[task_id].depends_on)
        )
        if not ready:
            cycle = ", ".join(sorted(remaining))
            raise TaskError(f"dependency cycle detected among: {cycle}")
        for task_id in ready:
            order.append(task_id)
            placed.add(task_id)
        remaining -= set(ready)
    return order


def _split_frontmatter(text: str, path: Path) -> tuple[Any, str]:
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise TaskError(f"{path}: task must start with YAML frontmatter delimited by ---")
    closing = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            closing = index
            break
    if closing is None:
        raise TaskError(f"{path}: frontmatter is not closed with ---")
    frontmatter_text = "".join(lines[1:closing])
    body = "".join(lines[closing + 1 :])
    try:
        frontmatter = miniyaml.load(frontmatter_text)
    except miniyaml.MiniYamlError as exc:
        raise TaskError(f"{path}: invalid frontmatter: {exc}") from exc
    return frontmatter, body


def _validate_glob(pattern: str, path: Path) -> None:
    if not pattern.strip():
        raise TaskError(f"{path}: allowed_paths contains an empty pattern")
    if pattern.startswith("/") or pattern.startswith("./") or "\\" in pattern:
        raise TaskError(
            f"{path}: allowed_paths pattern {pattern!r} must be a relative POSIX glob"
        )
    segments = pattern.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise TaskError(
            f"{path}: allowed_paths pattern {pattern!r} contains an empty or '..' segment"
        )
    depth = 0
    for char in pattern:
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth < 0:
                break
    if depth != 0:
        raise TaskError(f"{path}: allowed_paths pattern {pattern!r} has an unclosed '['")


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    out: list[str] = ["^"]
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "*":
            if i + 1 < len(pattern) and pattern[i + 1] == "*":
                i += 2
                if i < len(pattern) and pattern[i] == "/":
                    out.append("(?:.*/)?")
                    i += 1
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
            i += 1
            continue
        if char == "?":
            out.append("[^/]")
            i += 1
            continue
        if char == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                out.append(re.escape(char))
                i += 1
                continue
            body = pattern[i + 1 : end]
            if body.startswith("!"):
                body = "^" + body[1:]
            out.append("[" + body + "]")
            i = end + 1
            continue
        out.append(re.escape(char))
        i += 1
    out.append("$")
    return re.compile("".join(out))


def path_allowed(path: str, patterns: Iterable[str]) -> bool:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return any(glob_to_regex(pattern).match(normalized) for pattern in patterns)


def infer_level(cmd: str) -> int:
    lower = cmd.lower()
    if re.search(r"\b(build|compile|typecheck|tsc|go build|cargo build|make)\b", lower):
        return 0
    if re.search(r"\b(lint|fmt|vet|prettier|eslint|ruff|flake8|black --check)\b", lower):
        return 0
    if re.search(r"^\s*test\s+-[fde]\s", cmd) or lower.startswith("test -"):
        return 3
    if re.search(r"\b(test|pytest|unittest|jest|vitest|rspec)\b", lower):
        return 1
    return 3


def reason_for_level(level: int, cmd: str) -> str:
    lower = cmd.lower()
    if level == 0:
        if re.search(r"\b(lint|fmt|vet|prettier|eslint|ruff|flake8)\b", lower):
            return "LINT_FAIL"
        return "BUILD_FAIL"
    if level in (1, 2):
        return "TEST_FAIL"
    if level == 4:
        return "REGRESSION_FAIL"
    return "ACCEPTANCE_FAIL"


def hash_file(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
