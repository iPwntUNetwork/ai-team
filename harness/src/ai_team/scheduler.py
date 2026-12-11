"""The Manager: deterministic scheduling and stage gating. No model calls."""

from __future__ import annotations

from typing import Any, Iterable

from .taskstore import TaskSet

DONE = {"PASSED", "SKIPPED"}


def status_of(states: dict[str, dict[str, Any]], task_id: str) -> str:
    state = states.get(task_id)
    return state.get("status", "PENDING") if state else "PENDING"


def eligible_tasks(
    taskset: TaskSet, states: dict[str, dict[str, Any]]
) -> list[str]:
    eligible = []
    for task in taskset:
        if status_of(states, task.id) not in ("PENDING", "READY"):
            continue
        if not all(status_of(states, dep) == "PASSED" for dep in task.depends_on):
            continue
        eligible.append(task.id)
    return sorted(eligible)


def next_task(
    taskset: TaskSet,
    states: dict[str, dict[str, Any]],
    approved_stages: Iterable[str] = (),
    stage_gates: bool = True,
) -> str | None:
    """Return the lowest-id eligible task, or None if a gate blocks or none exists."""
    approved = set(approved_stages)
    if stage_gates:
        gate = stage_gate_pending(taskset, states, approved)
        if gate is not None:
            return None
    eligible = eligible_tasks(taskset, states)
    return eligible[0] if eligible else None


def stage_gate_pending(
    taskset: TaskSet,
    states: dict[str, dict[str, Any]],
    approved_stages: Iterable[str] = (),
) -> str | None:
    """A stage boundary needs approval when the stage is done, a task in it
    requested human review, it is not approved, and unfinished work remains."""
    approved = set(approved_stages)
    stages = taskset.stages()
    for index, stage in enumerate(stages):
        stage_tasks = [task for task in taskset if task.stage == stage]
        if not stage_tasks:
            continue
        all_done = all(status_of(states, task.id) in DONE for task in stage_tasks)
        if not all_done:
            continue
        wants_review = any(task.human_review for task in stage_tasks)
        later_unfinished = any(
            status_of(states, task.id) not in DONE
            for later in stages[index + 1 :]
            for task in taskset
            if task.stage == later
        )
        if wants_review and later_unfinished and stage not in approved:
            return stage
    return None


def stage_is_complete(
    taskset: TaskSet, states: dict[str, dict[str, Any]], stage: str
) -> bool:
    return all(
        status_of(states, task.id) in DONE for task in taskset if task.stage == stage
    )


def dependents_of(taskset: TaskSet, task_id: str) -> set[str]:
    found: set[str] = set()
    frontier = {task_id}
    while frontier:
        current = frontier.pop()
        for task in taskset:
            if current in task.depends_on and task.id not in found:
                found.add(task.id)
                frontier.add(task.id)
    return found


def execution_plan(
    taskset: TaskSet, states: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    plan = []
    for task in taskset:
        plan.append(
            {
                "id": task.id,
                "title": task.title,
                "stage": task.stage,
                "status": status_of(states, task.id),
                "depends_on": list(task.depends_on),
                "human_review": task.human_review,
            }
        )
    return plan
