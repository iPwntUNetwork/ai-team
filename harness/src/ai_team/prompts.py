"""Prompt assembly. Stable prefixes first, deterministic ordering, no history."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .config import Config
from .taskstore import Task

USER_PROMPT_MARKER = "<!-- USER_PROMPT -->"
PER_FILE_CHARS = 24_000
MAX_TOTAL_FILE_CHARS = 140_000
MAX_HISTORY_CHARS = 8_000
MAX_DIFF_CHARS = 250_000


class PromptTooLarge(ValueError):
    pass


def load_template(config: Config, name: str) -> str:
    path = config.prompts_dir / name
    if not path.is_file():
        raise FileNotFoundError(f"prompt template not found: {path}")
    return path.read_text(encoding="utf-8")


def render(template: str, values: dict[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in values:
            return match.group(0)
        return values[key]

    return re.sub(r"\{\{([A-Z_]+)\}\}", replace, template)


def full_prompt(system: str, user: str) -> str:
    return (
        "# System prompt\n\n"
        + system.strip()
        + "\n\n"
        + USER_PROMPT_MARKER
        + "\n\n# User prompt\n\n"
        + user.strip()
        + "\n"
    )


def parse_full_prompt(text: str) -> tuple[str, str]:
    if USER_PROMPT_MARKER not in text:
        raise ValueError("assembled prompt is missing the user prompt marker")
    system_part, user_part = text.split(USER_PROMPT_MARKER, 1)
    system = system_part.split("# System prompt", 1)[-1].strip()
    user = user_part.split("# User prompt", 1)[-1].strip()
    return system, user


def read_agents_md(team_dir: Path) -> str:
    path = team_dir / "AGENTS.md"
    if not path.is_file():
        raise FileNotFoundError(
            f"{path} is missing. Project rules are mandatory; run `harness init`."
        )
    return path.read_text(encoding="utf-8")


def build_worker_prompt(
    config: Config,
    task: Task,
    team_dir: Path,
    workspace: Path,
    state: dict[str, Any] | None,
    attempt: int | None = None,
) -> tuple[str, str]:
    system_template = load_template(config, "worker.system.md")
    task_template = load_template(config, "worker.task.md")
    agents = read_agents_md(team_dir)
    task_file = task.path.read_text(encoding="utf-8")
    files = collect_relevant_files(task, workspace)
    history = compressed_failure_history(team_dir, task, state)

    system = render(system_template, {"AGENTS_MD": agents, "TASK_ID": task.id})
    user = render(
        task_template,
        {
            "TASK_ID": task.id,
            "ATTEMPT": str(attempt or 1),
            "TASK_FILE": task_file,
            "RELEVANT_FILES": files,
            "FAILURE_HISTORY": history,
        },
    )
    return system, user


def build_judge_prompt(
    config: Config,
    task: Task,
    diff_text: str,
    verify_log: str,
    file_list: str,
    base_hashes: str,
    attempt: int | None = None,
) -> tuple[str, str]:
    system_template = load_template(config, "judge.system.md")
    task_template = load_template(config, "judge.task.md")
    task_file = task.path.read_text(encoding="utf-8")
    if len(diff_text) > MAX_DIFF_CHARS:
        raise PromptTooLarge(
            f"diff is {len(diff_text)} chars (limit {MAX_DIFF_CHARS}); "
            "the change is too large to judge safely"
        )
    system = render(system_template, {"TASK_ID": task.id})
    user = render(
        task_template,
        {
            "TASK_ID": task.id,
            "ATTEMPT": str(attempt or 1),
            "TASK_FILE": task_file,
            "DIFF": diff_text or "(empty diff)",
            "VERIFY_LOG": verify_log or "(no verification output)",
            "FILE_LIST": file_list or "(no files changed)",
            "BASE_HASHES": base_hashes or "(none)",
        },
    )
    return system, user


def collect_relevant_files(task: Task, workspace: Path) -> str:
    import glob as glob_module

    candidates: set[str] = set()
    for pattern in task.allowed_paths:
        try:
            for match in glob_module.glob(str(workspace / pattern), recursive=True):
                path = Path(match)
                if path.is_file():
                    candidates.add(str(path.relative_to(workspace)))
        except (OSError, ValueError):
            continue

    for token in re.findall(r"[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+", task.body):
        token = token.strip("`'\"(),:;")
        candidate = workspace / token
        if candidate.is_file():
            candidates.add(token)
    for token in re.findall(
        r"\b[A-Za-z0-9_\-]+\.(?:py|go|ts|tsx|js|jsx|rs|java|rb|cs|c|cc|cpp|h|hpp|md|toml|yaml|yml|json|sh|sql)\b",
        task.body,
    ):
        candidate = workspace / token
        if candidate.is_file():
            candidates.add(token)

    chunks: list[str] = []
    total = 0
    for relative in sorted(candidates):
        path = workspace / relative
        if any(part in {".git", "node_modules", ".venv", "venv", "__pycache__"} for part in path.parts):
            continue
        try:
            if path.stat().st_size > 400_000:
                continue
            data = path.read_bytes()
            if b"\x00" in data[:2048]:
                continue
            text = data.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if len(text) > PER_FILE_CHARS:
            text = text[:PER_FILE_CHARS] + f"\n… (truncated at {PER_FILE_CHARS} chars)"
        block = f"### {relative}\n```{_language(relative)}\n{text.rstrip()}\n```\n"
        if total + len(block) > MAX_TOTAL_FILE_CHARS:
            chunks.append(
                f"### (remaining files omitted)\n"
                f"Prompt file budget reached at {MAX_TOTAL_FILE_CHARS} characters; "
                f"{len(candidates) - len(chunks)} files omitted.\n"
            )
            break
        chunks.append(block)
        total += len(block)
    return "\n".join(chunks).strip() or "(no existing files under allowed_paths)"


def compressed_failure_history(
    team_dir: Path, task: Task, state: dict[str, Any] | None
) -> str:
    if not state:
        return "(no previous attempts)"
    history = state.get("history") or []
    if not history:
        return "(no previous attempts)"
    lines: list[str] = []
    for entry in history[-3:]:
        attempt = entry.get("attempt", "?")
        reason = entry.get("reason_code") or entry.get("verdict") or "unknown"
        failure = entry.get("failure") or "(no failure detail recorded)"
        fix = entry.get("fix_required") or "(no fix guidance recorded)"
        lines.append(
            f"- Attempt {attempt}: {reason}\n"
            f"  Failure: {_one_line(failure)}\n"
            f"  Fix required: {_one_line(fix)}"
        )
    last_attempt = history[-1].get("attempt")
    if isinstance(last_attempt, int):
        diff_path = team_dir / "runs" / task.id / f"attempt-{last_attempt}" / "diff.patch"
        if diff_path.is_file():
            diff = diff_path.read_text(encoding="utf-8", errors="replace")
            if len(diff) > 4_000:
                diff = diff[:4_000] + "\n… (diff truncated)"
            lines.append(f"\nLast attempt diff:\n```diff\n{diff.rstrip()}\n```")
    text = "\n".join(lines)
    if len(text) > MAX_HISTORY_CHARS:
        text = text[:MAX_HISTORY_CHARS] + "\n… (history truncated)"
    return text


def _one_line(text: str) -> str:
    return " ".join(str(text).split())[:500]


def _language(path: str) -> str:
    suffix = Path(path).suffix.lower()
    return {
        ".py": "python",
        ".go": "go",
        ".ts": "typescript",
        ".tsx": "tsx",
        ".js": "javascript",
        ".jsx": "jsx",
        ".rs": "rust",
        ".java": "java",
        ".rb": "ruby",
        ".cs": "csharp",
        ".c": "c",
        ".cc": "cpp",
        ".cpp": "cpp",
        ".h": "c",
        ".hpp": "cpp",
        ".md": "markdown",
        ".toml": "toml",
        ".yaml": "yaml",
        ".yml": "yaml",
        ".json": "json",
        ".sh": "bash",
        ".sql": "sql",
    }.get(suffix, "")


def approximate_tokens(text: str) -> int:
    return max(1, len(text) // 4)
