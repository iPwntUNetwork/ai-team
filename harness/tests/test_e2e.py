import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ai_team.prompts import approximate_tokens
from tests.support import (
    attempt_dir,
    bash_step,
    final_step,
    git,
    judge_fail,
    judge_pass,
    make_project,
    run_harness,
    state,
    verdict,
    write_step,
)


def task(
    task_id,
    *,
    stage="stage-01",
    deps=(),
    allowed=("marker.txt",),
    verify=None,
    max_attempts=3,
    timeout=30,
    human_review=False,
):
    verify = verify or [
        {"cmd": "test -f marker.txt", "expect_exit": 0},
        {"cmd": "grep -q ok marker.txt", "expect_exit": 0},
    ]
    deps_text = "[]" if not deps else "[" + ", ".join(deps) + "]"
    allowed_text = "\n".join(f"  - {pattern}" for pattern in allowed)
    verify_lines = []
    for entry in verify:
        verify_lines.append(f"  - cmd: {entry['cmd']}")
        verify_lines.append(f"    expect_exit: {entry['expect_exit']}")
    return f"""---
id: {task_id}
title: {task_id} marker task
stage: {stage}
depends_on: {deps_text}
allowed_paths:
{allowed_text}
verify:
{chr(10).join(verify_lines)}
max_attempts: {max_attempts}
timeout_seconds: {timeout}
human_review: {str(human_review).lower()}
---

# Task: {task_id}

## Context

Create `marker.txt` with the word `ok`.

## Requirements

- Write the marker file.

## Acceptance criteria

- The verify commands pass.
"""


def answer(text):
    return {"content": "```json\n" + text + "\n```"}


def worker_ok(task_id, path="marker.txt", content="ok\n"):
    return [
        write_step(path, content),
        bash_step(f"test -f {path} && grep -q ok {path}"),
        final_step(
            json.dumps(
                {
                    "task_id": task_id,
                    "status": "done",
                    "summary": "created marker",
                    "files_touched": [path],
                    "commands_run": [{"cmd": f"test -f {path}", "exit": 0}],
                    "self_check_passed": True,
                    "blockers": [],
                    "notes": "",
                }
            )
        ),
    ]


class HappyPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_two_task_run_end_to_end_and_idempotent(self):
        tasks = {
            "stage-01/p001.md": task("p001", stage="stage-01"),
            "stage-02/p002.md": task(
                "p002", stage="stage-02", deps=["p001"], allowed=("marker.txt", "second.txt")
            ),
        }
        mock = {
            "p001": {
                "worker": {"1": worker_ok("p001")},
                "judge": {"1": [answer(judge_pass("p001", 1))]},
            },
            "p002": {
                "worker": {
                    "1": [
                        write_step("second.txt", "ok\n"),
                        bash_step("test -f second.txt"),
                        final_step(
                            json.dumps(
                                {
                                    "task_id": "p002",
                                    "status": "done",
                                    "summary": "created second marker",
                                    "files_touched": ["second.txt"],
                                    "commands_run": [{"cmd": "test -f second.txt", "exit": 0}],
                                    "self_check_passed": True,
                                    "blockers": [],
                                    "notes": "",
                                }
                            )
                        ),
                    ]
                },
                "judge": {"1": [answer(judge_pass("p002", 1))]},
            },
        }
        make_project(self.root, tasks, mock)
        result = run_harness(self.root, "run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(state(self.root, "p001")["status"], "PASSED")
        self.assertEqual(state(self.root, "p002")["status"], "PASSED")
        self.assertEqual(state(self.root, "p001")["attempts_used"], 1)

        run_dir = self.root / "ai-team" / "runs" / "p001" / "attempt-1"
        for name in ("prompt.md", "response.json", "events.jsonl", "diff.patch", "verify.log", "meta.json"):
            path = run_dir / name
            self.assertTrue(path.is_file(), name)
            self.assertGreater(path.stat().st_size, 0, name)
        meta = json.loads((run_dir / "meta.json").read_text())
        self.assertEqual(meta["task_id"], "p001")
        self.assertIn("base_commit", meta)
        self.assertIn("commit", meta)

        log = (self.root / "ai-team" / "logs" / "p001.md").read_text()
        self.assertIn("Judge verdict — PASS", log)
        self.assertIn("A marker.txt", log)

        status_md = (self.root / "ai-team" / "STATUS.md").read_text()
        self.assertIn("Do not edit", status_md)
        self.assertIn("PASSED", status_md)

        suite = (self.root / "ai-team" / "verify" / "all.sh").read_text()
        self.assertIn("run_p001()", suite)
        self.assertIn("run_p002()", suite)

        tags = git(self.root, "tag").split()
        self.assertIn("p001-pass", tags)
        self.assertIn("p002-pass", tags)
        self.assertEqual(git(self.root, "rev-parse", "--abbrev-ref", "HEAD").strip(), "main")
        self.assertEqual(
            {(self.root / "workspace" / "marker.txt").exists(),
             (self.root / "workspace" / "second.txt").exists()},
            {True},
        )
        merges = git(self.root, "log", "--merges", "--oneline", "main")
        self.assertEqual(len([line for line in merges.splitlines() if line.strip()]), 2)
        self.assertEqual(git(self.root, "status", "--porcelain"), "")

        tags = run_harness(self.root, "status")
        self.assertEqual(tags.returncode, 0)
        status_before = (self.root / "ai-team" / "STATUS.md").read_text()
        again = run_harness(self.root, "status")
        self.assertEqual(again.returncode, 0)
        self.assertEqual(status_before, (self.root / "ai-team" / "STATUS.md").read_text())
        (self.root / "ai-team" / "STATUS.md").write_text("hand edited\n")
        repaired = run_harness(self.root, "status")
        self.assertEqual(repaired.returncode, 0)
        self.assertEqual(status_before, (self.root / "ai-team" / "STATUS.md").read_text())

        # Idempotent: a second run makes no new commits or attempts.
        before = json.loads(
            (self.root / "ai-team" / "runs" / "p001" / "attempt-1" / "meta.json").read_text()
        )
        second = run_harness(self.root, "run")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(state(self.root, "p001")["attempts_used"], 1)
        after = json.loads(
            (self.root / "ai-team" / "runs" / "p001" / "attempt-1" / "meta.json").read_text()
        )
        self.assertEqual(before, after)

    def test_dry_run_makes_zero_http_calls_and_no_state(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                requests.append(self.path)
                self.send_response(500)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            config = f"""defaults:
  mock: false
  max_input_tokens: 200000
  max_tokens_per_attempt: 200000
roles:
  worker:
    base_url: http://127.0.0.1:{port}/v1
    api_key: x
    model: w
    max_iterations: 5
  judge:
    base_url: http://127.0.0.1:{port}/v1
    api_key: x
    model: j
    max_iterations: 5
run:
  workspace: ./workspace
  team_dir: ./ai-team
  integration_branch: main
  on_escalation: halt_stage
pricing: {{}}
"""
            make_project(
                self.root,
                {"stage-01/p001.md": task("p001")},
                {},
                config=config,
            )
            result = run_harness(self.root, "run", "--dry-run", mock_mode=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(requests, [])
            self.assertTrue(
                (self.root / "ai-team" / "runs" / "p001" / "dry-run" / "prompt.md").is_file()
            )
            self.assertFalse((self.root / "ai-team" / "state" / "p001.json").exists())
        finally:
            server.shutdown()
            server.server_close()


class FailureLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_fails_twice_then_passes(self):
        tasks = {"stage-01/p001.md": task("p001")}
        mock = {
            "p001": {
                "worker": {
                    "1": [
                        write_step("marker.txt", "bad\n"),
                        bash_step("grep -q ok marker.txt"),
                        final_step(
                            json.dumps(
                                {
                                    "task_id": "p001",
                                    "status": "done",
                                    "summary": "attempt one",
                                    "files_touched": ["marker.txt"],
                                    "commands_run": [],
                                    "self_check_passed": False,
                                    "blockers": ["verify failed"],
                                    "notes": "",
                                }
                            )
                        ),
                    ],
                    "2": worker_ok("p001"),
                },
                "judge": {
                    "1": [
                        answer(
                            judge_fail(
                                "p001",
                                1,
                                failure="grep did not find ok",
                                fix="write ok into marker.txt",
                            )
                        )
                    ],
                    "2": [answer(judge_pass("p001", 2))],
                },
            }
        }
        make_project(self.root, tasks, mock)
        result = run_harness(self.root, "run")
        self.assertEqual(result.returncode, 0, result.stderr)
        st = state(self.root, "p001")
        self.assertEqual(st["status"], "PASSED")
        self.assertEqual(st["attempts_used"], 2)
        self.assertEqual(len(st["history"]), 2)
        self.assertEqual(st["history"][0]["reason_code"], "ACCEPTANCE_FAIL")

        prompt2 = (
            self.root / "ai-team" / "runs" / "p001" / "attempt-2" / "prompt.md"
        ).read_text()
        self.assertIn("Attempt 1", prompt2)
        self.assertIn("ACCEPTANCE_FAIL", prompt2)
        self.assertIn("write ok into marker.txt", prompt2)
        self.assertIn("marker.txt", prompt2)
        self.assertLess(len(prompt2), 200_000)
        history = prompt2.split("## Previous attempts (compressed)", 1)[1]
        self.assertLess(approximate_tokens(history), 2_000)

        first = verdict(self.root, "p001", 1)
        second = verdict(self.root, "p001", 2)
        self.assertEqual(first["reason_code"], "ACCEPTANCE_FAIL")
        self.assertEqual(second["verdict"], "PASS")

        # Attempt 2 started from the base commit: attempt 1's content is gone
        # from its diff (only the final good file appears).
        diff2 = (
            self.root / "ai-team" / "runs" / "p001" / "attempt-2" / "diff.patch"
        ).read_text()
        self.assertIn("+ok", diff2)
        self.assertNotIn("+bad", diff2)

    def test_escalates_when_attempts_exhausted(self):
        tasks = {"stage-01/p001.md": task("p001", max_attempts=1)}
        mock = {
            "p001": {
                "worker": {
                    "1": [
                        write_step("marker.txt", "bad\n"),
                        final_step(
                            json.dumps(
                                {
                                    "task_id": "p001",
                                    "status": "done",
                                    "summary": "bad attempt",
                                    "files_touched": ["marker.txt"],
                                    "commands_run": [],
                                    "self_check_passed": False,
                                    "blockers": [],
                                    "notes": "",
                                }
                            )
                        ),
                    ]
                },
                "judge": {
                    "1": [answer(judge_fail("p001", 1, failure="still bad"))]
                },
            }
        }
        make_project(self.root, tasks, mock)
        result = run_harness(self.root, "run")
        self.assertEqual(result.returncode, 0, result.stderr)
        st = state(self.root, "p001")
        self.assertEqual(st["status"], "ESCALATED")
        self.assertEqual(st["attempts_used"], 1)
        escalation = (self.root / "ai-team" / "escalations" / "p001.md").read_text()
        self.assertIn("## Question", escalation)
        self.assertIn("harness resolve p001", escalation)
        self.assertIn("still bad", escalation)
        self.assertIn("| 1 |", escalation)

    def test_scope_violation_does_not_consume_attempts(self):
        tasks = {"stage-01/p001.md": task("p001")}
        bad = [
            write_step("outside.txt", "nope\n"),
            final_step(
                json.dumps(
                    {
                        "task_id": "p001",
                        "status": "done",
                        "summary": "outside",
                        "files_touched": ["outside.txt"],
                        "commands_run": [],
                        "self_check_passed": True,
                        "blockers": [],
                        "notes": "",
                    }
                )
            ),
        ]
        mock = {"p001": {"worker": {"1": bad, "2": bad}}}
        make_project(self.root, tasks, mock)
        result = run_harness(self.root, "run")
        self.assertEqual(result.returncode, 0, result.stderr)
        st = state(self.root, "p001")
        self.assertEqual(st["status"], "ESCALATED")
        self.assertEqual(st["attempts_used"], 0)
        self.assertEqual(st["non_consuming"]["SCOPE_VIOLATION"], 2)
        bad_verdict = verdict(self.root, "p001", 2)
        self.assertEqual(bad_verdict["reason_code"], "SCOPE_VIOLATION")
        self.assertTrue(
            any("outside.txt" in item for item in bad_verdict["scope_violations"])
        )
        escalation = (self.root / "ai-team" / "escalations" / "p001.md").read_text()
        self.assertIn("scope fence", escalation)

    def test_test_tampering_consumes_attempt(self):
        tasks = {"stage-01/p001.md": task("p001", allowed=("**",), max_attempts=1)}
        mock = {
            "p001": {
                "worker": {
                    "1": [
                        write_step("test_thing.py", "assert True\n"),
                        final_step(
                            json.dumps(
                                {
                                    "task_id": "p001",
                                    "status": "done",
                                    "summary": "weakened the test",
                                    "files_touched": ["test_thing.py"],
                                    "commands_run": [],
                                    "self_check_passed": True,
                                    "blockers": [],
                                    "notes": "",
                                }
                            )
                        ),
                    ]
                }
            }
        }
        make_project(self.root, tasks, mock, files={"README.md": "x", "test_thing.py": "assert 1 == 1\n"})
        result = run_harness(self.root, "run")
        self.assertEqual(result.returncode, 0, result.stderr)
        st = state(self.root, "p001")
        self.assertEqual(st["status"], "ESCALATED")
        self.assertEqual(st["attempts_used"], 1)
        bad = verdict(self.root, "p001", 1)
        self.assertEqual(bad["reason_code"], "TEST_TAMPERING")
        self.assertTrue(
            any("test_thing.py" in item for item in bad["tamper_findings"])
        )

    def test_timeout_kills_worker_and_consumes_attempt(self):
        tasks = {"stage-01/p001.md": task("p001", timeout=1, max_attempts=1)}
        mock = {"p001": {"worker": {"1": [bash_step("sleep 30")]}}}
        make_project(self.root, tasks, mock)
        result = run_harness(self.root, "run", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        st = state(self.root, "p001")
        self.assertEqual(st["status"], "ESCALATED")
        self.assertEqual(st["attempts_used"], 1)
        self.assertEqual(st["history"][0]["reason_code"], "TIMEOUT")
        meta = json.loads(
            (
                self.root / "ai-team" / "runs" / "p001" / "attempt-1" / "meta.json"
            ).read_text()
        )
        self.assertIn("timeout", meta["limits_hit"])

    def test_environment_errors_block_without_consuming(self):
        tasks = {"stage-01/p001.md": task("p001")}
        mock = {
            "p001": {
                "worker": {
                    str(attempt): [{"error": "endpoint down", "kind": "env"}]
                    for attempt in (1, 2, 3)
                }
            }
        }
        make_project(self.root, tasks, mock)
        result = run_harness(self.root, "run")
        self.assertEqual(result.returncode, 0, result.stderr)
        st = state(self.root, "p001")
        self.assertEqual(st["status"], "BLOCKED")
        self.assertEqual(st["attempts_used"], 0)
        self.assertEqual(st["non_consuming"]["ENV_ERROR"], 3)

        unblocked = run_harness(self.root, "unblock", "p001")
        self.assertEqual(unblocked.returncode, 0, unblocked.stderr)
        self.assertEqual(state(self.root, "p001")["status"], "PENDING")
        self.assertEqual(state(self.root, "p001")["non_consuming"]["ENV_ERROR"], 0)

    def test_regression_failure_names_earlier_task(self):
        tasks = {
            "stage-01/p001.md": task(
                "p001",
                allowed=("value.txt",),
                verify=[{"cmd": "grep -q one value.txt", "expect_exit": 0}],
            ),
            "stage-02/p002.md": task(
                "p002",
                stage="stage-02",
                deps=["p001"],
                allowed=("value.txt",),
                max_attempts=1,
                verify=[{"cmd": "grep -q two value.txt", "expect_exit": 0}],
            ),
        }
        mock = {
            "p001": {
                "worker": {
                    "1": [
                        write_step("value.txt", "one\n"),
                        final_step(
                            json.dumps(
                                {
                                    "task_id": "p001",
                                    "status": "done",
                                    "summary": "one",
                                    "files_touched": ["value.txt"],
                                    "commands_run": [],
                                    "self_check_passed": True,
                                    "blockers": [],
                                    "notes": "",
                                }
                            )
                        ),
                    ]
                },
                "judge": {"1": [answer(judge_pass("p001", 1))]},
            },
            "p002": {
                "worker": {
                    "1": [
                        write_step("value.txt", "two\n"),
                        final_step(
                            json.dumps(
                                {
                                    "task_id": "p002",
                                    "status": "done",
                                    "summary": "two",
                                    "files_touched": ["value.txt"],
                                    "commands_run": [],
                                    "self_check_passed": True,
                                    "blockers": [],
                                    "notes": "",
                                }
                            )
                        ),
                    ]
                },
                "judge": {"1": [answer(judge_pass("p002", 1))]},
            },
        }
        make_project(self.root, tasks, mock)
        result = run_harness(self.root, "run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(state(self.root, "p001")["status"], "PASSED")
        st = state(self.root, "p002")
        self.assertEqual(st["status"], "ESCALATED")
        self.assertEqual(st["last_reason_code"], "REGRESSION_FAIL")
        escalation = (self.root / "ai-team" / "escalations" / "p002.md").read_text()
        self.assertIn("p001", escalation)
        self.assertIn("REGRESSION_FAIL", escalation)


class StageGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_stage_gate_pauses_then_releases(self):
        tasks = {
            "stage-01/p001.md": task("p001", stage="stage-01"),
            "stage-02/p002.md": task(
                "p002", stage="stage-02", deps=["p001"], human_review=True
            ),
            "stage-03/p003.md": task(
                "p003",
                stage="stage-03",
                deps=["p002"],
                allowed=("third.txt",),
                verify=[{"cmd": "test -f third.txt", "expect_exit": 0}],
            ),
        }
        mock = {
            "p001": {
                "worker": {"1": worker_ok("p001")},
                "judge": {"1": [answer(judge_pass("p001", 1))]},
            },
            "p002": {
                "worker": {"1": worker_ok("p002")},
                "judge": {"1": [answer(judge_pass("p002", 1))]},
            },
            "p003": {
                "worker": {
                    "1": [
                        write_step("third.txt", "ok\n"),
                        final_step(
                            json.dumps(
                                {
                                    "task_id": "p003",
                                    "status": "done",
                                    "summary": "third",
                                    "files_touched": ["third.txt"],
                                    "commands_run": [],
                                    "self_check_passed": True,
                                    "blockers": [],
                                    "notes": "",
                                }
                            )
                        ),
                    ]
                },
                "judge": {"1": [answer(judge_pass("p003", 1))]},
            },
        }
        make_project(self.root, tasks, mock)
        first = run_harness(self.root, "run")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("stage-gate", first.stdout)
        self.assertEqual(state(self.root, "p002")["status"], "PASSED")
        self.assertEqual(state(self.root, "p003")["status"], "PENDING")
        run_state = json.loads(
            (self.root / "ai-team" / "state" / "_run.json").read_text()
        )
        self.assertEqual(run_state["pending_gate"], "stage-02")

        approved = run_harness(self.root, "approve", "stage-02")
        self.assertEqual(approved.returncode, 0, approved.stderr)
        second = run_harness(self.root, "run")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(state(self.root, "p003")["status"], "PASSED")
        self.assertIn("complete", second.stdout)


if __name__ == "__main__":
    unittest.main()


class ScaleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _single_task_fixture(self):
        tasks = {"stage-01/p001.md": task("p001")}
        mock = {
            "p001": {
                "worker": {"1": worker_ok("p001")},
                "judge": {"1": [answer(judge_pass("p001", 1))]},
            }
        }
        make_project(self.root, tasks, mock)

    def test_twenty_task_fixture_completes_and_regression_suite_accumulates(self):
        tasks = {}
        mock = {}
        files = {
            "README.md": "# fixture\n",
            ".gitignore": "__pycache__/\n*.pyc\n",
            "mods/__init__.py": "",
        }
        for number in range(1, 21):
            task_id = f"p{number:03d}"
            stage = f"stage-{((number - 1) // 5) + 1:02d}"
            dependency = [f"p{number - 1:03d}"] if number > 1 else []
            module = f"mods/m{number:03d}.py"
            verify = [
                {
                    "cmd": (
                        f'python3 -c "from mods.m{number:03d} import value; '
                        f'assert value() == {number}"'
                    ),
                    "expect_exit": 0,
                }
            ]
            tasks[f"{stage}/{task_id}.md"] = task(
                task_id,
                stage=stage,
                deps=dependency,
                allowed=(module,),
                verify=verify,
            )
            mock[task_id] = {
                "worker": {
                    "1": [
                        write_step(module, f"def value():\n    return {number}\n"),
                        bash_step(verify[0]["cmd"]),
                        final_step(
                            json.dumps(
                                {
                                    "task_id": task_id,
                                    "status": "done",
                                    "summary": "module",
                                    "files_touched": [module],
                                    "commands_run": [],
                                    "self_check_passed": True,
                                    "blockers": [],
                                    "notes": "",
                                }
                            )
                        ),
                    ]
                },
                "judge": {"1": [answer(judge_pass(task_id, 1))]},
            }
        make_project(self.root, tasks, mock, files=files)
        result = run_harness(self.root, "run", timeout=240)
        self.assertEqual(result.returncode, 0, result.stderr)
        for number in range(1, 21):
            self.assertEqual(state(self.root, f"p{number:03d}")["status"], "PASSED")
        suite = (self.root / "ai-team" / "verify" / "all.sh").read_text()
        self.assertEqual(
            sum(1 for line in suite.splitlines() if line.startswith("run_p")), 20
        )
        self.assertIn("set -euo pipefail", suite)

    def test_cost_report_matches_attempt_metadata(self):
        self._single_task_fixture()
        result = run_harness(self.root, "run")
        self.assertEqual(result.returncode, 0, result.stderr)
        cost = run_harness(self.root, "cost", "--json")
        self.assertEqual(cost.returncode, 0, cost.stderr)
        report = json.loads(cost.stdout)
        self.assertEqual(report["per_task"]["p001"]["attempts"], 1)
        meta = json.loads(
            (attempt_dir(self.root, "p001", 1) / "meta.json").read_text()
        )
        self.assertEqual(
            report["per_task"]["p001"]["tokens_in"], meta["tokens"]["in"]
        )
        self.assertEqual(
            report["per_task"]["p001"]["cost_usd"], meta["cost_usd"]
        )

    def test_replay_reruns_only_the_judge(self):
        self._single_task_fixture()
        result = run_harness(self.root, "run")
        self.assertEqual(result.returncode, 0, result.stderr)
        replay = run_harness(self.root, "replay", "p001", "--attempt", "1")
        self.assertEqual(replay.returncode, 0, replay.stderr)
        payload = json.loads(
            (attempt_dir(self.root, "p001", 1) / "verdict.replay.json").read_text()
        )
        self.assertEqual(payload["verdict"], "PASS")
        self.assertEqual(state(self.root, "p001")["attempts_used"], 1)


class AdversarialExtraTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_error_suppression_is_tampering(self):
        tasks = {
            "stage-01/p001.md": task(
                "p001",
                allowed=("verify.sh",),
                verify=[{"cmd": "bash verify.sh", "expect_exit": 0}],
                max_attempts=1,
            )
        }
        mock = {
            "p001": {
                "worker": {
                    "1": [
                        write_step("verify.sh", "#!/bin/bash\nexit 1 || true\n"),
                        final_step(
                            json.dumps(
                                {
                                    "task_id": "p001",
                                    "status": "done",
                                    "summary": "suppressed errors",
                                    "files_touched": ["verify.sh"],
                                    "commands_run": [],
                                    "self_check_passed": True,
                                    "blockers": [],
                                    "notes": "",
                                }
                            )
                        ),
                    ]
                }
            }
        }
        make_project(self.root, tasks, mock)
        result = run_harness(self.root, "run")
        self.assertEqual(result.returncode, 0, result.stderr)
        st = state(self.root, "p001")
        self.assertEqual(st["status"], "ESCALATED")
        self.assertEqual(st["last_reason_code"], "TEST_TAMPERING")
        self.assertEqual(st["attempts_used"], 1)

    def test_flaky_verification_is_not_passed(self):
        marker = Path(tempfile.gettempdir()) / f"flake-marker-{id(self)}"
        try:
            marker.unlink()
        except FileNotFoundError:
            pass
        tasks = {
            "stage-01/p001.md": task(
                "p001",
                verify=[
                    {"cmd": f"test ! -f {marker} && touch {marker}", "expect_exit": 0}
                ],
            )
        }
        mock = {
            "p001": {
                "worker": {
                    "1": [
                        write_step("marker.txt", "ok\n"),
                        final_step(
                            json.dumps(
                                {
                                    "task_id": "p001",
                                    "status": "done",
                                    "summary": "flaky",
                                    "files_touched": ["marker.txt"],
                                    "commands_run": [],
                                    "self_check_passed": True,
                                    "blockers": [],
                                    "notes": "",
                                }
                            )
                        ),
                    ]
                },
                "judge": {"1": [answer(judge_pass("p001", 1))]},
            }
        }
        from tests.support import CONFIG

        make_project(
            self.root,
            tasks,
            mock,
            config=CONFIG.replace("flake_check: false", "flake_check: true"),
        )
        result = run_harness(self.root, "run")
        self.assertEqual(result.returncode, 0, result.stderr)
        st = state(self.root, "p001")
        self.assertEqual(st["status"], "FLAKY")
        self.assertEqual(st["last_reason_code"], "FLAKY")
        escalation = (self.root / "ai-team" / "escalations" / "p001.md").read_text()
        self.assertIn("flake", escalation.lower())
        try:
            marker.unlink()
        except FileNotFoundError:
            pass


class DurabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_run_refuses_live_lock(self):
        from ai_team.lock import RunLock

        make_project(self.root, {"stage-01/p001.md": task("p001")}, {})
        lock = RunLock(self.root / "ai-team")
        lock.acquire()
        try:
            result = run_harness(self.root, "run")
            self.assertEqual(result.returncode, 1)
            self.assertIn("owns", result.stderr)
        finally:
            lock.release()

    def test_recover_resets_running_task_and_quarantines_artifacts(self):
        import socket

        from ai_team.config import load_config
        from ai_team.state import StateStore, atomic_write_json, new_task_state
        from ai_team.taskstore import parse_task

        tasks = {"stage-01/p001.md": task("p001")}
        mock = {
            "p001": {
                "worker": {"1": worker_ok("p001"), "2": worker_ok("p001")},
                "judge": {
                    "1": [answer(judge_pass("p001", 1))],
                    "2": [answer(judge_pass("p001", 2))],
                },
            }
        }
        make_project(self.root, tasks, mock)
        team = self.root / "ai-team"
        task_path = team / "tasks" / "stage-01" / "p001.md"
        parsed = parse_task(task_path)
        base = git(self.root, "rev-parse", "HEAD").strip()

        store = StateStore(team)
        st = new_task_state("p001", parsed.spec_hash, parsed.verify_hash, 3)
        st.update(
            {
                "status": "RUNNING",
                "current_attempt": 1,
                "base_commit": base,
                "branch": "task/p001",
            }
        )
        store.save(st)
        attempt = team / "runs" / "p001" / "attempt-1"
        attempt.mkdir(parents=True)
        (attempt / "prompt.md").write_text("partial\n")

        git(self.root, "checkout", "-B", "task/p001", base)
        (self.root / "workspace" / "partial.txt").write_text("partial\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-m", "partial")
        git(self.root, "checkout", "main")

        atomic_write_json(
            team / ".lock",
            {
                "pid": 999999,
                "host": socket.gethostname(),
                "started_at": "2020-01-01T00:00:00Z",
                "heartbeat_at": "2020-01-01T00:00:00Z",
            },
        )
        result = run_harness(self.root, "recover")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("quarantined", result.stdout)
        self.assertFalse((team / ".lock").exists())
        self.assertEqual(state(self.root, "p001")["status"], "PENDING")
        partials = list((team / "runs" / "p001").glob("attempt-1.partial-*"))
        self.assertEqual(len(partials), 1)
        self.assertEqual(git(self.root, "rev-parse", "--abbrev-ref", "HEAD").strip(), "main")
        self.assertEqual(git(self.root, "status", "--porcelain"), "")

        # Resume: the task runs normally and produces no duplicate attempt.
        resumed = run_harness(self.root, "run")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(state(self.root, "p001")["status"], "PASSED")
        self.assertEqual(state(self.root, "p001")["attempts_used"], 1)
