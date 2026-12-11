"""OpenAI-compatible client: retries, backoff, fallback, token accounting.

A deterministic mock provider is included so the harness can be exercised
end-to-end (and tested) with zero network calls.
"""

from __future__ import annotations

import json
import os
import random
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config, RoleConfig

RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}
TASK_ID_RE = re.compile(r"\bid:\s*(p\d{3,})\b")
ATTEMPT_RE = re.compile(r"(?im)^\s*(?:current attempt|attempt)\s*:\s*(\d+)\s*$")


class LLMError(RuntimeError):
    def __init__(self, message: str, kind: str = "env", status: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status


class MockScriptError(LLMError):
    def __init__(self, message: str):
        super().__init__(message, kind="env")


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]

    def as_message_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "function",
            "function": {
                "name": self.name,
                "arguments": json.dumps(self.arguments, sort_keys=True),
            },
        }


@dataclass
class Usage:
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0

    def add(self, other: "Usage") -> None:
        self.tokens_in += other.tokens_in
        self.tokens_out += other.tokens_out
        self.cost_usd = round(self.cost_usd + other.cost_usd, 6)


@dataclass
class LLMResponse:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    model: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


def make_client(config: Config, role_name: str) -> "LLMClient | MockLLM":
    role = config.roles[role_name]
    if config.mock or role.mock:
        return MockLLM(config, role)
    return LLMClient(config, role)


