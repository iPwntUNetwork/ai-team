import json
import tempfile
import unittest
from pathlib import Path

from ai_team.report import cost_report, render_status, write_escalation
from ai_team.state import new_task_state
from ai_team.taskstore import Task, TaskSet, VerifyCommand


def make_task(task_id="p001", human_review=False):
    return Task(
        id=task_id,
        title=f"Task {task_id}",
        stage="stage-01",
        depends_on=[],
        allowed_paths=["**"],
        verify=[VerifyCommand(cmd="true", expect_exit=0)],
        body="## Context\n\nx\n",
        path=Path(f"/tmp/{task_id}.md"),
        spec_hash="sha256:a",
        verify_hash="sha256:b",
        human_review=human_review,
    )


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.team = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_status_is_deterministic_and_marked_generated(self):
        task = make_task()
        taskset = TaskSet(tasks={task.id: task}, order=[task.id])
        state = new_task_state(task.id, task.spec_hash, task.verify_hash, 3)
        state["status"] = "PASSED"
        first = render_status(taskset, {task.id: state}, {}, "main")
        second = render_status(taskset, {task.id: state}, {}, "main")
        self.assertEqual(first, second)
        self.assertIn("Do not edit", first)
        self.assertIn("PASSED", first)
        self.assertIn("p001", first)

    def test_cost_report_sums_attempt_metadata(self):
        first = self.team / "runs" / "p001" / "attempt-1"
        second = self.team / "runs" / "p001" / "attempt-2"
        for path, tokens_in, tokens_out, cost in (
            (first, 10, 5, 0.25),
            (second, 20, 7, 0.5),
        ):
            path.mkdir(parents=True)
            (path / "meta.json").write_text(
                json.dumps(
                    {
                        "task_id": "p001",
                        "tokens": {"in": tokens_in, "out": tokens_out},
                        "cost_usd": cost,
                        "wall_seconds": 2,
                    }
                )
            )
        report = cost_report(self.team)
        self.assertEqual(report["per_task"]["p001"]["attempts"], 2)
        self.assertEqual(report["total"]["tokens_in"], 30)
        self.assertEqual(report["total"]["tokens_out"], 12)
        self.assertAlmostEqual(report["total"]["cost_usd"], 0.75)

    def test_escalation_ends_with_specific_question_and_resume_command(self):
        task = make_task()
        state = new_task_state(task.id, task.spec_hash, task.verify_hash, 3)
        state["status"] = "ESCALATED"
        state["history"] = [
            {
                "attempt": 1,
                "commit": "abcdef123456",
                "verdict": "REISSUE",
                "reason_code": "TEST_FAIL",
                "failure": "middleware returned 500 instead of 401",
                "fix_required": "check the empty header before splitting",
            }
        ]
        path = write_escalation(self.team, task, state, "TEST_FAIL")
        text = path.read_text()
        self.assertIn("## Question", text)
        self.assertIn("harness resolve p001", text)
        self.assertIn("middleware returned 500", text)
        self.assertIn("| 1 |", text)


if __name__ == "__main__":
    unittest.main()
