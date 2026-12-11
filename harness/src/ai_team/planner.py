"""Interactive Planner: turn a conversation into validated task specs.

The Planner is an authoring helper, not part of the execution control plane.
It talks to the user, then renders a structured build guide into the same
Markdown + YAML task format the harness already executes. Everything it writes
is validated by the ordinary task parser before it reaches disk.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from .config import Config
from .llm import LLMError, make_client
from .prompts import load_template, render
from .taskstore import TaskError, load_tasks

STAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL)
SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    "target",
    "dist",
    "build",
}
MAX_TREE_ENTRIES = 300


class PlannerError(ValueError):
    """The Planner's output or target directory is not usable."""


@dataclass
class PreparedGuide:
    project: str
    summary: str
    tasks: list[dict[str, Any]]
    documents: dict[str, str]
    stages: list[str]

    @property
    def count(self) -> int:
        return len(self.tasks)


# --------------------------------------------------------------- rendering


def normalize_task_id(value: Any) -> str:
    if not isinstance(value, str):
        raise PlannerError(f"task id must be a string, got {value!r}")
    text = value.strip()
    match = re.fullmatch(r"[pP]?0*(\d+)", text)
    if not match:
        raise PlannerError(
            f"task id {value!r} is invalid; use global zero-padded ids like p001"
        )
    number = int(match.group(1))
    if number < 1:
        raise PlannerError(
            f"task id {value!r} is invalid; task ids start at p001"
        )
    return f"p{number:03d}"


def _normalize_dep(value: str, id_map: dict[str, str]) -> str:
    return id_map.get(value.strip(), normalize_task_id(value))


def render_task_markdown(task: dict[str, Any]) -> str:
    """Render one normalized task mapping as a harness task file."""
    lines = [
        "---",
        f"id: {_yaml(task['id'])}",
        f"title: {_yaml(task['title'])}",
        f"stage: {_yaml(task['stage'])}",
        f"depends_on: [{', '.join(_yaml(dep) for dep in task['depends_on'])}]",
        "allowed_paths:",
    ]
    for pattern in task["allowed_paths"]:
        lines.append(f"  - {_yaml(pattern)}")
    lines.append("verify:")
    for verify in task["verify"]:
        lines.append(f"  - cmd: {_yaml(verify['cmd'])}")
        lines.append(f"    expect_exit: {verify.get('expect_exit', 0)}")
        if verify.get("level") is not None:
            lines.append(f"    level: {verify['level']}")
        if verify.get("label") is not None:
            lines.append(f"    label: {_yaml(verify['label'])}")
    lines.append(f"max_attempts: {task['max_attempts']}")
    lines.append(f"timeout_seconds: {task['timeout_seconds']}")
    if task.get("max_tokens") is not None:
        lines.append(f"max_tokens: {task['max_tokens']}")
    lines.append(f"human_review: {'true' if task['human_review'] else 'false'}")
    lines.append("---")
    lines.append("")
    lines.append(task["body"].strip())
    lines.append("")
    return "\n".join(lines)


