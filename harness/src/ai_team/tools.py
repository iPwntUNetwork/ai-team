"""Workspace-jailed tools available to the Worker agent."""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from pathlib import Path
from typing import Any

MAX_READ_LINES = 4000
MAX_OUTPUT = 60_000
SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache", "target", "dist", "build"}


class ToolError(RuntimeError):
    pass


class WorkspaceTools:
    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve()

    def _resolve(self, path: str) -> Path:
        if not path or path.strip() == "":
            raise ToolError("path is required")
        candidate = Path(path)
        if candidate.is_absolute():
            resolved = candidate.resolve()
        else:
            resolved = (self.workspace / candidate).resolve()
        try:
            resolved.relative_to(self.workspace)
        except ValueError as exc:
            raise ToolError(f"path escapes the workspace: {path}") from exc
        return resolved

    def _relative(self, path: Path) -> str:
        return str(path.relative_to(self.workspace))

    def read(self, path: str, offset: int = 1, limit: int = MAX_READ_LINES) -> str:
        target = self._resolve(path)
        if not target.is_file():
            raise ToolError(f"not a file: {path}")
        try:
            text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ToolError(f"binary or non-UTF-8 file: {path}") from exc
        lines = text.splitlines()
        start = max(0, int(offset) - 1)
        end = min(len(lines), start + max(1, int(limit)))
        numbered = "\n".join(
            f"{index + 1}: {lines[index]}" for index in range(start, end)
        )
        if end < len(lines):
            numbered += f"\n… ({len(lines) - end} more lines)"
        return numbered

    def write(self, path: str, content: str) -> str:
        target = self._resolve(path)
        if target.is_dir():
            raise ToolError(f"is a directory: {path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"wrote {len(content)} bytes to {self._relative(target)}"

    def edit(self, path: str, old: str, new: str, replace_all: bool = False) -> str:
        target = self._resolve(path)
        if not target.is_file():
            raise ToolError(f"not a file: {path}")
        text = target.read_text(encoding="utf-8")
        count = text.count(old)
        if count == 0:
            raise ToolError(f"old text not found in {path}")
        if count > 1 and not replace_all:
            raise ToolError(
                f"old text occurs {count} times in {path}; provide more context or set replace_all"
            )
        updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
        target.write_text(updated, encoding="utf-8")
        return f"edited {self._relative(target)} ({count if replace_all else 1} replacement(s))"

    def bash(self, cmd: str, timeout: int = 120) -> dict[str, Any]:
        if not cmd.strip():
            raise ToolError("cmd is required")
        timeout = max(1, min(int(timeout), 600))
        env = dict(os.environ)
        env["HARNESS_WORKSPACE"] = str(self.workspace)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            completed = subprocess.run(
                cmd,
                shell=True,
                cwd=str(self.workspace),
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
                executable="/bin/bash",
            )
        except subprocess.TimeoutExpired as exc:
            output = _as_text(exc.stdout) + _as_text(exc.stderr)
            return {
                "exit": -1,
                "timed_out": True,
                "output": _truncate(output + f"\n[harness] timed out after {timeout}s"),
            }
        output = (completed.stdout or "") + (completed.stderr or "")
        return {
            "exit": completed.returncode,
            "timed_out": False,
            "output": _truncate(output),
        }

    def grep(
        self, pattern: str, path: str = ".", include: str | None = None
    ) -> str:
        try:
            regex = re.compile(pattern)
        except re.error as exc:
            raise ToolError(f"invalid regular expression: {exc}") from exc
        root = self._resolve(path)
        matches: list[str] = []
        files = [root] if root.is_file() else _iter_files(root)
        for file_path in files:
            if include and not fnmatch.fnmatch(file_path.name, include):
                continue
            try:
                text = file_path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for line_number, line in enumerate(text.splitlines(), 1):
                if regex.search(line):
                    matches.append(f"{self._relative(file_path)}:{line_number}:{line}")
                    if len(matches) >= 200:
                        return "\n".join(matches) + "\n… (truncated at 200 matches)"
        return "\n".join(matches) if matches else "no matches"

    def glob(self, pattern: str) -> str:
        if not pattern or Path(pattern).is_absolute():
            raise ToolError("glob pattern must be relative")
        try:
            matches = sorted(
                self._relative(path)
                for path in self.workspace.glob(pattern)
                if path.is_file() and not _is_skipped(path)
            )
        except (ValueError, OSError) as exc:
            raise ToolError(f"invalid glob: {exc}") from exc
        if not matches:
            return "no matches"
        if len(matches) > 500:
            return "\n".join(matches[:500]) + f"\n… ({len(matches) - 500} more)"
        return "\n".join(matches)

    def dispatch(self, name: str, arguments: dict[str, Any]) -> str:
        try:
            if name == "read":
                return self.read(
                    str(arguments.get("path", "")),
                    int(arguments.get("offset", 1) or 1),
                    int(arguments.get("limit", MAX_READ_LINES) or MAX_READ_LINES),
                )
            if name == "write":
                return self.write(
                    str(arguments.get("path", "")), str(arguments.get("content", ""))
                )
            if name == "edit":
                return self.edit(
                    str(arguments.get("path", "")),
                    str(arguments.get("old", "")),
                    str(arguments.get("new", "")),
                    bool(arguments.get("replace_all", False)),
                )
            if name == "bash":
                result = self.bash(
                    str(arguments.get("cmd", "")),
                    int(arguments.get("timeout", 120) or 120),
                )
                return (
                    f"exit: {result['exit']}\n"
                    + (f"timed_out: true\n" if result.get("timed_out") else "")
                    + result["output"]
                )
            if name == "grep":
                return self.grep(
                    str(arguments.get("pattern", "")),
                    str(arguments.get("path", ".") or "."),
                    arguments.get("include"),
                )
            if name == "glob":
                return self.glob(str(arguments.get("pattern", "")))
        except ToolError as exc:
            return f"ERROR: {exc}"
        except (TypeError, ValueError) as exc:
            return f"ERROR: invalid arguments: {exc}"
        return f"ERROR: unknown tool {name!r}"


TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a UTF-8 text file from the workspace. Returns numbered lines.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Workspace-relative path"},
                    "offset": {"type": "integer", "default": 1},
                    "limit": {"type": "integer", "default": 2000},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write",
            "description": "Create or overwrite a file in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit",
            "description": "Replace exact text in an existing workspace file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old": {"type": "string"},
                    "new": {"type": "string"},
                    "replace_all": {"type": "boolean", "default": False},
                },
                "required": ["path", "old", "new"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run a shell command in the workspace root and return output.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cmd": {"type": "string"},
                    "timeout": {"type": "integer", "default": 120},
                },
                "required": ["cmd"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "Search file contents with a regular expression.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string", "default": "."},
                    "include": {"type": "string", "description": "Optional filename glob"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "glob",
            "description": "List workspace files matching a glob pattern.",
            "parameters": {
                "type": "object",
                "properties": {"pattern": {"type": "string"}},
                "required": ["pattern"],
            },
        },
    },
]


def _iter_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS]
        for filename in filenames:
            path = Path(dirpath) / filename
            if _is_skipped(path):
                continue
            yield path


def _is_skipped(path: Path) -> bool:
    return any(part in SKIP_DIRS for part in path.parts)


def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT:
        return text
    return text[:MAX_OUTPUT] + "\n… (output truncated)"


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value)
