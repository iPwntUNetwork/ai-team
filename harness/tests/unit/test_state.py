import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_team.state import (
    StateError,
    StateStore,
    atomic_write_json,
    compute_rollup,
    new_task_state,
)


class StateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = StateStore(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_roundtrip(self):
        state = new_task_state("p001", "sha256:a", "sha256:b", 3)
        self.store.save(state)
        loaded = self.store.load("p001")
        self.assertEqual(loaded, state)
        self.assertEqual(loaded["status"], "PENDING")

    def test_atomic_write_keeps_previous_file_on_failure(self):
        path = self.root / "state" / "x.json"
        atomic_write_json(path, {"version": 1})
        with mock.patch("ai_team.state.os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                atomic_write_json(path, {"version": 2})
        self.assertEqual(json.loads(path.read_text()), {"version": 1})
        leftovers = [item.name for item in path.parent.iterdir() if item.name != "x.json"]
        self.assertEqual(leftovers, [])

    def test_invalid_status_rejected(self):
        state = new_task_state("p001", "sha256:a", "sha256:b", 3)
        state["status"] = "DONE"
        with self.assertRaises(StateError):
            self.store.save(state)

    def test_run_state_roundtrip(self):
        run = self.store.load_run_state()
        self.assertEqual(run["approved_stages"], [])
        run["approved_stages"].append("stage-01")
        run["pending_gate"] = "stage-02"
        self.store.save_run_state(run)
        again = self.store.load_run_state()
        self.assertEqual(again["approved_stages"], ["stage-01"])
        self.assertEqual(again["pending_gate"], "stage-02")

    def test_rollup(self):
        one = new_task_state("p001", "a", "b", 3)
        one["status"] = "PASSED"
        one["totals"] = {"tokens_in": 10, "tokens_out": 5, "cost_usd": 0.5, "wall_seconds": 3}
        two = new_task_state("p002", "a", "b", 3)
        two["status"] = "PENDING"
        rollup = compute_rollup([one, two])
        self.assertEqual(rollup["tasks"], 2)
        self.assertEqual(rollup["statuses"]["PASSED"], 1)
        self.assertEqual(rollup["tokens_in"], 10)
        self.assertEqual(rollup["cost_usd"], 0.5)


if __name__ == "__main__":
    unittest.main()
