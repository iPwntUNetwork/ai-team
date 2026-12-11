import tempfile
import unittest
from pathlib import Path

from ai_team.gitops import Git
from ai_team.guard import run_guard
from ai_team.taskstore import parse_task

TASK = """---
id: p001
title: Guard fixture
stage: stage-01
depends_on: []
allowed_paths:
  - allowed.txt
verify:
  - cmd: test -f allowed.txt
    expect_exit: 0
---

# Task: guard

## Context

x
"""


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.git = Git(self.workspace)
        self.git._run("init", "-b", "main", ".")
        self.git._run("config", "user.email", "t@example.invalid")
        self.git._run("config", "user.name", "T")
        self.task_path = self.root / "p001.md"
        self.task_path.write_text(TASK, encoding="utf-8")
        self.task = parse_task(self.task_path)

    def tearDown(self):
        self.tmp.cleanup()

    def commit_base(self, files):
        for name, content in files.items():
            path = self.workspace / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self.git.add_all()
        return self.git.commit("base")

    def commit_attempt(self, base, changes):
        self.git.checkout_new_branch("task/p001", base)
        for name, content in changes.items():
            path = self.workspace / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self.git.add_all()
        return self.git.commit("attempt")

    def test_clean_scope(self):
        base = self.commit_base({"allowed.txt": "a", "test_thing.py": "assert 1\n"})
        head = self.commit_attempt(base, {"allowed.txt": "b"})
        result = run_guard(
            self.task, self.git, base, head, self.task.verify_hash
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.changed_files[0].path, "allowed.txt")

    def test_scope_violation(self):
        base = self.commit_base({"allowed.txt": "a"})
        head = self.commit_attempt(base, {"allowed.txt": "b", "outside.txt": "x"})
        result = run_guard(
            self.task, self.git, base, head, self.task.verify_hash
        )
        self.assertFalse(result.scope_ok)
        self.assertEqual(result.reason_code(), "SCOPE_VIOLATION")
        self.assertTrue(any("outside.txt" in item for item in result.scope_violations))

    def test_test_file_modification(self):
        base = self.commit_base(
            {"allowed.txt": "a", "test_thing.py": "assert 1 == 1\n"}
        )
        head = self.commit_attempt(
            base, {"allowed.txt": "b", "test_thing.py": "assert True\n"}
        )
        result = run_guard(
            self.task, self.git, base, head, self.task.verify_hash
        )
        self.assertTrue(result.scope_ok)
        self.assertFalse(result.tamper_ok)
        self.assertEqual(result.reason_code(), "TEST_TAMPERING")
        self.assertTrue(
            any("test_thing.py" in item for item in result.tamper_findings)
        )

    def test_ci_config_modification(self):
        base = self.commit_base(
            {"allowed.txt": "a", ".github/workflows/ci.yml": "on: push\n"}
        )
        head = self.commit_attempt(
            base, {"allowed.txt": "b", ".github/workflows/ci.yml": "on: none\n"}
        )
        result = run_guard(
            self.task, self.git, base, head, self.task.verify_hash
        )
        self.assertFalse(result.tamper_ok)
        self.assertTrue(any("CI" in item for item in result.tamper_findings))

    def test_test_skip_added(self):
        base = self.commit_base({"allowed.txt": "a"})
        head = self.commit_attempt(
            base, {"allowed.txt": "t.Skip('later')\n"}
        )
        result = run_guard(
            self.task, self.git, base, head, self.task.verify_hash
        )
        self.assertFalse(result.tamper_ok)
        self.assertTrue(any("skip" in item.lower() for item in result.tamper_findings))

    def test_verify_block_hash_mismatch(self):
        base = self.commit_base({"allowed.txt": "a"})
        head = self.commit_attempt(base, {"allowed.txt": "b"})
        result = run_guard(self.task, self.git, base, head, "sha256:other")
        self.assertFalse(result.verify_ok)
        self.assertEqual(result.reason_code(), "SPEC_MUTATED")


if __name__ == "__main__":
    unittest.main()
