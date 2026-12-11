import tempfile
import unittest
from pathlib import Path

from ai_team.taskstore import (
    TaskError,
    load_tasks,
    parse_task,
    path_allowed,
    reason_for_level,
)

BODY = """# Task: demo

## Context

Do the thing.

## Requirements

- Make it work.
"""


def task_text(
    task_id="p001",
    title="Demo task",
    stage="stage-01-foundation",
    depends="[]",
    allowed="  - src/**",
    verify="  - cmd: test -f src/x\n    expect_exit: 0",
    body=BODY,
    extra="",
):
    return f"""---
id: {task_id}
title: {title}
stage: {stage}
depends_on: {depends}
allowed_paths:
{allowed}
verify:
{verify}
max_attempts: 2
timeout_seconds: 60
human_review: false
{extra}---

{body}
"""


class TaskStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def write_task(self, name, text):
        return self.write(str(Path("tasks") / name), text)

    def test_valid_task_parses(self):
        path = self.write("p001.md", task_text())
        task = parse_task(path)
        self.assertEqual(task.id, "p001")
        self.assertEqual(task.allowed_paths, ["src/**"])
        self.assertEqual(task.verify[0].cmd, "test -f src/x")
        self.assertEqual(task.effective_max_attempts(3), 2)
        self.assertTrue(task.spec_hash.startswith("sha256:"))
        self.assertTrue(task.verify_hash.startswith("sha256:"))

    def test_missing_verify_rejected(self):
        text = task_text().replace("verify:\n  - cmd: test -f src/x\n    expect_exit: 0\n", "")
        with self.assertRaisesRegex(TaskError, "verify"):
            parse_task(self.write("p001.md", text))

    def test_missing_allowed_paths_rejected(self):
        text = task_text().replace("allowed_paths:\n  - src/**\n", "")
        with self.assertRaisesRegex(TaskError, "allowed_paths"):
            parse_task(self.write("p001.md", text))

    def test_bad_glob_rejected(self):
        text = task_text(allowed="  - ../secrets/**")
        with self.assertRaisesRegex(TaskError, "allowed_paths pattern"):
            parse_task(self.write("p001.md", text))

    def test_missing_body_rejected(self):
        text = task_text(body="")
        with self.assertRaisesRegex(TaskError, "body"):
            parse_task(self.write("p001.md", text))

    def test_dangling_dependency_rejected(self):
        self.write_task("p001.md", task_text(depends="[p999]"))
        with self.assertRaisesRegex(TaskError, "unknown task"):
            load_tasks(self.root)

    def test_duplicate_id_rejected(self):
        self.write_task("a.md", task_text())
        self.write_task("b.md", task_text())
        with self.assertRaisesRegex(TaskError, "duplicate task id"):
            load_tasks(self.root)

    def test_cycle_rejected(self):
        self.write_task("p001.md", task_text(task_id="p001", depends="[p002]"))
        self.write_task("p002.md", task_text(task_id="p002", depends="[p001]"))
        with self.assertRaisesRegex(TaskError, "cycle"):
            load_tasks(self.root)

    def test_title_length_rejected(self):
        with self.assertRaisesRegex(TaskError, "80"):
            parse_task(self.write("p001.md", task_text(title="x" * 81)))

    def test_plan_order_dependencies_first_then_id(self):
        self.write_task("p002.md", task_text(task_id="p002", stage="stage-01", depends="[]"))
        self.write_task("p001.md", task_text(task_id="p001", stage="stage-01", depends="[p002]"))
        self.write_task("p003.md", task_text(task_id="p003", stage="stage-02", depends="[p001]"))
        taskset = load_tasks(self.root)
        self.assertEqual(taskset.order, ["p002", "p001", "p003"])
        self.assertEqual(taskset.stages(), ["stage-01", "stage-02"])

    def test_glob_matching(self):
        self.assertTrue(path_allowed("internal/auth/a/b.go", ["internal/auth/**"]))
        self.assertFalse(path_allowed("internal/authx/a.go", ["internal/auth/**"]))
        self.assertTrue(path_allowed("src/a.py", ["**/*.py"]))
        self.assertTrue(path_allowed("a.py", ["**/*.py"]))
        self.assertFalse(path_allowed("src/a.txt", ["**/*.py"]))
        self.assertTrue(path_allowed("docs/a.md", ["docs/*.md"]))
        self.assertFalse(path_allowed("docs/sub/a.md", ["docs/*.md"]))

    def test_level_inference(self):
        from ai_team.taskstore import infer_level

        self.assertEqual(infer_level("go build ./..."), 0)
        self.assertEqual(infer_level("npm run lint"), 0)
        self.assertEqual(infer_level("pytest -q"), 1)
        self.assertEqual(infer_level("test -f hello.txt"), 3)
        self.assertEqual(reason_for_level(1, "pytest"), "TEST_FAIL")
        self.assertEqual(reason_for_level(0, "eslint ."), "LINT_FAIL")


if __name__ == "__main__":
    unittest.main()
