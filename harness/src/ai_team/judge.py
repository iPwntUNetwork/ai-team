"""Judge agent: assesses one attempt from criteria, diff and command output."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .config import Config
from .llm import LLMError, Usage, make_client
from .prompts import build_judge_prompt
from .router import ALL_CODES
from .taskstore import Task
from .worker_agent import extract_json_block

VALID_VERDICTS = {"PASS", "REISSUE", "ESCALATE"}


class JudgeError(RuntimeError):
    def __init__(self, message: str, kind: str = "harness"):
        super().__init__(message)
        self.kind = kind


@dataclass
class JudgeResult:
    verdict: dict[str, Any]
    usage: Usage
    responses: list[dict[str, Any]] = field(default_factory=list)


def run_judge(
    config: Config,
    task: Task,
    attempt: int,
    diff_text: str,
    verify_log: str,
    file_list: str,
    base_hashes: str,
) -> JudgeResult:
    system, user = build_judge_prompt(
        config, task, diff_text, verify_log, file_list, base_hashes, attempt
    )
    client = make_client(config, "judge")
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    usage = Usage()
    responses: list[dict[str, Any]] = []
    repair_used = False

    while True:
        try:
            response = client.complete(
                messages, json_mode=bool(config.defaults.get("json_mode", False))
            )
        except LLMError as exc:
            raise JudgeError(str(exc), kind="env") from exc
        usage.add(response.usage)
        responses.append(
            {
                "content": response.content,
                "usage": {"in": response.usage.tokens_in, "out": response.usage.tokens_out},
                "model": response.model,
            }
        )
        if response.tool_calls:
            raise JudgeError("Judge returned tool calls; it must return a verdict only")
        payload = extract_json_block(response.content)
        error: str | None = None
        if payload is None:
            error = "response did not contain a JSON object"
        else:
            try:
                verdict = validate_verdict(payload, task.id, attempt)
                return JudgeResult(verdict=verdict, usage=usage, responses=responses)
            except JudgeValidationError as exc:
                error = str(exc)

        if repair_used:
            raise JudgeError(f"Judge returned an invalid verdict twice: {error}")
        repair_used = True
        messages.append({"role": "assistant", "content": response.content})
        messages.append(
            {
                "role": "user",
                "content": (
                    "Your verdict JSON was invalid: "
                    + (error or "unknown error")
                    + "\nReturn the corrected fenced JSON verdict. No prose after it."
                ),
            }
        )


class JudgeValidationError(ValueError):
    pass


def validate_verdict(
    payload: dict[str, Any], task_id: str, attempt: int
) -> dict[str, Any]:
    if payload.get("task_id") != task_id:
        raise JudgeValidationError(
            f"task_id {payload.get('task_id')!r} does not match {task_id!r}"
        )
    if payload.get("attempt") != attempt:
        raise JudgeValidationError(
            f"attempt {payload.get('attempt')!r} does not match {attempt}"
        )
    verdict = str(payload.get("verdict", "")).upper()
    if verdict not in VALID_VERDICTS:
        raise JudgeValidationError(
            f"verdict must be one of {sorted(VALID_VERDICTS)}, got {payload.get('verdict')!r}"
        )
    reason_code = str(payload.get("reason_code") or "").upper()
    if verdict == "PASS":
        reason_code = "PASS"
    elif reason_code not in ALL_CODES:
        raise JudgeValidationError(
            f"unknown reason_code {payload.get('reason_code')!r}"
        )

    checks = payload.get("checks", {})
    if not isinstance(checks, dict):
        raise JudgeValidationError("checks must be an object")
    criteria = payload.get("criteria", [])
    if not isinstance(criteria, list):
        raise JudgeValidationError("criteria must be a list")
    downgrades: list[str] = []
    normalized_criteria = []
    for index, criterion in enumerate(criteria):
        if not isinstance(criterion, dict):
            raise JudgeValidationError(f"criteria[{index}] must be an object")
        text = criterion.get("criterion")
        if not isinstance(text, str) or not text.strip():
            raise JudgeValidationError(f"criteria[{index}].criterion must be a string")
        met = criterion.get("met")
        if not isinstance(met, bool):
            raise JudgeValidationError(f"criteria[{index}].met must be a boolean")
        evidence = criterion.get("evidence")
        if not isinstance(evidence, str):
            evidence = "" if evidence is None else str(evidence)
        if met and not evidence.strip():
            met = False
            downgrades.append(text)
        normalized_criteria.append(
            {"criterion": text, "met": met, "evidence": evidence}
        )

    for key in ("scope_violations", "tamper_findings"):
        value = payload.get(key, [])
        if value is None:
            payload[key] = []
        elif not isinstance(value, list):
            raise JudgeValidationError(f"{key} must be a list")

    failure = payload.get("failure")
    fix_required = payload.get("fix_required")
    if failure is not None and not isinstance(failure, str):
        raise JudgeValidationError("failure must be a string")
    if fix_required is not None and not isinstance(fix_required, str):
        raise JudgeValidationError("fix_required must be a string")

    if verdict == "PASS" and any(not item["met"] for item in normalized_criteria):
        verdict = "REISSUE"
        reason_code = "CRITERIA_UNMET"
        failure = failure or "One or more acceptance criteria were not met."
        fix_required = fix_required or "Satisfy every acceptance criterion with evidence."

    return {
        "task_id": task_id,
        "attempt": attempt,
        "verdict": verdict,
        "reason_code": reason_code,
        "checks": checks,
        "criteria": normalized_criteria,
        "failure": failure or "",
        "fix_required": fix_required or "",
        "scope_violations": payload.get("scope_violations", []),
        "tamper_findings": payload.get("tamper_findings", []),
        "evidence_downgrades": downgrades,
    }
