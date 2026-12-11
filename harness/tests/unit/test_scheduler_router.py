import unittest
from pathlib import Path

from ai_team.router import route
from ai_team.scheduler import next_task, stage_gate_pending
from ai_team.state import new_task_state
from ai_team.taskstore import Task, TaskSet, VerifyCommand


def make_task(task_id, stage, deps=(), human_review=False):
    return Task(
        id=task_id,
        title=f"Task {task_id}",
        stage=stage,
        depends_on=list(deps),
        allowed_paths=["**"],
        verify=[VerifyCommand(cmd="true", expect_exit=0)],
        body="## Context\n\nx\n",
        path=Path(f"/tmp/{task_id}.md"),
        spec_hash="sha256:a",
        verify_hash="sha256:b",
        human_review=human_review,
    )


def make_set(*tasks):
    return TaskSet(tasks={task.id: task for task in tasks}, order=[task.id for task in tasks])


def states_for(taskset, **overrides):
    states = {}
    for task in taskset:
        state = new_task_state(task.id, "sha256:a", "sha256:b", 3)
        state["status"] = overrides.get(task.id, "PENDING")
        states[task.id] = state
    return states


class SchedulerTests(unittest.TestCase):
    def test_lowest_id_eligible_with_dependencies(self):
        taskset = make_set(
            make_task("p002", "s1", deps=["p001"]),
            make_task("p001", "s1"),
            make_task("p003", "s2", deps=["p002"]),
        )
        states = states_for(taskset)
        self.assertEqual(next_task(taskset, states), "p001")
        states["p001"]["status"] = "PASSED"
        self.assertEqual(next_task(taskset, states), "p002")
        states["p002"]["status"] = "ESCALATED"
        self.assertIsNone(next_task(taskset, states))

    def test_ready_is_eligible(self):
        taskset = make_set(make_task("p001", "s1"))
        states = states_for(taskset, p001="READY")
        self.assertEqual(next_task(taskset, states), "p001")

    def test_stage_gate_blocks_later_stage(self):
        taskset = make_set(
            make_task("p001", "stage-01", human_review=True),
            make_task("p002", "stage-02"),
        )
        states = states_for(taskset)
        states["p001"]["status"] = "PASSED"
        self.assertEqual(stage_gate_pending(taskset, states), "stage-01")
        self.assertIsNone(next_task(taskset, states))
        self.assertEqual(
            next_task(taskset, states, approved_stages=["stage-01"]), "p002"
        )

    def test_no_gate_when_no_later_work(self):
        taskset = make_set(make_task("p001", "stage-01", human_review=True))
        states = states_for(taskset)
        states["p001"]["status"] = "PASSED"
        self.assertIsNone(stage_gate_pending(taskset, states))


class RouterTests(unittest.TestCase):
    def state(self, used=0, counts=None):
        state = new_task_state("p001", "a", "b", 3)
        state["attempts_used"] = used
        state["non_consuming"] = dict(counts or {})
        return state

    def test_pass(self):
        decision = route("PASS", "PASS", self.state(), 3)
        self.assertEqual(decision.status, "PASSED")
        self.assertTrue(decision.consumes_attempt)

    def test_consuming_failure_reissues_then_escalates(self):
        state = self.state(used=0)
        self.assertEqual(route("REISSUE", "TEST_FAIL", state, 3).status, "READY")
        state = self.state(used=2)
        self.assertEqual(route("REISSUE", "TEST_FAIL", state, 3).status, "ESCALATED")

    def test_scope_violation_does_not_consume(self):
        decision = route("REISSUE", "SCOPE_VIOLATION", self.state(), 3)
        self.assertEqual(decision.status, "READY")
        self.assertFalse(decision.consumes_attempt)
        self.assertEqual(decision.non_consuming_count, 1)

    def test_scope_violation_escalates_after_two(self):
        decision = route(
            "REISSUE", "SCOPE_VIOLATION", self.state(counts={"SCOPE_VIOLATION": 1}), 3
        )
        self.assertEqual(decision.status, "ESCALATED")
        self.assertFalse(decision.consumes_attempt)

    def test_env_error_blocks_after_three(self):
        self.assertEqual(route("REISSUE", "ENV_ERROR", self.state(), 3).status, "READY")
        self.assertEqual(
            route("REISSUE", "ENV_ERROR", self.state(counts={"ENV_ERROR": 1}), 3).status,
            "READY",
        )
        decision = route(
            "REISSUE", "ENV_ERROR", self.state(counts={"ENV_ERROR": 2}), 3
        )
        self.assertEqual(decision.status, "BLOCKED")
        self.assertFalse(decision.consumes_attempt)

    def test_ambiguous_spec_escalates_immediately(self):
        decision = route("ESCALATE", "AMBIGUOUS_SPEC", self.state(), 3)
        self.assertEqual(decision.status, "ESCALATED")
        self.assertFalse(decision.consumes_attempt)

    def test_halt_codes(self):
        decision = route("REISSUE", "SPEC_MUTATED", self.state(), 3)
        self.assertTrue(decision.halt)
        self.assertEqual(decision.status, "HALT")

    def test_budget_escalates(self):
        decision = route("ESCALATE", "BUDGET_EXCEEDED", self.state(), 3)
        self.assertEqual(decision.status, "ESCALATED")


if __name__ == "__main__":
    unittest.main()
