import tempfile
import unittest
from pathlib import Path

from ai_team.config import Config, RunConfig
from ai_team.planner import (
    PlannerError,
    build_planner_system,
    extract_guide,
    normalize_task_id,
    prepare_guide,
    render_task_markdown,
    write_guide,
)
from ai_team.taskstore import load_tasks


def guide(*tasks, **extra):
    payload = {"project": "demo", "summary": "a demo", "tasks": list(tasks)}
    payload.update(extra)
    return payload


def task(task_id="p001", **overrides):
    value = {
        "id": task_id,
        "title": f"Task {task_id}",
        "stage": "stage-01-core",
        "depends_on": [],
        "allowed_paths": ["calc/core.py"],
        "verify": [{"cmd": "python3 -c 'assert True'", "expect_exit": 0}],
        "context": "The workspace is empty.",
        "requirements": ["Create the module."],
        "acceptance_criteria": ["The verify command passes."],
        "out_of_scope": ["Do not touch tests."],
    }
    value.update(overrides)
    return value


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.out = self.root / "tasks"

    def tearDown(self):
        self.tmp.cleanup()

    def test_render_round_trips_quotes_backslashes_and_newlines(self):
        cmd = """python3 -c "print('a\\\\nb'); assert 'x\\ty' == 'x\\ty'" """
        prepared = prepare_guide(
            guide(
                task(
                    title='Use "quotes" & backslashes',
                    context="Line one.\nLine two uses `code` and a \\ backslash.",
                    verify=[{"cmd": cmd.strip(), "expect_exit": 0}],
                )
            ),
            self.out,
        )
        write_guide(self.out, prepared)
        taskset = load_tasks(self.root)
        parsed = taskset.get("p001")
        self.assertEqual(parsed.title, 'Use "quotes" & backslashes')
        self.assertEqual(parsed.verify[0].cmd, cmd.strip())
        self.assertIn("Line two uses `code`", parsed.body)


class NormalizationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.out = self.root / "tasks"

    def tearDown(self):
        self.tmp.cleanup()

    def test_ids_and_dependencies_are_normalized(self):
        prepared = prepare_guide(
            guide(
                task("1", title="First"),
                task("p2", title="Second", depends_on=["1"]),
                task("P0003", title="Third", depends_on=["p2"]),
            ),
            self.out,
        )
        self.assertEqual([t["id"] for t in prepared.tasks], ["p001", "p002", "p003"])
        self.assertEqual(prepared.tasks[1]["depends_on"], ["p001"])
        self.assertEqual(prepared.tasks[2]["depends_on"], ["p002"])

    def test_invalid_id_is_rejected(self):
        with self.assertRaises(PlannerError):
            normalize_task_id("task-one")
        self.assertEqual(normalize_task_id("p7"), "p007")

    def test_duplicate_id_is_rejected(self):
        with self.assertRaises(PlannerError):
            prepare_guide(guide(task("p001"), task("1", title="dupe")), self.out)

    def test_dangling_dependency_is_rejected(self):
        with self.assertRaises(PlannerError) as caught:
            prepare_guide(guide(task("p001", depends_on=["p999"])), self.out)
        self.assertIn("unknown task", str(caught.exception))

    def test_dependency_cycle_is_rejected(self):
        with self.assertRaises(PlannerError) as caught:
            prepare_guide(
                guide(
                    task("p001", depends_on=["p002"]),
                    task("p002", depends_on=["p001"]),
                ),
                self.out,
            )
        self.assertIn("cycle", str(caught.exception))

    def test_missing_verify_is_rejected(self):
        with self.assertRaises(PlannerError):
            prepare_guide(guide(task("p001", verify=[])), self.out)

    def test_missing_acceptance_criteria_is_rejected(self):
        with self.assertRaises(PlannerError):
            prepare_guide(guide(task("p001", acceptance_criteria=[])), self.out)

    def test_existing_file_requires_force(self):
        first = guide(task("p001", title="First title"))
        write_guide(self.out, prepare_guide(first, self.out))
        with self.assertRaises(PlannerError):
            prepare_guide(guide(task("p001", title="Second title")), self.out)
        prepared = prepare_guide(
            guide(task("p001", title="Second title")), self.out, force=True
        )
        write_guide(self.out, prepared, force=True)
        self.assertIn("Second title", (self.out / "stage-01-core" / "p001.md").read_text())

    def test_custom_body_is_used_verbatim(self):
        body = "# Task: custom\n\n## Context\n\nHand-written body.\n"
        prepared = prepare_guide(guide(task("p001", body=body)), self.out)
        self.assertEqual(prepared.tasks[0]["body"], body.strip())
        write_guide(self.out, prepared)
        self.assertEqual(load_tasks(self.root).get("p001").body, body.strip())


class ExtractionTests(unittest.TestCase):
    def test_extracts_fenced_guide_after_prose(self):
        text = 'Here is the plan.\n\n```json\n{"project":"x","tasks":[{"id":"p001"}]}\n```\n'
        found = extract_guide(text)
        self.assertEqual(found["project"], "x")

    def test_extracts_nested_build_guide(self):
        text = '```json\n{"build_guide":{"tasks":[{"id":"p001"}]}}\n```'
        found = extract_guide(text)
        self.assertEqual(found["tasks"][0]["id"], "p001")

    def test_prose_only_returns_none(self):
        self.assertIsNone(extract_guide("What runtime should this use?"))


class PromptContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.team = self.root / "ai-team"
        self.workspace = self.root / "workspace"
        (self.team / "tasks" / "stage-01").mkdir(parents=True)
        self.workspace.mkdir(parents=True)
        (self.workspace / "app.py").write_text("print('hi')\n")
        (self.team / "AGENTS.md").write_text("# Rules\n\n- Be careful.\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_system_prompt_contains_project_context(self):
        config = Config(
            root=self.root,
            config_path=None,
            raw={},
            roles={},
            run=RunConfig(workspace=self.workspace, team_dir=self.team),
        )
        prompt = build_planner_system(config)
        self.assertIn("- Be careful.", prompt)
        self.assertIn("app.py", prompt)
        self.assertIn(str(self.team), prompt)


if __name__ == "__main__":
    unittest.main()
