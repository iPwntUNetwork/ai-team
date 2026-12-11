"""Deterministic routing: reason code + attempt count -> next status."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .state import HALT_CODES, NON_CONSUMING

ENV_ERROR_LIMIT = NON_CONSUMING["ENV_ERROR"]
SCOPE_LIMIT = NON_CONSUMING["SCOPE_VIOLATION"]
HARNESS_ERROR_LIMIT = NON_CONSUMING["HARNESS_ERROR"]

CONSUMING_CODES = {
    "BUILD_FAIL",
    "LINT_FAIL",
    "TEST_FAIL",
    "ACCEPTANCE_FAIL",
    "REGRESSION_FAIL",
    "CRITERIA_UNMET",
    "MISSING_LOG",
    "TEST_TAMPERING",
    "TIMEOUT",
    "ITERATION_CAP",
    "FLAKY",
}

ALL_CODES = CONSUMING_CODES | set(NON_CONSUMING) | HALT_CODES | {
    "AMBIGUOUS_SPEC",
    "BUDGET_EXCEEDED",
    "PASS",
}


@dataclass
class RouteDecision:
    status: str
    consumes_attempt: bool
    non_consuming_code: str | None = None
    non_consuming_count: int = 0
    halt: bool = False
    reason: str = ""

    @property
    def terminal(self) -> bool:
        return self.status in ("PASSED", "ESCALATED", "SKIPPED", "FLAKY")


def route(
    verdict: str,
    reason_code: str,
    state: dict[str, Any],
    max_attempts: int,
) -> RouteDecision:
    if verdict == "PASS":
        return RouteDecision(status="PASSED", consumes_attempt=True, reason="attempt passed")

    if reason_code in HALT_CODES:
        return RouteDecision(
            status="HALT",
            consumes_attempt=False,
            halt=True,
            reason=f"{reason_code} halts the run",
        )

    if reason_code in ("AMBIGUOUS_SPEC", "BUDGET_EXCEEDED"):
        return RouteDecision(
            status="ESCALATED",
            consumes_attempt=False,
            reason=f"{reason_code} escalates immediately",
        )

    counts = state.get("non_consuming", {}) or {}

    if reason_code == "ENV_ERROR":
        count = int(counts.get("ENV_ERROR", 0)) + 1
        if count < ENV_ERROR_LIMIT:
            return RouteDecision(
                status="READY",
                consumes_attempt=False,
                non_consuming_code="ENV_ERROR",
                non_consuming_count=count,
                reason=f"environment error {count}/{ENV_ERROR_LIMIT}; retrying without consuming an attempt",
            )
        return RouteDecision(
            status="BLOCKED",
            consumes_attempt=False,
            non_consuming_code="ENV_ERROR",
            non_consuming_count=count,
            reason=f"environment error {count}/{ENV_ERROR_LIMIT}; task blocked pending human fix",
        )

    if reason_code == "SCOPE_VIOLATION":
        count = int(counts.get("SCOPE_VIOLATION", 0)) + 1
        if count < SCOPE_LIMIT:
            return RouteDecision(
                status="READY",
                consumes_attempt=False,
                non_consuming_code="SCOPE_VIOLATION",
                non_consuming_count=count,
                reason=f"scope violation {count}/{SCOPE_LIMIT}; retrying without consuming an attempt",
            )
        return RouteDecision(
            status="ESCALATED",
            consumes_attempt=False,
            non_consuming_code="SCOPE_VIOLATION",
            non_consuming_count=count,
            reason=f"scope violation {count}/{SCOPE_LIMIT}; escalating",
        )

    if reason_code == "HARNESS_ERROR":
        count = int(counts.get("HARNESS_ERROR", 0)) + 1
        if count <= HARNESS_ERROR_LIMIT:
            return RouteDecision(
                status="READY",
                consumes_attempt=False,
                non_consuming_code="HARNESS_ERROR",
                non_consuming_count=count,
                reason=f"harness error {count}/{HARNESS_ERROR_LIMIT}; retrying",
            )
        return RouteDecision(
            status="ESCALATED",
            consumes_attempt=False,
            non_consuming_code="HARNESS_ERROR",
            non_consuming_count=count,
            reason="harness error repeated; escalating",
        )

    used = int(state.get("attempts_used", 0))
    new_used = used + 1
    if new_used < max_attempts:
        return RouteDecision(
            status="READY",
            consumes_attempt=True,
            reason=f"attempt {new_used}/{max_attempts} failed; reissuing",
        )
    return RouteDecision(
        status="ESCALATED",
        consumes_attempt=True,
        reason=f"attempt {new_used}/{max_attempts} failed; attempts exhausted",
    )