def prepare_guide(
    raw_guide: dict[str, Any],
    out_dir: Path,
    *,
    default_timeout: int = 900,
    default_max_attempts: int = 3,
    force: bool = False,
    include_existing: bool = True,
) -> PreparedGuide:
    """Normalize, render and validate a build guide without writing it."""
    if not isinstance(raw_guide, dict):
        raise PlannerError("build guide must be a JSON object")
    raw_tasks = raw_guide.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise PlannerError("build guide must contain a non-empty 'tasks' list")

    normalized: list[dict[str, Any]] = []
    id_map: dict[str, str] = {}
    seen: dict[str, int] = {}
    for index, raw in enumerate(raw_tasks, 1):
        if not isinstance(raw, dict):
            raise PlannerError(f"tasks[{index}] must be an object")
        task = _normalize_task(
            raw,
            index,
            id_map,
            seen,
            default_timeout=default_timeout,
            default_max_attempts=default_max_attempts,
        )
        normalized.append(task)

    for task in normalized:
        raw_deps = task.pop("_raw_depends_on")
        task["depends_on"] = [_normalize_dep(dep, id_map) for dep in raw_deps]

    documents: dict[str, str] = {}
    stages: list[str] = []
    for task in normalized:
        relative = f"{task['stage']}/{task['id']}.md"
        documents[relative] = render_task_markdown(task)
        if task["stage"] not in stages:
            stages.append(task["stage"])

    conflicts = [
        relative
        for relative in sorted(documents)
        if (out_dir / relative).exists()
    ]
    if conflicts and not force:
        shown = ", ".join(conflicts)
        raise PlannerError(
            f"refusing to overwrite existing task file(s): {shown}; "
            "use --force or --out"
        )

    _validate_documents(documents, out_dir, include_existing=include_existing)

    return PreparedGuide(
        project=str(raw_guide.get("project", "") or "").strip(),
        summary=str(raw_guide.get("summary", "") or "").strip(),
        tasks=normalized,
        documents=documents,
        stages=stages,
    )


def write_guide(
    out_dir: Path, prepared: PreparedGuide, *, force: bool = False
) -> list[str]:
    conflicts = [
        relative
        for relative in sorted(prepared.documents)
        if (out_dir / relative).exists()
    ]
    if conflicts and not force:
        raise PlannerError(
            "refusing to overwrite existing task file(s): " + ", ".join(conflicts)
        )
    written: list[str] = []
    for relative in sorted(prepared.documents):
        path = out_dir / relative
        _atomic_write_text(path, prepared.documents[relative])
        written.append(relative)
    return written


def _normalize_task(
    raw: dict[str, Any],
    index: int,
    id_map: dict[str, str],
    seen: dict[str, int],
    *,
    default_timeout: int,
    default_max_attempts: int,
) -> dict[str, Any]:
    raw_id = raw.get("id")
    task_id = normalize_task_id(raw_id)
    if task_id in seen:
        raise PlannerError(
            f"duplicate task id {task_id} (tasks {seen[task_id]} and {index})"
        )
    seen[task_id] = index
    if isinstance(raw_id, str):
        id_map[raw_id.strip()] = task_id

    title = raw.get("title")
    if not isinstance(title, str) or not title.strip():
        raise PlannerError(f"{task_id}: title must be a non-empty string")
    title = title.strip()
    if len(title) > 80:
        raise PlannerError(f"{task_id}: title must be at most 80 characters")

    stage = raw.get("stage")
    if not isinstance(stage, str) or not STAGE_RE.match(stage.strip()):
        raise PlannerError(
            f"{task_id}: stage must be a label like stage-01-foundation"
        )
    stage = stage.strip()

    allowed_paths = _string_list(raw.get("allowed_paths"), "allowed_paths", task_id)
    if not allowed_paths:
        raise PlannerError(f"{task_id}: allowed_paths is mandatory")

    verify = _normalize_verify(raw.get("verify"), task_id)
    body = _render_body(raw, task_id, title)

    max_attempts = raw.get("max_attempts", default_max_attempts)
    timeout_seconds = raw.get("timeout_seconds", default_timeout)
    max_tokens = raw.get("max_tokens")
    human_review = raw.get("human_review", False)
    if not isinstance(human_review, bool):
        raise PlannerError(f"{task_id}: human_review must be true or false")

    return {
        "id": task_id,
        "title": title,
        "stage": stage,
        "depends_on": [],  # filled after all ids are normalized
        "allowed_paths": allowed_paths,
        "verify": verify,
        "body": body,
        "max_attempts": max_attempts,
        "timeout_seconds": timeout_seconds,
        "max_tokens": max_tokens,
        "human_review": human_review,
        "_raw_depends_on": _string_list(
            raw.get("depends_on"), "depends_on", task_id
        ),
    }


