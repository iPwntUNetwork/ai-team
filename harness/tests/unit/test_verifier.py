import tempfile
import unittest
from pathlib import Path

from ai_team.taskstore import Task, VerifyCommand
from ai_team.verifier import (
    append_regression_function,
    ensure_regression_suite,
    run_verify_ladder,
)


def make_task(verify):
    return Task(
        id="p001",
        title="verify fixture",
        stage="stage-01",
        depends_on=[],
        allowed_paths=["**"],
        verify=verify,
        body="## Context\n\nx\n",
        path=Path("/tmp/p001.md"),
        spec_hash="sha256:a",
        verify_hash="sha256:b",
    )


class VerifierTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.team = self.root / "ai-team"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.team.mkdir()
        ensure_regression_suite(self.team)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ladder_stops_at_first_failure(self):
        marker = self.workspace / "ran-second"
        task = make_task(
            [
                VerifyCommand(cmd="false", expect_exit=0),
                VerifyCommand(cmd=f"touch {marker}", expect_exit=0),
            ]
        )
        result = run_verify_ladder(task, self.workspace, self.team, include_regression=False)
        self.assertFalse(result.passed)
        self.assertEqual(len(result.commands), 1)
        self.assertFalse(marker.exists())
        self.assertEqual(result.reason_code, "ACCEPTANCE_FAIL")

    def test_regression_failure_names_owning_task(self):
        suite = self.team / "verify" / "all.sh"
        text = suite.read_text().replace(
            "\nmain() {",
            '\nrun_p003() {\n  echo "p003 broken" >&2\n  return 1\n}\n\nmain() {',
        )
        suite.write_text(text)
        task = make_task([VerifyCommand(cmd="true", expect_exit=0)])
        result = run_verify_ladder(task, self.workspace, self.team)
        self.assertFalse(result.passed)
        self.assertEqual(result.reason_code, "REGRESSION_FAIL")
        self.assertEqual(result.failing_owner, "p003")

    def test_append_regression_function_is_idempotent(self):
        task = make_task([VerifyCommand(cmd="true", expect_exit=0)])
        self.assertTrue(append_regression_function(self.team, task))
        self.assertFalse(append_regression_function(self.team, task))
        text = (self.team / "verify" / "all.sh").read_text()
        self.assertEqual(text.count("run_p001()"), 1)
        self.assertLess(text.index("run_p001()"), text.index("main() {"))


if __name__ == "__main__":
    unittest.main()
