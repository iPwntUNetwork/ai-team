"""Git operations for the target workspace. The control plane owns all writes."""

from __future__ import annotations

import hashlib
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path


class GitError(RuntimeError):
    pass


class DirtyWorkspace(GitError):
    pass


@dataclass
class ChangedFile:
    status: str
    path: str

    @property
    def added(self) -> bool:
        return self.status.startswith("A")

    @property
    def deleted(self) -> bool:
        return self.status.startswith("D")

    @property
    def modified(self) -> bool:
        return self.status.startswith("M")


class Git:
    def __init__(self, workspace: Path):
        self.workspace = workspace

    def _run(
        self,
        *args: str,
        check: bool = True,
        timeout: int = 300,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = ["git", "-C", str(self.workspace), *args]
        run_env = dict(os.environ)
        run_env.update(
            {
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_PAGER": "cat",
                "PAGER": "cat",
                "LC_ALL": "C",
            }
        )
        if env:
            run_env.update(env)
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=run_env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GitError(f"git {' '.join(args)} failed to run: {exc}") from exc
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise GitError(f"git {' '.join(args)} exited {result.returncode}: {detail}")
        return result

    def is_repo(self) -> bool:
        if not self.workspace.is_dir():
            return False
        result = self._run("rev-parse", "--is-inside-work-tree", check=False)
        return result.returncode == 0 and result.stdout.strip() == "true"

    def assert_repo(self) -> None:
        if not self.is_repo():
            raise GitError(f"{self.workspace} is not a git repository")

    def status_porcelain(self) -> str:
        return self._run("status", "--porcelain").stdout

    def assert_clean(self) -> None:
        dirty = self.status_porcelain()
        if dirty.strip():
            raise DirtyWorkspace(
                "workspace is not clean; refusing to start an attempt:\n" + dirty
            )

    def current_branch(self) -> str:
        result = self._run("rev-parse", "--abbrev-ref", "HEAD", check=False)
        return result.stdout.strip() if result.returncode == 0 else ""

    def rev_parse(self, ref: str) -> str:
        return self._run("rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip()

    def head(self) -> str:
        return self.rev_parse("HEAD")

    def has_ref(self, ref: str) -> bool:
        return self._run("rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0

    def checkout(self, ref: str) -> None:
        self._run("checkout", ref)

    def checkout_new_branch(self, branch: str, start: str) -> None:
        self._run("checkout", "-B", branch, start)

    def add_all(self) -> None:
        self._run("add", "-A")

    def has_staged_changes(self) -> bool:
        result = self._run("diff", "--cached", "--quiet", check=False)
        return result.returncode != 0

    def commit(self, message: str, allow_empty: bool = True) -> str:
        self._ensure_identity()
        args = ["commit", "-m", message]
        if allow_empty:
            args.append("--allow-empty")
        self._run(*args)
        return self.head()

    def _ensure_identity(self) -> None:
        if not self._run("config", "user.email", check=False).stdout.strip():
            self._run("config", "user.email", "harness@example.invalid")
        if not self._run("config", "user.name", check=False).stdout.strip():
            self._run("config", "user.name", "ai-team harness")

    def diff(self, base: str, head: str | None = None, paths: list[str] | None = None) -> str:
        args = ["diff", "--binary", base]
        if head:
            args.append(head)
        if paths:
            args.append("--")
            args.extend(paths)
        return self._run(*args).stdout

    def changed_files(self, base: str, head: str) -> list[ChangedFile]:
        output = self._run(
            "diff", "--no-renames", "--name-status", base, head
        ).stdout
        changed: list[ChangedFile] = []
        for line in output.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            changed.append(ChangedFile(status=parts[0], path=parts[1]))
        return changed

    def diff_name_status(self, base: str, head: str) -> str:
        return self._run("diff", "--no-renames", "--name-status", base, head).stdout

    def reset_hard(self, ref: str) -> None:
        self._run("reset", "--hard", ref)

    def clean(self) -> None:
        self._run("clean", "-fd")

    def restore_clean(self, ref: str) -> None:
        self.reset_hard(ref)
        self.clean()

    def merge_no_ff(self, branch: str, message: str) -> str:
        self._run("merge", "--no-ff", branch, "-m", message)
        return self.head()

    def tag(self, name: str, ref: str = "HEAD", force: bool = True) -> None:
        args = ["tag"]
        if force:
            args.append("-f")
        args.extend([name, ref])
        self._run(*args)

    def show_file(self, ref: str, path: str) -> bytes | None:
        result = self._run("show", f"{ref}:{path}", check=False)
        if result.returncode != 0:
            return None
        return result.stdout.encode("utf-8", errors="surrogateescape")

    def list_files(self, ref: str) -> list[str]:
        output = self._run("ls-tree", "-r", "--name-only", ref).stdout
        return [line for line in output.splitlines() if line]

    def file_hash(self, ref: str, path: str) -> str | None:
        data = self.show_file(ref, path)
        if data is None:
            return None
        return "sha256:" + hashlib.sha256(data).hexdigest()


def ensure_initial_commit(workspace: Path) -> None:
    """Create the integration branch on an empty repo so a run can start."""
    git = Git(workspace)
    git.assert_repo()
    if not git.has_ref("HEAD"):
        git._ensure_identity()
        readme = workspace / "README.md"
        if not readme.exists():
            readme.write_text("# Target workspace\n", encoding="utf-8")
        git.add_all()
        git.commit("Initial commit", allow_empty=True)