def _normalize_verify(value: Any, task_id: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise PlannerError(f"{task_id}: verify must contain at least one command")
    result: list[dict[str, Any]] = []
    for index, entry in enumerate(value, 1):
        if isinstance(entry, str):
            entry = {"cmd": entry}
        if not isinstance(entry, dict):
            raise PlannerError(f"{task_id}: verify[{index}] must be an object")
        cmd = entry.get("cmd")
        if not isinstance(cmd, str) or not cmd.strip():
            raise PlannerError(f"{task_id}: verify[{index}].cmd must be non-empty")
        normalized: dict[str, Any] = {
            "cmd": cmd.strip(),
            "expect_exit": entry.get("expect_exit", 0),
        }
        if entry.get("level") is not None:
            normalized["level"] = entry["level"]
        if entry.get("label") is not None:
            normalized["label"] = entry["label"]
        result.append(normalized)
    return result


def _render_body(raw: dict[str, Any], task_id: str, title: str) -> str:
    explicit = raw.get("body")
    if explicit is not None:
        if not isinstance(explicit, str) or not explicit.strip():
            raise PlannerError(f"{task_id}: body must be a non-empty string")
        return explicit.strip()

    context = raw.get("context")
    if not isinstance(context, str) or not context.strip():
        raise PlannerError(f"{task_id}: context must describe the current state")
    requirements = _string_list(raw.get("requirements"), "requirements", task_id)
    if not requirements:
        raise PlannerError(f"{task_id}: requirements must contain at least one item")
    criteria = _string_list(
        raw.get("acceptance_criteria"), "acceptance_criteria", task_id
    )
    if not criteria:
        raise PlannerError(
            f"{task_id}: acceptance_criteria must contain at least one item"
        )
    out_of_scope = _string_list(raw.get("out_of_scope"), "out_of_scope", task_id)

    lines = [f"# Task: {title}", "", "## Context", "", context.strip(), ""]
    lines.extend(["## Requirements", ""])
    lines.extend(f"- {item}" for item in requirements)
    lines.extend(["", "## Acceptance criteria", ""])
    lines.extend(f"- {item}" for item in criteria)
    if out_of_scope:
        lines.extend(["", "## Out of scope", ""])
        lines.extend(f"- {item}" for item in out_of_scope)
    return "\n".join(lines).rstrip()


def _string_list(value: Any, field: str, task_id: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = value.splitlines() or [value]
    if not isinstance(value, list):
        raise PlannerError(f"{task_id}: {field} must be a list of strings")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise PlannerError(f"{task_id}: {field} contains an empty or non-string item")
        result.append(item.strip())
    return result


def _validate_documents(
    documents: dict[str, str], out_dir: Path, *, include_existing: bool
) -> None:
    temp_root = Path(tempfile.mkdtemp(prefix="ai-team-guide-"))
    try:
        tasks_root = temp_root / "tasks"
        tasks_root.mkdir(parents=True)
        if include_existing and out_dir.is_dir():
            for path in sorted(out_dir.rglob("*.md")):
                relative = path.relative_to(out_dir)
                destination = tasks_root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(path.read_bytes())
        for relative, content in documents.items():
            path = tasks_root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        try:
            load_tasks(temp_root)
        except TaskError as exc:
            message = (
                str(exc)
                .replace(str(temp_root / "tasks"), str(out_dir))
                .replace(str(temp_root), str(out_dir.parent))
            )
            raise PlannerError(message) from exc
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


# ----------------------------------------------------------------- prompt


def build_planner_system(config: Config) -> str:
    template = load_template(config, "planner.system.md")
    team_dir = config.run.team_dir
    agents_path = team_dir / "AGENTS.md"
    agents = (
        agents_path.read_text(encoding="utf-8").strip()
        if agents_path.is_file()
        else "(AGENTS.md is missing; run `harness init` before authoring tasks.)"
    )
    return render(
        template,
        {
            "PROJECT_ROOT": str(config.root),
            "TEAM_DIR": str(team_dir),
            "WORKSPACE_TREE": _workspace_tree(config.run.workspace),
            "AGENTS_MD": agents,
            "EXISTING_TASKS": _existing_tasks(team_dir),
        },
    )


def _workspace_tree(workspace: Path) -> str:
    if not workspace.is_dir():
        return f"(workspace not found at {workspace})"
    entries: list[str] = []
    for path in sorted(workspace.rglob("*")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.is_file():
            entries.append(str(path.relative_to(workspace)))
        if len(entries) >= MAX_TREE_ENTRIES:
            entries.append(f"… (truncated at {MAX_TREE_ENTRIES} files)")
            break
    return "\n".join(entries) if entries else "(workspace is empty)"


def _existing_tasks(team_dir: Path) -> str:
    try:
        taskset = load_tasks(team_dir)
    except TaskError as exc:
        if not (team_dir / "tasks").is_dir():
            return "(none)"
        return f"(existing task files could not be parsed: {exc})"
    if not len(taskset):
        return "(none)"
    lines = []
    for task in taskset:
        deps = ", ".join(task.depends_on) or "—"
        lines.append(
            f"{task.id} — {task.title} (stage {task.stage}, depends_on: {deps})"
        )
    return "\n".join(lines)


def extract_guide(text: str) -> dict[str, Any] | None:
    """Find a build-guide JSON object in a model response."""
    candidates = [match.group(1) for match in JSON_FENCE_RE.finditer(text)]
    candidates.append(text)
    for candidate in reversed(candidates):
        candidate = candidate.strip()
        if not candidate:
            continue
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        guide = _coerce_guide(payload)
        if guide is not None:
            return guide
    return None


def _coerce_guide(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("tasks"), list) and payload["tasks"]:
        return payload
    for key in ("build_guide", "guide", "plan"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            found = _coerce_guide(nested)
            if found is not None:
                return found
    return None


# ------------------------------------------------------------- chat loop


def run_authoring(
    config: Config,
    *,
    out_dir: Path | None = None,
    force: bool = False,
    assume_yes: bool = False,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout

    def write(text: str = "") -> None:
        print(text, file=stdout)
        stdout.flush()

    team_dir = config.run.team_dir
    if not team_dir.is_dir():
        raise PlannerError(
            f"{team_dir} does not exist; run `harness init` before authoring tasks"
        )
    tasks_dir = team_dir / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    target = (out_dir or tasks_dir).expanduser()
    if not target.is_absolute():
        target = config.root / target
    target = target.resolve()
    if target.exists() and not target.is_dir():
        raise PlannerError(f"{target} is not a directory")

    config.validate_roles(("planner",))
    client = make_client(config, "planner")
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": build_planner_system(config)}
    ]
    pending: PreparedGuide | None = None

    write("Planner ready. Describe what you want to build.")
    write("Commands: /generate, /save, /show, /help, /quit")
    write("")

    while True:
        line = _read_line(stdin, stdout, "You: ")
        if line is None:
            write("")
            if pending is not None:
                write("Guide not saved. Run `harness author` again to resume.")
            break
        line = line.strip()
        if not line:
            continue

        if line in ("/quit", "/exit"):
            if pending is not None:
                write("Guide not saved.")
            break
        if line == "/help":
            write(
                "Describe the project in your own words. The Planner asks questions.\n"
                "  /generate  ask for the complete build guide now (/done also works)\n"
                "  /save      write the last validated guide\n"
                "  /show      print the last validated guide summary\n"
                "  /quit      exit without writing"
            )
            continue
        if line == "/show":
            if pending is None:
                write("No validated guide yet. Use /generate when you are ready.")
            else:
                _print_summary(pending, target, write)
            continue
        if line == "/save":
            if pending is None:
                write("No validated guide yet. Use /generate first.")
                continue
            if _save(pending, target, force, write):
                break
            continue

        forced = line in ("/generate", "/done", "/plan")
        if forced:
            messages.append(
                {
                    "role": "user",
                    "content": load_template(config, "planner.finalize.md"),
                }
            )
            write("Drafting the build guide…")
        else:
            messages.append({"role": "user", "content": line})

        if forced:
            prepared = _request_guide(
                client, messages, config, target, force=force, write=write
            )
            if prepared is None:
                write("The Planner did not produce a valid guide. Keep chatting and try again.")
                continue
            pending = prepared
        else:
            response = _complete(client, messages, write)
            if response is None:
                continue
            text = (response.content or "").strip()
            messages.append({"role": "assistant", "content": text})
            raw = extract_guide(text)
            if raw is None:
                write(text or "(the Planner returned an empty response)")
                continue
            try:
                prepared = prepare_guide(
                    raw,
                    target,
                    default_timeout=config.run.task_timeout_seconds,
                    default_max_attempts=config.run.max_attempts_default,
                    force=force,
                )
            except PlannerError as exc:
                write(f"Guide rejected: {exc}")
                write("Continue the conversation or use /generate to retry.")
                continue
            pending = prepared

        _print_summary(pending, target, write)
        if assume_yes:
            if _save(pending, target, force, write):
                break
        else:
            answer = _read_line(stdin, stdout, f"Write these tasks to {target}? [y/N] ")
            if answer is None:
                write("")
                write("Guide not saved. Use /save to write it later.")
                break
            if answer.strip().lower() in ("y", "yes"):
                if _save(pending, target, force, write):
                    break
            else:
                write("Not written. Use /save to write this guide, or /generate to revise it.")

    return 0


def _request_guide(
    client: Any,
    messages: list[dict[str, Any]],
    config: Config,
    target: Path,
    *,
    force: bool,
    write,
) -> PreparedGuide | None:
    errors = ""
    for attempt in range(2):
        response = _complete(client, messages, write)
        if response is None:
            return None
        text = (response.content or "").strip()
        messages.append({"role": "assistant", "content": text})
        raw = extract_guide(text)
        if raw is None:
            if attempt == 0:
                if text:
                    write(text)
                errors = "the response did not contain a fenced JSON build guide"
            else:
                if text:
                    write(text)
                return None
        else:
            try:
                return prepare_guide(
                    raw,
                    target,
                    default_timeout=config.run.task_timeout_seconds,
                    default_max_attempts=config.run.max_attempts_default,
                    force=force,
                )
            except PlannerError as exc:
                errors = str(exc)
                write(f"Guide rejected: {errors}")
        if attempt == 0:
            messages.append(
                {
                    "role": "user",
                    "content": render(
                        load_template(config, "planner.repair.md"),
                        {"ERRORS": errors},
                    ),
                }
            )
    return None


def _complete(client: Any, messages: list[dict[str, Any]], write) -> Any:
    try:
        return client.complete(messages)
    except LLMError as exc:
        write(f"planner error: {exc}")
        return None


def _print_summary(prepared: PreparedGuide, target: Path, write) -> None:
    write("")
    if prepared.project:
        write(f"Project: {prepared.project}")
    write(
        f"Build guide: {prepared.count} task(s) in {len(prepared.stages)} stage(s)"
    )
    for task in prepared.tasks:
        deps = ", ".join(task["depends_on"]) or "—"
        write(
            f"  {task['id']}  {task['stage']}  deps: {deps}  "
            f"{task['title']}"
        )
    write(f"Target: {target}")
    write("")


def _save(
    prepared: PreparedGuide, target: Path, force: bool, write
) -> bool:
    try:
        written = write_guide(target, prepared, force=force)
    except PlannerError as exc:
        write(f"Cannot write tasks: {exc}")
        return False
    for relative in written:
        write(f"wrote {target / relative}")
    write("")
    write("Next: ./harness/bin/harness lint && ./harness/bin/harness plan")
    return True


def _read_line(stdin: TextIO, stdout: TextIO, prompt: str) -> str | None:
    stdout.write(prompt)
    stdout.flush()
    line = stdin.readline()
    if line == "":
        return None
    return line


def _yaml(value: str) -> str:
    # JSON string literals are valid double-quoted YAML for our parser
    # (miniyaml uses ast.literal_eval for quoted scalars).
    return json.dumps(value, ensure_ascii=False)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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
    finally:
        if tmp_path.exists():
            tmp_path.unlink()
