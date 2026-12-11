import tempfile
import unittest
from pathlib import Path

from ai_team.config import ConfigError, load_config

BASE = """defaults:
  mock: false
  max_input_tokens: 100
roles:
  worker:
    base_url: ${WORKER_BASE_URL}
    api_key: ${WORKER_API_KEY}
    model: ${WORKER_MODEL}
    fallback_model: ${WORKER_FALLBACK_MODEL}
    temperature: 0.2
    max_iterations: 60
  judge:
    base_url: ${JUDGE_BASE_URL}
    api_key: ${JUDGE_API_KEY}
    model: ${JUDGE_MODEL}
    temperature: 0.0
    max_iterations: 20
run:
  workspace: ./workspace
  team_dir: ./ai-team
  integration_branch: main
  on_escalation: halt_stage
  flake_check: true
pricing:
  m1:
    input_per_mtok: 1.0
    output_per_mtok: 2.0
"""


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "harness" / "config").mkdir(parents=True)
        self.path = self.root / "harness" / "config" / "base.yaml"
        self.path.write_text(BASE, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_env_expansion_and_paths(self):
        env = {
            "WORKER_BASE_URL": "http://w/v1",
            "WORKER_API_KEY": "wk",
            "WORKER_MODEL": "m1",
            "JUDGE_BASE_URL": "http://j/v1",
            "JUDGE_API_KEY": "jk",
            "JUDGE_MODEL": "m2",
        }
        cfg = load_config(self.path, root=self.root, env=env)
        self.assertEqual(cfg.roles["worker"].model, "m1")
        self.assertEqual(cfg.roles["judge"].api_key, "jk")
        self.assertEqual(cfg.run.workspace, (self.root / "workspace").resolve())
        self.assertEqual(cfg.run.team_dir, (self.root / "ai-team").resolve())
        self.assertEqual(cfg.defaults["max_input_tokens"], 100)
        self.assertAlmostEqual(cfg.cost_for("m1", 1_000_000, 500_000), 2.0)

    def test_missing_env_leaves_empty_strings(self):
        cfg = load_config(self.path, root=self.root, env={})
        self.assertEqual(cfg.roles["worker"].base_url, "")
        self.assertEqual(cfg.roles["worker"].missing(), ["base_url", "model", "api_key"])
        with self.assertRaises(ConfigError):
            cfg.validate_roles()

    def test_dotenv_does_not_override_real_environment(self):
        (self.root / "harness" / "config" / ".env").write_text(
            "WORKER_MODEL=from-dotenv\nWORKER_API_KEY=dotenv-key\n", encoding="utf-8"
        )
        env = {"WORKER_MODEL": "from-env"}
        cfg = load_config(self.path, root=self.root, env=env)
        self.assertEqual(cfg.roles["worker"].model, "from-env")
        self.assertEqual(cfg.roles["worker"].api_key, "dotenv-key")

    def test_harness_env_overrides(self):
        env = {
            "HARNESS_INTEGRATION_BRANCH": "trunk",
            "HARNESS_MAX_ATTEMPTS_DEFAULT": "7",
            "HARNESS_MAX_TOTAL_COST_USD": "12.5",
            "HARNESS_ON_ESCALATION": "continue",
            "HARNESS_FLAKE_CHECK": "false",
            "HARNESS_MOCK": "1",
        }
        cfg = load_config(self.path, root=self.root, env=env)
        self.assertEqual(cfg.run.integration_branch, "trunk")
        self.assertEqual(cfg.run.max_attempts_default, 7)
        self.assertEqual(cfg.run.max_total_cost_usd, 12.5)
        self.assertEqual(cfg.run.on_escalation, "continue")
        self.assertFalse(cfg.run.flake_check)
        self.assertTrue(cfg.mock)

    def test_invalid_escalation_policy_rejected(self):
        self.path.write_text(BASE.replace("halt_stage", "explode"), encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(self.path, root=self.root, env={})

    def test_missing_config_explicit_fails(self):
        with self.assertRaises(ConfigError):
            load_config(self.root / "nope.yaml", root=self.root, env={})


if __name__ == "__main__":
    unittest.main()
