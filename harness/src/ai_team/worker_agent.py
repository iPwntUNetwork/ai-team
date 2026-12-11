"""Worker agent loop. Runs in a child process so the harness can enforce a hard
wall-clock limit with SIGKILL."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from .config import ConfigError, load_config
from .llm import LLMError, MockScriptError, Usage, make_client
from .prompts import parse_full_prompt
from .state import atomic_write_json
from .tools import TOOL_DEFINITIONS, WorkspaceTools

VALID_REPORT_STATUSES = {"done", "blocked"}


class ReportError(ValueError):
    pass


def extract_json_block(text: str) -> dict[str, Any] | None:
    import re

    blocks = re.findall(r"```(?:json)?\s*\n(.*?)```", text, re.DOTALL)
    candidates = blocks + [text]
    for candidate in reversed(candidates):
        candidate = candidate.strip()
        if not candidate.startswith("{"):
            continue
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def validate_report(payload: dict[str, Any], task_id: str) -> dict[str, Any]:
    if payload.get("task_id") != task_id:
        raise ReportError(
            f"report task_id {payload.get('task_id')!r} does not match {task_id!r}"
        )
    status = payload.get("status")
    if status not in VALID_REPORT_STATUSES:
        raise ReportError(f"report status must be one of {sorted(VALID_REPORT_STATUSES)}")
    if not isinstance(payload.get("summary"), str) or not payload["summary"].strip():
        raise ReportError("report summary must be a non-empty string")
    for key in ("files_touched", "commands_run", "blockers"):
        if not isinstance(payload.get(key, []), list):
            raise ReportError(f"report {key} must be a list")
    for index, command in enumerate(payload.get("commands_run", [])):
        if not isinstance(command, dict) or "cmd" not in command or "exit" not in command:
            raise ReportError(
                f"report commands_run[{index}] must be {{cmd, exit}}"
            )
        if isinstance(command["exit"], bool) or not isinstance(command["exit"], int):
            raise ReportError(f"report commands_run[{index}].exit must be an integer")
    if not isinstance(payload.get("self_check_passed"), bool):
        raise ReportError("report self_check_passed must be a boolean")
    if not isinstance(payload.get("notes", ""), str):
        raise ReportError("report notes must be a string")
    return payload


def run_loop(
    client: Any,
    tools: WorkspaceTools,
    system: str,
    user: str,
    task_id: str,
    max_iterations: int,
    max_tokens: int,
    deadline_seconds: float,
) -> dict[str, Any]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    usage = Usage()
    iterations = 0
    repair_used = False
    responses: list[dict[str, Any]] = []
    tool_events: list[dict[str, Any]] = []
    started = time.monotonic()

    while iterations < max_iterations:
        if time.monotonic() - started > deadline_seconds:
            return _result(
                False,
                "timeout",
                "worker exceeded its internal deadline",
                iterations,
                usage,
                responses,
                tool_events,
            )
        if usage.tokens_in + usage.tokens_out >= max_tokens:
            return _result(
                False,
                "budget_exceeded",
                f"token budget {max_tokens} exhausted",
                iterations,
                usage,
                responses,
                tool_events,
            )
        iterations += 1
        try:
            response = client.complete(messages, tools=TOOL_DEFINITIONS)
        except MockScriptError as exc:
            return _result(
                False, "harness_error", str(exc), iterations, usage, responses, tool_events
            )
        except LLMError as exc:
            return _result(
                False, "llm_error", str(exc), iterations, usage, responses, tool_events
            )
        usage.add(response.usage)
        responses.append(
            {
                "content": response.content,
                "tool_calls": [
                    {"id": call.id, "name": call.name, "arguments": call.arguments}
                    for call in response.tool_calls
                ],
                "usage": {
                    "in": response.usage.tokens_in,
                    "out": response.usage.tokens_out,
                },
                "model": response.model,
            }
        )

        assistant_message: dict[str, Any] = {
            "role": "assistant",
            "content": response.content or None,
        }
        if response.tool_calls:
            assistant_message["tool_calls"] = [
                call.as_message_dict() for call in response.tool_calls
            ]
        messages.append(assistant_message)

        if response.tool_calls:
            if response.content:
                pass
            for call in response.tool_calls:
                output = tools.dispatch(call.name, call.arguments)
                tool_events.append(
                    {
                        "iteration": iterations,
                        "tool": call.name,
                        "arguments": _summarize_arguments(call.arguments),
                        "exit": _bash_exit(output),
                    }
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "name": call.name,
                        "content": output,
                    }
                )
            continue

        if not response.content.strip():
            if repair_used:
                return _result(
                    False,
                    "invalid_report",
                    "model returned an empty final response twice",
                    iterations,
                    usage,
                    responses,
                    tool_events,
                )
            repair_used = True
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Your final response was empty. Return the fenced JSON "
                        "worker report exactly as specified, with no prose after it."
                    ),
                }
            )
            continue

        payload = extract_json_block(response.content)
        if payload is None:
            error = "final response did not contain a JSON object"
        else:
            try:
                report = validate_report(payload, task_id)
                return _result(
                    True,
                    None,
                    None,
                    iterations,
                    usage,
                    responses,
                    tool_events,
                    report=report,
                )
            except ReportError as exc:
                error = str(exc)
        if repair_used:
            return _result(
                False,
                "invalid_report",
                error,
                iterations,
                usage,
                responses,
                tool_events,
                last_content=response.content,
            )
        repair_used = True
        messages.append(
            {
                "role": "user",
                "content": (
                    "Your final JSON block was invalid: "
                    + error
                    + "\nReturn the corrected fenced JSON worker report. "
                    "No prose after it."
                ),
            }
        )

    return _result(
        False,
        "iteration_cap",
        f"iteration cap {max_iterations} reached",
        iterations,
        usage,
        responses,
        tool_events,
    )


def _result(
    ok: bool,
    error_kind: str | None,
    error: str | None,
    iterations: int,
    usage: Usage,
    responses: list[dict[str, Any]],
    tool_events: list[dict[str, Any]],
    report: dict[str, Any] | None = None,
    last_content: str | None = None,
) -> dict[str, Any]:
    return {
        "ok": ok,
        "report": report,
        "error_kind": error_kind,
        "error": error,
        "iterations": iterations,
        "usage": {
            "tokens_in": usage.tokens_in,
            "tokens_out": usage.tokens_out,
            "cost_usd": usage.cost_usd,
        },
        "responses": responses,
        "tool_events": tool_events,
        "last_content": last_content,
    }


def _summarize_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for key, value in arguments.items():
        if isinstance(value, str) and len(value) > 300:
            summary[key] = value[:300] + "…"
        else:
            summary[key] = value
    return summary


def _bash_exit(output: str) -> int | None:
    if not output.startswith("exit: "):
        return None
    try:
        return int(output.splitlines()[0].split(":", 1)[1].strip())
    except (IndexError, ValueError):
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ai-team worker agent")
    parser.add_argument("--config", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--result", required=True)
    parser.add_argument("--deadline-seconds", type=float, default=840.0)
    parser.add_argument("--max-tokens", type=int, default=200000)
    args = parser.parse_args(argv)

    result_path = Path(args.result)
    try:
        config = load_config(args.config, root=args.root)
        role = config.roles["worker"]
        prompt_text = Path(args.prompt).read_text(encoding="utf-8")
        system, user = parse_full_prompt(prompt_text)
        client = make_client(config, "worker")
        tools = WorkspaceTools(Path(args.workspace))
        result = run_loop(
            client,
            tools,
            system,
            user,
            args.task_id,
            role.max_iterations,
            args.max_tokens,
            args.deadline_seconds,
        )
    except (ConfigError, FileNotFoundError, ValueError, OSError) as exc:
        result = {
            "ok": False,
            "report": None,
            "error_kind": "harness_error",
            "error": f"worker agent failed to start: {exc}",
            "iterations": 0,
            "usage": {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0},
            "responses": [],
            "tool_events": [],
            "last_content": None,
        }
    atomic_write_json(result_path, result)
    if result.get("report"):
        print(json.dumps(result["report"], indent=2))
    else:
        print(
            f"worker agent failed ({result.get('error_kind')}): {result.get('error')}",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