class LLMClient:
    def __init__(self, config: Config, role: RoleConfig):
        self.config = config
        self.role = role
        self.model = role.model
        self.fallback_active = False

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
        max_output_tokens: int | None = None,
    ) -> LLMResponse:
        if not self.role.base_url or not self.role.model or not self.role.api_key:
            raise LLMError(
                f"role {self.role.name} is not fully configured "
                f"(missing {', '.join(self.role.missing())})"
            )
        try:
            return self._complete_with_retries(
                messages, tools, json_mode, max_output_tokens
            )
        except LLMError:
            if self.role.fallback_model and not self.fallback_active:
                self.fallback_active = True
                self.model = self.role.fallback_model
                return self._complete_with_retries(
                    messages, tools, json_mode, max_output_tokens
                )
            raise

    def _complete_with_retries(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        json_mode: bool,
        max_output_tokens: int | None,
    ) -> LLMResponse:
        attempts = max(1, self.role.max_retries)
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                return self._request(messages, tools, json_mode, max_output_tokens)
            except LLMError as exc:
                if exc.status in (400, 401, 403, 404):
                    raise
                last_error = exc
            except Exception as exc:  # transport failures
                last_error = exc
            if attempt + 1 < attempts:
                delay = min(30.0, (2**attempt) + random.random() * 0.25)
                time.sleep(delay)
        raise LLMError(
            f"role {self.role.name}: request failed after {attempts} attempt(s): {last_error}",
            kind="env",
        )

    def _request(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        json_mode: bool,
        max_output_tokens: int | None,
    ) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.role.temperature,
            "max_tokens": max_output_tokens or self.role.max_output_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self._endpoint(),
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.role.api_key}",
                "User-Agent": "ai-team-harness/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self.role.request_timeout_seconds
            ) as response:
                raw_text = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:2000]
            except Exception:
                pass
            retryable = exc.code in RETRYABLE_STATUS
            raise LLMError(
                f"HTTP {exc.code} from {self.role.base_url}: {detail}",
                kind="env" if retryable else "fatal",
                status=exc.code,
            ) from exc
        except urllib.error.URLError as exc:
            raise LLMError(
                f"cannot reach {self.role.base_url}: {exc.reason}", kind="env"
            ) from exc
        except TimeoutError as exc:
            raise LLMError(
                f"request to {self.role.base_url} timed out", kind="env"
            ) from exc

        try:
            raw = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise LLMError(
                f"endpoint returned non-JSON response: {raw_text[:500]}", kind="env"
            ) from exc
        return self._parse_response(raw)

    def _endpoint(self) -> str:
        base = self.role.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        if base.endswith("/v1"):
            return base + "/chat/completions"
        return base + "/v1/chat/completions"

    def _parse_response(self, raw: dict[str, Any]) -> LLMResponse:
        choices = raw.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMError(f"response has no choices: {json.dumps(raw)[:500]}", kind="env")
        message = choices[0].get("message") or {}
        content = message.get("content") or ""
        if not isinstance(content, str):
            content = json.dumps(content)
        tool_calls: list[ToolCall] = []
        for index, call in enumerate(message.get("tool_calls") or []):
            function = call.get("function") or {}
            arguments = function.get("arguments") or "{}"
            if isinstance(arguments, str):
                try:
                    parsed = json.loads(arguments)
                except json.JSONDecodeError:
                    parsed = {"_raw": arguments}
            elif isinstance(arguments, dict):
                parsed = arguments
            else:
                parsed = {}
            tool_calls.append(
                ToolCall(
                    id=str(call.get("id") or f"call_{index}"),
                    name=str(function.get("name") or ""),
                    arguments=parsed,
                )
            )
        usage_raw = raw.get("usage") or {}
        tokens_in = int(usage_raw.get("prompt_tokens") or _estimate_tokens(messages_text(raw)))
        tokens_out = int(usage_raw.get("completion_tokens") or (len(content) // 4))
        usage = Usage(
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=self.config.cost_for(self.model, tokens_in, tokens_out),
        )
        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            usage=usage,
            model=str(raw.get("model") or self.model),
            raw=raw,
        )


def messages_text(raw: dict[str, Any]) -> str:
    try:
        return json.dumps(raw.get("messages", ""))
    except TypeError:
        return ""


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


class MockLLM:
    """Scripted provider used for tests and offline demos.

    Script format::

        {
          "p001": {
            "worker": [
              {"tool_calls": [{"name": "write", "arguments": {"path": "...", "content": "..."}}]},
              {"content": "```json\\n{...worker report...}\\n```"}
            ],
            "judge": [{"content": "```json\\n{...verdict...}\\n```"}]
          }
        }
    """

    def __init__(self, config: Config, role: RoleConfig):
        self.config = config
        self.role = role
        script = os.environ.get("HARNESS_MOCK_SCRIPT")
        self.script_path = Path(script) if script else config.root / "harness" / "mock_script.json"
        try:
            self.script = json.loads(self.script_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise MockScriptError(
                f"mock provider cannot load {self.script_path}: {exc}"
            ) from exc
        self.counters: dict[tuple[str, str], int] = {}

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
        max_output_tokens: int | None = None,
    ) -> LLMResponse:
        text = "\n".join(
            str(message.get("content", "")) for message in messages if isinstance(message, dict)
        )
        role = self.role.name
        match = TASK_ID_RE.search(text)
        # The planner is a single ongoing conversation, not a per-task call.
        task_id = "default" if role == "planner" else (match.group(1) if match else "default")
        attempt_match = ATTEMPT_RE.search(text)
        attempt = int(attempt_match.group(1)) if attempt_match else 1
        key = (task_id, role, attempt)
        index = self.counters.get(key, 0)
        task_script = self.script.get(task_id) or self.script.get("default") or {}
        role_script = task_script.get(role)
        if isinstance(role_script, dict):
            steps = role_script.get(str(attempt), role_script.get("steps"))
        else:
            steps = role_script
        if not isinstance(steps, list) or index >= len(steps):
            raise MockScriptError(
                f"mock script {self.script_path} has no step {index} for "
                f"task {task_id!r} role {role!r} attempt {attempt}"
            )
        self.counters[key] = index + 1
        step = steps[index]
        if not isinstance(step, dict):
            raise MockScriptError(f"mock step {task_id}/{role}/{index} must be an object")
        if step.get("error"):
            raise LLMError(str(step["error"]), kind=str(step.get("kind", "env")))
        content = step.get("content", "")
        tool_calls = []
        for call_index, call in enumerate(step.get("tool_calls") or []):
            if not isinstance(call, dict):
                continue
            tool_calls.append(
                ToolCall(
                    id=str(call.get("id") or f"mock_{task_id}_{role}_{index}_{call_index}"),
                    name=str(call.get("name") or ""),
                    arguments=dict(call.get("arguments") or {}),
                )
            )
        tokens_in = int(step.get("tokens_in", 120))
        tokens_out = int(step.get("tokens_out", 60))
        model = f"mock-{role}"
        return LLMResponse(
            content=str(content),
            tool_calls=tool_calls,
            usage=Usage(
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cost_usd=self.config.cost_for(model, tokens_in, tokens_out),
            ),
            model=model,
            raw={"mock": True, "task_id": task_id, "role": role, "step": index},
        )
