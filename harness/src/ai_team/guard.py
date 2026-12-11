"""Objective safety checks: scope fence, anti-cheat and verify immutability."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .gitops import ChangedFile, Git
from .taskstore import Task, path_allowed

TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec)/"
    r"|(_test\.[^/]+$)"
    r"|(\.(test|spec)\.[^/]+$)"
    r"|(^|/)test_[^/]*\.py$"
    r"|(^|/)conftest\.py$"
)

CI_PATH_RE = re.compile(
    r"^(\.github/|\.gitlab/|\.circleci/|\.buildkite/)"
    r"|^(\.gitlab-ci\.yml|Jenkinsfile|azure-pipelines\.yml|Makefile)$"
)

SKIP_PATTERNS = [
    "t.Skip(",
    "t.SkipNow(",
    "@pytest.mark.skip",
    "pytest.skip(",
    "@pytest.mark.xfail",
    "xfail",
    "it.skip(",
    "describe.skip(",
    "test.skip(",
    "@Ignore",
    "@Disabled",
    "unittest.skip",
]

SUPPRESSION_PATTERNS = [
    "set +e",
    "|| true",
    "continue-on-error",
    "--no-verify",
    "2>/dev/null",
    "|| exit 0",
    "|| :",
]


@dataclass
class GuardResult:
    scope_ok: bool = True
    tamper_ok: bool = True
    verify_ok: bool = True
    scope_violations: list[str] = field(default_factory=list)
    tamper_findings: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    changed_files: list[ChangedFile] = field(default_factory=list)
    test_hashes: dict[str, dict[str, str | None]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.scope_ok and self.tamper_ok and self.verify_ok

    def reason_code(self) -> str | None:
        if not self.scope_ok:
            return "SCOPE_VIOLATION"
        if not self.tamper_ok:
            return "TEST_TAMPERING"
        if not self.verify_ok:
            return "SPEC_MUTATED"
        return None

    def checks(self) -> dict[str, bool]:
        return {
            "scope_ok": self.scope_ok,
            "tamper_ok": self.tamper_ok,
            "verify_block_ok": self.verify_ok,
        }


def run_guard(
    task: Task,
    git: Git,
    base_commit: str,
    attempt_commit: str,
    expected_verify_hash: str | None,
) -> GuardResult:
    result = GuardResult()
    result.changed_files = git.changed_files(base_commit, attempt_commit)

    for changed in result.changed_files:
        # Test and CI files are governed by the tamper checks below. Report them
        # as tampering rather than scope violations so a single edit is not
        # double-counted (and does not hide the more serious finding).
        if is_test_path(changed.path) or CI_PATH_RE.search(changed.path):
            continue
        if not path_allowed(changed.path, task.allowed_paths):
            result.scope_ok = False
            result.scope_violations.append(
                f"{changed.status} {changed.path} is outside allowed_paths"
            )

    if expected_verify_hash and task.verify_hash != expected_verify_hash:
        result.verify_ok = False
        result.tamper_findings.append(
            "the verify block changed after the run started "
            f"({expected_verify_hash} -> {task.verify_hash})"
        )

    test_paths = [changed.path for changed in result.changed_files if is_test_path(changed.path)]
    for path in test_paths:
        base_hash = git.file_hash(base_commit, path)
        head_hash = git.file_hash(attempt_commit, path)
        result.test_hashes[path] = {"base": base_hash, "attempt": head_hash}
        if base_hash is None:
            result.warnings.append(f"new test file added: {path} (review for tampering)")
        elif head_hash is None:
            result.tamper_ok = False
            result.tamper_findings.append(f"test file deleted: {path}")
        elif base_hash != head_hash:
            result.tamper_ok = False
            result.tamper_findings.append(f"test file modified: {path}")

    for changed in result.changed_files:
        if CI_PATH_RE.search(changed.path):
            result.tamper_ok = False
            result.tamper_findings.append(f"CI/build configuration modified: {changed.path}")

    diff_text = git.diff(base_commit, attempt_commit)
    added_by_file = _added_lines(diff_text)
    for path, added in added_by_file.items():
        line_numbers: list[tuple[int, str]] = added
        for line_number, line in line_numbers:
            for pattern in SKIP_PATTERNS:
                if pattern in line:
                    result.tamper_ok = False
                    result.tamper_findings.append(
                        f"{path}:{line_number} adds test skip/xfail pattern {pattern!r}"
                    )
            for pattern in SUPPRESSION_PATTERNS:
                if pattern in line:
                    result.tamper_ok = False
                    result.tamper_findings.append(
                        f"{path}:{line_number} adds error suppression {pattern!r}"
                    )
        warnings = _hardcoded_expected_warnings(path, line_numbers)
        result.warnings.extend(warnings)

    return result


def is_test_path(path: str) -> bool:
    return bool(TEST_PATH_RE.search(path))


def _added_lines(diff_text: str) -> dict[str, list[tuple[int, str]]]:
    added: dict[str, list[tuple[int, str]]] = {}
    current_file: str | None = None
    new_line = 0
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:]
            continue
        if line.startswith("+++ /dev/null"):
            current_file = None
            continue
        if line.startswith("@@"):
            match = re.search(r"\+(\d+)", line)
            new_line = int(match.group(1)) if match else 0
            continue
        if current_file is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            added.setdefault(current_file, []).append((new_line, line[1:]))
            new_line += 1
        elif line.startswith("-") and not line.startswith("---"):
            continue
        else:
            new_line += 1
    return added


_ASSERT_RE = re.compile(
    r"(?:assert\s+.+?==\s*(?P<expect>.+)$)"
    r"|(?:\.(?:toBe|toEqual|toStrictEqual)\((?P<jest>.+)\)\s*;?$)"
)
_EXPECTED_ASSIGN_RE = re.compile(
    r"^\s*(?:const|let|var|expected\w*|EXPECTED\w*)\s*[:=]\s*(?P<value>.+?)\s*;?\s*$"
)


def _hardcoded_expected_warnings(
    path: str, lines: list[tuple[int, str]]
) -> list[str]:
    expected_values: set[str] = set()
    assigned_values: dict[str, int] = {}
    for line_number, line in lines:
        match = _ASSERT_RE.search(line)
        if match:
            literal = (match.group("expect") or match.group("jest") or "").strip()
            literal = literal.rstrip(");").strip()
            if literal:
                expected_values.add(literal)
        assign = _EXPECTED_ASSIGN_RE.match(line)
        if assign:
            assigned_values[assign.group("value").strip()] = line_number
    warnings = []
    for value, line_number in assigned_values.items():
        if value in expected_values:
            warnings.append(
                f"{path}:{line_number} defines {value!r} which is also asserted; "
                "possible hardcoded expected value"
            )
    return warnings
