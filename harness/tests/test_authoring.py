import json
import tempfile
import unittest
from pathlib import Path

from ai_team.taskstore import load_tasks
from tests.support import make_project, run_harness


def sample_guide():
    return {
        "project": "calc",
        "summary": "A tiny calculator package.",
        "tasks": [
            {
                "id": "p001",
                "title": "Add integer addition",
                "stage": "stage-01-core",
                "depends_on": [],
                "allowed_paths": ["calc/core.py"],
                "verify": [
                    {
                        "cmd": "python3 -c 'from calc.core import add; assert add(2, 3) == 5'",
                        "expect_exit": 0,
                    }
                ],
                "max_attempts": 3,
                "timeout_seconds": 900,
                "human_review": False,
                "context": "The workspace has calc/__init__.py but no core module.",
                "requirements": ["Create calc/core.py with add(a, b)."],
                "acceptance_criteria": ["add(2, 3) returns 5."],
                "out_of_scope": ["Do not modify tests or CI."],
            },
            {
                "id": "p002",
                "title": "Add integer subtraction",
                "stage": "stage-01-core",
                "depends_on": ["p001"],
                "allowed_paths": ["calc/core.py"],
                "verify": [
                    {
                        "cmd": "python3 -c 'from calc.core import subtract; assert subtract(5, 3) == 2'",
                        "expect_exit": 0,
                    }
                ],
                "human_review": True,
                "context": "calc/core.py already provides add(a, b).",
                "requirements": ["Add subtract(a, b) to calc/core.py."],
                "acceptance_criteria": ["subtract(5, 3) returns 2."],
                "out_of_scope": ["Do not change add()."],
            },
        ],
    }


def fenced(payload):
    if isinstance(payload, str):
        return "```json\n" + payload + "\n```"
    return "```json\n" + json.dumps(payload, indent=2) + "\n```"


class AuthoringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def project(self, planner_steps):
        mock = {"default": {"planner": {"1": planner_steps}}}
        make_project(self.root, {}, mock)

    def test_interactive_chat_generates_valid_task_files(self):
        self.project(
            [
                {"content": "What runtime and entry point should the calculator use?"},
                {"content": fenced(sample_guide())},
            ]
        )
        result = run_harness(
            self.root,
            "author",
            input="a tiny calculator package for integers\n/generate\ny\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Build guide: 2 task(s)", result.stdout)
        self.assertIn("wrote", result.stdout)

        taskset = load_tasks(self.root / "ai-team")
        self.assertEqual(taskset.order, ["p001", "p002"])
        self.assertEqual(taskset.get("p002").depends_on, ["p001"])
        self.assertEqual(taskset.get("p001").stage, "stage-01-core")
        text = (self.root / "ai-team" / "tasks" / "stage-01-core" / "p001.md").read_text()
        self.assertIn("## Context", text)
        self.assertIn("## Acceptance criteria", text)

        lint = run_harness(self.root, "lint")
        self.assertEqual(lint.returncode, 0, lint.stderr)
        self.assertIn("task lint: OK", lint.stdout)

    def test_yes_flag_and_alias_write_without_confirmation(self):
        self.project(
            [
                {"content": "Anything else?"},
                {"content": fenced(sample_guide())},
            ]
        )
        result = run_harness(
            self.root,
            "plan-chat",
            "--yes",
            input="calculator\n/generate\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("[y/N]", result.stdout)
        self.assertTrue(
            (self.root / "ai-team" / "tasks" / "stage-01-core" / "p002.md").is_file()
        )

    def test_invalid_guide_is_repaired_once(self):
        self.project(
            [
                {"content": "What should it do?"},
                {"content": fenced({"tasks": [{"id": "p001"}]})},
                {"content": fenced(sample_guide())},
            ]
        )
        result = run_harness(
            self.root,
            "author",
            "--yes",
            input="calculator\n/generate\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Guide rejected", result.stdout)
        self.assertIn("Build guide: 2 task(s)", result.stdout)
        self.assertTrue(
            (self.root / "ai-team" / "tasks" / "stage-01-core" / "p001.md").is_file()
        )

    def test_quit_before_generate_writes_nothing(self):
        self.project([{"content": "What runtime should this use?"}])
        result = run_harness(
            self.root, "author", input="something vague\n/quit\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        written = list((self.root / "ai-team" / "tasks").rglob("*.md"))
        self.assertEqual(written, [])

    def test_custom_output_directory(self):
        self.project(
            [
                {"content": "What runtime?"},
                {"content": fenced(sample_guide())},
            ]
        )
        result = run_harness(
            self.root,
            "author",
            "--out",
            "drafts",
            "--yes",
            input="calculator\n/generate\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(
            (self.root / "drafts" / "stage-01-core" / "p001.md").is_file()
        )
        self.assertEqual(list((self.root / "ai-team" / "tasks").rglob("*.md")), [])


if __name__ == "__main__":
    unittest.main()
