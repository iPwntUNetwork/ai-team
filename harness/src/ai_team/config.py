"""Layered configuration: base.yaml -> environment -> .env (local only)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import miniyaml


class ConfigError(ValueError):
    pass


BUILTIN_DEFAULTS: dict[str, Any] = {
    "defaults": {
        "api_style": "openai",
        "temperature": 0.2,
        "max_output_tokens": 8192,
        "request_timeout_seconds": 300,
        "max_retries": 3,
        "retry_backoff": "exponential",
        "json_mode": False,
        "mock": False,
    },
    "roles": {
        "worker": {
            "base_url": "${WORKER_BASE_URL}",
            "api_key": "${WORKER_API_KEY}",
            "model": "${WORKER_MODEL}",
            "fallback_model": "${WORKER_FALLBACK_MODEL}",
            "temperature": 0.2,
            "max_iterations": 60,
        },
        "judge": {
            "base_url": "${JUDGE_BASE_URL}",
            "api_key": "${JUDGE_API_KEY}",
            "model": "${JUDGE_MODEL}",
            "fallback_model": "${JUDGE_FALLBACK_MODEL}",
            "temperature": 0.0,
            "max_iterations": 20,
        },
        "planner": {
            "base_url": "${PLANNER_BASE_URL}",
            "api_key": "${PLANNER_API_KEY}",
            "model": "${PLANNER_MODEL}",
            "fallback_model": "${PLANNER_FALLBACK_MODEL}",
            "temperature": 0.4,
            "max_iterations": 20,
            "max_output_tokens": 16384,
        },
    },
    "run": {
        "workspace": "./workspace",
        "team_dir": "./ai-team",
        "integration_branch": "main",
        "max_attempts_default": 3,
        "task_timeout_seconds": 900,
        "max_total_cost_usd": 50,
        "max_wall_clock_hours": 12,
        "on_escalation": "halt_stage",
        "flake_check": True,
        "git": {"commit_per_attempt": True, "reset_on_reissue": True},
    },
    "pricing": {},
}

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


@dataclass
class RoleConfig:
    name: str
    base_url: str
    api_key: str
    model: str
    fallback_model: str = ""
    temperature: float = 0.2
    max_iterations: int = 60
    max_output_tokens: int = 8192
    request_timeout_seconds: int = 300
    max_retries: int = 3
    json_mode: bool = False
    mock: bool = False

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.model and self.api_key)

    def missing(self) -> list[str]:
        missing = []
        if not self.base_url:
            missing.append("base_url")
        if not self.model:
            missing.append("model")
        if not self.api_key:
            missing.append("api_key")
        return missing


@dataclass
class RunConfig:
    workspace: Path
    team_dir: Path
    integration_branch: str = "main"
    max_attempts_default: int = 3
    task_timeout_seconds: int = 900
    max_total_cost_usd: float = 50.0
    max_wall_clock_hours: float = 12.0
    on_escalation: str = "halt_stage"
    flake_check: bool = True
    commit_per_attempt: bool = True
    reset_on_reissue: bool = True


@dataclass
class Config:
    root: Path
    config_path: Path | None
    raw: dict[str, Any]
    roles: dict[str, RoleConfig]
    run: RunConfig
    defaults: dict[str, Any] = field(default_factory=dict)
    pricing: dict[str, Any] = field(default_factory=dict)

    @property
    def prompts_dir(self) -> Path:
        candidate = self.root / "harness" / "prompts"
        if candidate.is_dir():
            return candidate
        return Path(__file__).resolve().parent.parent.parent / "prompts"

    @property
    def mock(self) -> bool:
        return bool(self.defaults.get("mock"))

    def price_for(self, model: str) -> tuple[float, float]:
        entry = self.pricing.get(model) or {}
        try:
            return (
                float(entry.get("input_per_mtok", 0.0)),
                float(entry.get("output_per_mtok", 0.0)),
            )
        except (TypeError, ValueError):
            return (0.0, 0.0)

    def cost_for(self, model: str, tokens_in: int, tokens_out: int) -> float:
        inp, out = self.price_for(model)
        return round((tokens_in / 1_000_000.0) * inp + (tokens_out / 1_000_000.0) * out, 6)

    def validate_roles(self, names: tuple[str, ...] | None = None) -> None:
        if self.mock:
            return
        selected = names or tuple(self.roles)
        problems = []
        for name in selected:
            role = self.roles.get(name)
            if role is None:
                problems.append(f"roles.{name}: not configured")
                continue
            if role.mock:
                continue
            missing = role.missing()
            if missing:
                problems.append(f"roles.{name}: missing {', '.join(missing)}")
        if problems:
            raise ConfigError(
                "model configuration incomplete:\n  "
                + "\n  ".join(problems)
                + "\nSet the environment variables or edit config/base.yaml."
            )


def find_project_root(start: Path | None = None, explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_root = os.environ.get("HARNESS_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    current = (start or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if (candidate / "harness" / "config" / "base.yaml").is_file():
            return candidate
        if (candidate / "ai-team" / "AGENTS.md").is_file():
            return candidate
    return current


def load_config(
    config_path: str | Path | None = None,
    root: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> Config:
    environment = dict(os.environ if env is None else env)
    project_root = find_project_root(explicit=root)
    path = _resolve_config_path(config_path, project_root, environment)
    if path is not None:
        _load_dotenv(path.parent / ".env", environment, override=False)
    _load_dotenv(project_root / ".env", environment, override=False)

    raw: dict[str, Any] = {}
    if path is not None and path.is_file():
        try:
            import_path = path.read_text(encoding="utf-8")
            loaded = miniyaml.load(import_path)
        except (OSError, miniyaml.MiniYamlError) as exc:
            raise ConfigError(f"cannot load {path}: {exc}") from exc
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict):
            raise ConfigError(f"{path}: top level must be a mapping")
        raw = loaded
    elif path is not None:
        raise ConfigError(f"config file not found: {path}")

    merged = _deep_merge(BUILTIN_DEFAULTS, raw)
    merged = _expand_env(merged, environment)
    _apply_env_overrides(merged, environment)

    defaults = merged.get("defaults", {})
    if environment.get("HARNESS_MOCK") not in (None, "", "0", "false", "False"):
        defaults["mock"] = True
    defaults.setdefault("mock", False)

    roles: dict[str, RoleConfig] = {}
    for name in ("worker", "judge", "planner"):
        role_raw = merged.get("roles", {}).get(name, {})
        roles[name] = _build_role(name, role_raw, defaults)

    # The planner is a conversational authoring helper. When it has no
    # dedicated endpoint configured, reuse the Worker's endpoint/model.
    worker = roles.get("worker")
    planner = roles.get("planner")
    if worker is not None and planner is not None:
        for field_name in ("base_url", "api_key", "model", "fallback_model"):
            if not getattr(planner, field_name):
                setattr(planner, field_name, getattr(worker, field_name))

    run_raw = merged.get("run", {})
    git_raw = run_raw.get("git", {}) or {}
    workspace = _resolve_path(project_root, str(run_raw.get("workspace", "./workspace")))
    team_dir = _resolve_path(project_root, str(run_raw.get("team_dir", "./ai-team")))
    run = RunConfig(
        workspace=workspace,
        team_dir=team_dir,
        integration_branch=str(run_raw.get("integration_branch", "main")),
        max_attempts_default=_as_int(run_raw.get("max_attempts_default", 3), 3),
        task_timeout_seconds=_as_int(run_raw.get("task_timeout_seconds", 900), 900),
        max_total_cost_usd=_as_float(run_raw.get("max_total_cost_usd", 50), 50.0),
        max_wall_clock_hours=_as_float(run_raw.get("max_wall_clock_hours", 12), 12.0),
        on_escalation=str(run_raw.get("on_escalation", "halt_stage")),
        flake_check=_as_bool(run_raw.get("flake_check", True)),
        commit_per_attempt=_as_bool(git_raw.get("commit_per_attempt", True)),
        reset_on_reissue=_as_bool(git_raw.get("reset_on_reissue", True)),
    )
    if run.on_escalation not in ("halt_stage", "halt_run", "continue"):
        raise ConfigError(
            "run.on_escalation must be one of halt_stage, halt_run, continue"
        )
    if run.max_attempts_default < 1:
        raise ConfigError("run.max_attempts_default must be >= 1")

    cfg = Config(
        root=project_root,
        config_path=path,
        raw=merged,
        roles=roles,
        run=run,
        defaults=defaults,
        pricing=merged.get("pricing", {}) or {},
    )
    return cfg


def _resolve_config_path(
    config_path: str | Path | None, root: Path, env: dict[str, str]
) -> Path | None:
    explicit = config_path or env.get("HARNESS_CONFIG")
    if explicit:
        return Path(explicit).expanduser().resolve()
    candidates = [
        root / "harness" / "config" / "base.yaml",
        root / "config" / "base.yaml",
        Path(__file__).resolve().parent.parent.parent / "config" / "base.yaml",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def _build_role(name: str, raw: dict[str, Any], defaults: dict[str, Any]) -> RoleConfig:
    def pick(key: str, default: Any) -> Any:
        return raw.get(key, defaults.get(key, default))

    return RoleConfig(
        name=name,
        base_url=str(pick("base_url", "") or ""),
        api_key=str(pick("api_key", "") or ""),
        model=str(pick("model", "") or ""),
        fallback_model=str(pick("fallback_model", "") or ""),
        temperature=_as_float(pick("temperature", 0.2), 0.2),
        max_iterations=_as_int(pick("max_iterations", 60), 60),
        max_output_tokens=_as_int(pick("max_output_tokens", 8192), 8192),
        request_timeout_seconds=_as_int(pick("request_timeout_seconds", 300), 300),
        max_retries=_as_int(pick("max_retries", 3), 3),
        json_mode=_as_bool(pick("json_mode", False)),
        mock=_as_bool(pick("mock", False)) or _as_bool(defaults.get("mock", False)),
    )


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _expand_env(value: Any, env: dict[str, str]) -> Any:
    if isinstance(value, dict):
        return {key: _expand_env(item, env) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env(item, env) for item in value]
    if isinstance(value, str):
        def replace(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            found = env.get(name)
            if found is None:
                return default if default is not None else ""
            return found

        return _ENV_PATTERN.sub(replace, value)
    return value


def _apply_env_overrides(config: dict[str, Any], env: dict[str, str]) -> None:
    run = config.setdefault("run", {})
    defaults = config.setdefault("defaults", {})
    mapping = {
        "HARNESS_WORKSPACE": (run, "workspace", str),
        "HARNESS_TEAM_DIR": (run, "team_dir", str),
        "HARNESS_INTEGRATION_BRANCH": (run, "integration_branch", str),
        "HARNESS_MAX_ATTEMPTS_DEFAULT": (run, "max_attempts_default", int),
        "HARNESS_TASK_TIMEOUT_SECONDS": (run, "task_timeout_seconds", int),
        "HARNESS_MAX_TOTAL_COST_USD": (run, "max_total_cost_usd", float),
        "HARNESS_MAX_WALL_CLOCK_HOURS": (run, "max_wall_clock_hours", float),
        "HARNESS_ON_ESCALATION": (run, "on_escalation", str),
        "HARNESS_FLAKE_CHECK": (run, "flake_check", bool),
        "HARNESS_MOCK": (defaults, "mock", bool),
        "HARNESS_JSON_MODE": (defaults, "json_mode", bool),
    }
    for env_name, (target, key, caster) in mapping.items():
        if env_name not in env:
            continue
        raw = env[env_name]
        if caster is bool:
            target[key] = raw not in ("", "0", "false", "False", "no", "off")
        elif caster is int:
            try:
                target[key] = int(raw)
            except ValueError:
                raise ConfigError(f"{env_name} must be an integer, got {raw!r}")
        elif caster is float:
            try:
                target[key] = float(raw)
            except ValueError:
                raise ConfigError(f"{env_name} must be a number, got {raw!r}")
        else:
            target[key] = raw

    for role in ("worker", "judge", "planner"):
        role_cfg = config.setdefault("roles", {}).setdefault(role, {})
        for key, env_key in (
            ("base_url", f"{role.upper()}_BASE_URL"),
            ("api_key", f"{role.upper()}_API_KEY"),
            ("model", f"{role.upper()}_MODEL"),
            ("fallback_model", f"{role.upper()}_FALLBACK_MODEL"),
        ):
            if env_key in env:
                role_cfg[key] = env[env_key]
        if "HARNESS_MOCK" in env:
            role_cfg["mock"] = env["HARNESS_MOCK"] not in ("", "0", "false", "False")


def _load_dotenv(path: Path, env: dict[str, str], override: bool) -> None:
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and (override or key not in env):
            env[key] = value


def _resolve_path(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in ("1", "true", "yes", "on")
    return bool(value)
