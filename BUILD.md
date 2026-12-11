# BUILD.md — Agentic Coding Harness

**Version** 2.0 · **Date** 11 December 2026 · **Status** Ready for engineering
**Audience** The coding team building the harness
**Supersedes** v1.0 spec + review (the review's P0/P1 findings are implemented here, not restated)

---

## 0. How to use this document

This is the single handover document. It is written so that an engineer who has never spoken to the author can build the system from it.

- **§1–§2** are the contract with the product owner. Read before writing code.
- **§3–§9** are the design. This is the bulk of the work.
- **§10–§12** are the operational surface (CLI, observability, config).
- **§13** is the delivery plan. Build in milestone order; each milestone has acceptance tests that must pass before the next starts.
- **§14** lists decisions the owner still has to make. Defaults are given so work is never blocked.
- **§15** has copy-paste artifacts: task template, prompt skeletons, example verify script, and a map from every review finding to the section that fixes it.

**The one idea to internalise:** the control plane is deterministic code. A model is used only where generation or judgement is genuinely required — the Worker writes code, the Judge assesses it. The Manager is a scheduler function, not an LLM call. Everything else (routing, retry, state, git, limits) is ordinary, testable code.

---

## 1. What we are building

### 1.1 Goal

A batch job runner that takes a pre-written build guide — decomposed into ordered, self-contained tasks — and executes it against a target codebase with minimal human involvement.

The harness is **not** a chatbot and **not** an IDE plugin. Its unit of work is a task. Every task is implemented by an LLM agent, gated by executable verification, and recorded durably.

The human does exactly three things:

1. Author the tasks.
2. Answer escalations when the harness is stuck.
3. Approve stage gates, if enabled.

Everything else — selecting the next task, invoking the Worker, verifying, retrying, committing, recording — is automated.

### 1.2 Non-goals (v1)

State these explicitly so nobody gold-plates:

- No web UI. CLI and files only.
- No multi-repo orchestration. One target repo per run.
- No automatic task generation from prose. Tasks are human-authored. (A Planner role is a plausible v2.)
- No RAG, no vector store, no fine-tuning. If the codebase does not fit in a task's context, that is a task-decomposition problem.
- No parallel execution in v1. Sequential only; the dependency graph is read but not exploited until M5.

### 1.3 Definition of done for v1

A 20-task fixture build runs unattended overnight and:

- completes with every task `PASSED` or `ESCALATED` (never stuck `RUNNING`);
- produces a complete artifact set for every attempt;
- survives a `kill -9` mid-attempt and resumes correctly;
- reports total cost and wall-clock time;
- requires zero human intervention except at configured stage gates.

---

## 2. Invariants

These are non-negotiable. Every design decision below follows from them. If a change violates one, the change is wrong.

| # | Invariant | Consequence |
|---|---|---|
| I1 | **Files are the source of truth.** All state is on disk, human-readable, git-diffable. | Kill the process at any moment; restart resumes correctly. No in-memory state is authoritative. |
| I2 | **One writer per fact.** Every piece of state has exactly one component allowed to write it. | No two agents write the same file. See the ownership matrix in §3.3. |
| I3 | **The spec is immutable; state is separate.** A task file never changes after authoring. | You can always diff "what was asked" against "what was done". |
| I4 | **Verification is executable.** "Done" means a command exited with the expected code. | Prose criteria are only for things that cannot be scripted, and are scored with evidence. |
| I5 | **Every attempt is isolated and reversible.** Fresh context, clean git state, bounded time and budget. | A failed attempt leaves no residue that poisons the next. |
| I6 | **Agents never write bookkeeping.** Worker and Judge return JSON; the control plane persists it. | Removes the three-writers-one-file class of corruption entirely. |
| I7 | **Everything is observable.** For any task, months later: prompt, response, commands, diff, verdict, cost. | Debugging is reading files, not reproducing a run. |
| I8 | **The control plane is deterministic.** No model call decides routing, retry, or state transitions. | The same state always produces the same next action. Unit-testable. |
| I9 | **Limits are enforced by the harness, not the prompt.** | A model cannot ignore a `SIGKILL`. |
| I10 | **Bookkeeping never enters the target repo.** | The Judge's scope check stays meaningful; commits stay clean. |

---

## 3. Architecture

### 3.1 Two planes

Draw this line clearly. It is the spine of the design.

```
CONTROL PLANE  (deterministic code — no model)
──────────────────────────────────────────────────────────────
  Scheduler ──► TaskRunner ──► Verifier ──► Router
      │             │             │            │
      │             │             │            ├─► advance
      │             │             │            ├─► reissue
      │             │             │            └─► escalate
      │             │             └─ runs shell commands
      │             └─ git, locks, timeouts, budgets, artifacts
      └─ reads state/, picks next task
──────────────────────────────────────────────────────────────
      │                                          │
      ▼                                          ▼
  ┌─────────────┐                          ┌─────────────┐
  │   WORKER    │                          │    JUDGE    │
  │   (model)   │                          │   (model)   │
  │             │                          │             │
  │ writes code │                          │ reads only  │
  │ in workspace│                          │ returns JSON│
  └─────────────┘                          └─────────────┘
```

The control plane owns: task selection, git, subprocess execution, timeouts, budgets, state persistence, artifact capture, routing, escalation, reporting.

The LLM plane owns exactly two things: **generating a change** (Worker) and **assessing a change** (Judge).

### 3.2 Component map

| Component | Responsibility | Model? |
|---|---|---|
| `config` | Layered config load, env override, validation | no |
| `taskstore` | Parse + validate task files, compute hashes, build dependency graph | no |
| `state` | Read/write `state/*.json`, atomic writes, schema validation | no |
| `scheduler` | `next_task(state)` returns the next task id or None; stage gating | no |
| `gitops` | Branch, commit, reset, diff, merge, tag, clean-state assertion | no |
| `runner` | Spawn Worker/Judge subprocess, enforce wall clock, capture stdout/stderr | no |
| `llm` | OpenAI-compatible client: retries, backoff, timeouts, token accounting, JSON mode | no |
| `verifier` | Execute the L0–L5 ladder, capture raw output, stop at first failure | no |
| `guard` | Scope fence, anti-cheat, verify-block immutability, flake detection | no |
| `router` | Map reason code + attempt count to the next state | no |
| `artifacts` | Write `runs/pNNN/attempt-N/*` | no |
| `report` | Render `STATUS.md`, escalation reports, cost summary | no |
| `worker` | Implement one task | **yes** |
| `judge` | Assess one attempt | **yes** |

### 3.3 Ownership matrix

This table is the enforcement of I2 and I6. If a component is not listed as the writer, it must not write.

| File | Writer | Readers |
|---|---|---|
| `tasks/pNNN.md` | human author (once) | scheduler, worker, judge, linter |
| `state/pNNN.json` | `state` (control plane) | scheduler, router, report |
| `verdicts/pNNN-attempt-N.json` | `state` (from Judge's returned JSON) | router, report, next Worker prompt |
| `logs/pNNN.md` | `report` (rendered from events) | humans, next Worker prompt |
| `runs/pNNN/attempt-N/*` | `artifacts` | humans, debugging |
| `STATUS.md` | `report` (generated) | humans only — never read as authoritative |
| `escalations/pNNN.md` | `report` | humans |
| `workspace/**` | **Worker only** | Judge (read), verifier (read) |
| `ai-team/.lock` | `runner` | `recover` |

**The Worker and Judge never write to `ai-team/`.** They emit JSON on stdout; the control plane validates and persists it. This is the single cleanest fix to the original design, where the Judge edited `STATUS.md` and three components wrote task frontmatter.

---

## 4. Repository layout

Two trees, plus the tool itself. The distinction is load-bearing.

```
project-root/
├── harness/                     # the tool — what this team builds
│   ├── src/
│   │   ├── config/  taskstore/  state/  scheduler/
│   │   ├── gitops/  runner/     llm/    verifier/
│   │   ├── guard/   router/     artifacts/  report/
│   │   └── cli/
│   ├── prompts/
│   │   ├── worker.system.md
│   │   ├── worker.task.md
│   │   ├── judge.system.md
│   │   └── judge.task.md
│   ├── config/
│   │   ├── base.yaml
│   │   └── .env.example
│   └── tests/
│       ├── unit/
│       └── fixtures/            # fixture repos + adversarial tasks
│
├── ai-team/                     # the run's data — created by the harness
│   ├── AGENTS.md                # project rules, stack, commands, do-not-touch
│   ├── STATUS.md                # GENERATED — never hand-edited
│   ├── tasks/
│   │   ├── stage-01-foundation/
│   │   │   ├── p001.md
│   │   │   └── p002.md
│   │   └── stage-02-auth/
│   │       └── p003.md
│   ├── state/
│   │   └── p001.json
│   ├── verdicts/
│   │   └── p001-attempt-1.json
│   ├── logs/
│   │   └── p001.md
│   ├── runs/
│   │   └── p001/attempt-1/
│   │       ├── prompt.md
│   │       ├── response.json
│   │       ├── events.jsonl
│   │       ├── diff.patch
│   │       ├── verify.log
│   │       └── meta.json
│   ├── escalations/
│   │   └── p001.md
│   ├── verify/
│   │   └── all.sh               # accumulated regression suite
│   └── .lock
│
└── workspace/                   # the target repository — the thing being built
    ├── .git/
    └── ...
```

**Why `workspace/` is separate from `ai-team/`.** If bookkeeping lives inside the target repo, every commit is polluted, `git diff` is unreadable, and the Judge's scope check becomes meaningless. Keep them apart. `ai-team/` is its own git repo (or gitignored) so run history is versioned independently of code history.

**Task IDs are global and zero-padded** (`p001`, `p002`, …). Stage is a grouping label only. Never stage-local numbering — it makes "next in line" ambiguous.

---

## 5. State model

### 5.1 Three file classes

| Class | Example | Mutability | Owner |
|---|---|---|---|
| **Spec** | `tasks/p001.md` | immutable after authoring | human |
| **State** | `state/p001.json` | mutable, atomic writes | control plane |
| **Derived view** | `STATUS.md`, `logs/p001.md` | regenerated, never authoritative | control plane |

### 5.2 Task spec — immutable

Frontmatter carries **only** what does not change at runtime. No `status`, no `attempts`, no `judge_feedback` — those live in state.

```yaml
---
id: p001
title: Implement user authentication middleware
stage: stage-01-foundation
depends_on: []
allowed_paths:
  - internal/auth/**
verify:
  - cmd: go build ./...
    expect_exit: 0
  - cmd: go test ./internal/auth/... -run TestAuth -count=1
    expect_exit: 0
  - cmd: test -f internal/auth/middleware.go
    expect_exit: 0
max_attempts: 3
timeout_seconds: 900
max_tokens: 200000
human_review: false
---
```

The body is the instruction: Context, Requirements, Acceptance criteria (prose, rubric-scored only), Out of scope.

**The file is hashed at load time.** The hash is stored in state and re-checked before every attempt. If a task file changes mid-run, the harness halts with `SPEC_MUTATED` — this catches accidental edits and makes the run reproducible.

### 5.3 Task state — mutable

`state/p001.json` is the only mutable record. Full schema in §6.2. It holds status, attempt history, base commits, verdict references, cost, and the lock.

Writes are **atomic**: write to `p001.json.tmp`, `fsync`, `rename`. A crash mid-write can never leave a corrupt state file.

### 5.4 Derived views

`STATUS.md` is generated by `harness status` from `state/*.json`. It carries a header:

> *Generated by `harness status` at 2026-12-11T09:14Z. Do not edit. Not authoritative — `state/*.json` is.*

`logs/p001.md` is rendered from the attempt event stream. Append-only in effect: each attempt appends a section; nothing is rewritten.

### 5.5 State machine

```
  PENDING ──(deps all PASSED)──► READY ──(scheduler picks)──► RUNNING
                                                                 │
                                                                 ▼
                                                            VERIFYING
                                                                 │
                    ┌────────────────────┬───────────────────────┤
                    ▼                    ▼                       ▼
                 PASSED               REISSUE                ESCALATED
              (terminal)                 │                 (terminal)
                                         │
                    ┌────────────────────┘
                    │ attempts remain
                    ▼
                  READY

  RUNNING ──(crash, stale lock)──► PENDING        [via harness recover]
  BLOCKED ──(harness unblock)───► PENDING
  SKIPPED ──(human only)────────► terminal
```

- `PASSED` — terminal. Contributes its verify commands to the regression suite.
- `REISSUE` — transient; returns to `READY` if attempts remain, else `ESCALATED`.
- `BLOCKED` — environment problem, not a capability problem. Does not consume attempts. Requires human fix, then `harness unblock pNNN`.
- `ESCALATED` — terminal until a human acts. Blocks dependents.
- `SKIPPED` — only via explicit human action.

---

## 6. Data contracts

All machine-consumed payloads are JSON, validated against a schema. On invalid JSON: one repair retry with the validation error appended, then `HARNESS_ERROR`.

### 6.1 Task frontmatter

| Field | Type | Required | Notes |
|---|---|---|---|
| `id` | string `^p\d{3,}$` | yes | global, zero-padded |
| `title` | string | yes | ≤ 80 chars |
| `stage` | string | yes | grouping label |
| `depends_on` | string[] | yes | may be `[]`; must reference existing ids |
| `allowed_paths` | string[] | yes | glob patterns; **mandatory** |
| `verify` | object[] | yes | ≥ 1 entry; `{cmd, expect_exit}` |
| `max_attempts` | int | no | default 3 |
| `timeout_seconds` | int | no | default 900 |
| `max_tokens` | int | no | default 200000 |
| `human_review` | bool | no | default false; stage gate |

### 6.2 `state/pNNN.json`

```json
{
  "id": "p001",
  "spec_hash": "sha256:9f2c…",
  "status": "REISSUE",
  "attempts_used": 1,
  "max_attempts": 3,
  "current_attempt": 2,
  "base_commit": "a1b2c3d",
  "branch": "task/p001",
  "last_verdict": "verdicts/p001-attempt-1.json",
  "last_reason_code": "TEST_FAIL",
  "history": [
    {
      "attempt": 1,
      "started_at": "2026-12-11T09:14:02Z",
      "ended_at": "2026-12-11T09:31:47Z",
      "commit": "d4e5f6a",
      "verdict": "REISSUE",
      "reason_code": "TEST_FAIL",
      "tokens_in": 41200,
      "tokens_out": 3100,
      "cost_usd": 0.19,
      "wall_seconds": 1065
    }
  ],
  "totals": { "tokens_in": 41200, "tokens_out": 3100, "cost_usd": 0.19 },
  "lock": null
}
```

### 6.3 Worker completion report

Returned on stdout as the final fenced JSON block. The control plane parses it; the Worker does not write files.

```json
{
  "task_id": "p001",
  "status": "done",
  "summary": "Added bearer-token middleware in internal/auth/middleware.go.",
  "files_touched": ["internal/auth/middleware.go"],
  "commands_run": [
    { "cmd": "go build ./...", "exit": 0 },
    { "cmd": "go test ./internal/auth/...", "exit": 1 }
  ],
  "self_check_passed": false,
  "blockers": ["TestAuthMiddleware fails: nil deref on missing header"],
  "notes": "Did not modify tests."
}
```

`files_touched` is **advisory only**. The authoritative list comes from `git diff --name-status` (§8.3).

### 6.4 Judge verdict

```json
{
  "task_id": "p001",
  "attempt": 1,
  "verdict": "REISSUE",
  "reason_code": "TEST_FAIL",
  "checks": {
    "log_present": true,
    "scope_ok": true,
    "tamper_ok": true,
    "l0_static": "pass",
    "l1_unit": "fail",
    "l2_integration": "skipped",
    "l3_acceptance": "skipped",
    "l4_regression": "skipped"
  },
  "criteria": [
    {
      "criterion": "Missing Authorization header returns 401, not 500",
      "met": false,
      "evidence": "go test output: middleware_test.go:42 expected 401, got 500"
    }
  ],
  "failure": "Nil pointer dereference when the Authorization header is absent.",
  "fix_required": "Check for an empty header before splitting on \"Bearer \".",
  "scope_violations": [],
  "tamper_findings": []
}
```

**Evidence rule:** every `criteria[].met == true` must carry a non-empty `evidence` string quoting a command and its output. A `met: true` with empty evidence is downgraded to `false` by the control plane. This is the best defence against a lazy judge.

### 6.5 Escalation report

`escalations/p001.md` — human-facing, generated. Must contain:

1. The task (id, title, spec hash).
2. A table of every attempt: commit, reason code, one-line failure.
3. The diffs (or links to `runs/…/diff.patch`).
4. **One specific question** the human must answer — not "it failed".
5. The exact command to resume: `harness resolve p001 --action retry|skip|edit-spec`.

### 6.6 `meta.json` (per attempt)

```json
{
  "task_id": "p001",
  "attempt": 1,
  "model": { "worker": "gpt-5-codex", "judge": "claude-sonnet-4.5" },
  "started_at": "2026-12-11T09:14:02Z",
  "ended_at": "2026-12-11T09:31:47Z",
  "wall_seconds": 1065,
  "tokens": { "in": 41200, "out": 3100 },
  "cost_usd": 0.19,
  "iterations": 23,
  "exit": "ok",
  "limits_hit": []
}
```

---

## 7. Agent contracts

### 7.1 Manager — code, not a model

The Manager is `scheduler.next_task()` plus `router.route()`. Both are pure functions.

```python
def next_task(tasks, state) -> str | None:
    """Return the lowest-id PENDING task whose deps are all PASSED.
       Returns None if a stage gate is pending or nothing is eligible."""
    for t in sorted(tasks, key=lambda t: t.id):
        if state[t.id].status != "PENDING":
            continue
        if not all(state[d].status == "PASSED" for d in t.depends_on):
            continue
        if stage_gate_pending(t.stage, state):
            return None
        return t.id
    return None
```

```python
def route(verdict, attempts_used, max_attempts) -> str:
    if verdict.verdict == "PASS":
        return "PASSED"
    if verdict.reason_code in NON_CONSUMING and not exhausted(verdict):
        return "READY"          # retry without spending an attempt
    if attempts_used < max_attempts:
        return "READY"
    return "ESCALATED"
```

**A model is used in the Manager role for exactly two things**, both optional and both outside the critical path:

- writing the escalation summary prose (§8.6);
- (v2) proposing a re-decomposition when a task is repeatedly `AMBIGUOUS_SPEC`.

Neither can change routing. If the model is down, the harness still runs.

### 7.2 Worker

**Inputs** (assembled by the control plane, nothing else):

1. `AGENTS.md` — project rules, stack, commands, do-not-touch list.
2. The task file, verbatim.
3. The relevant source files (selected by path from `allowed_paths` + files named in the task).
4. **Compressed failure history** — not full logs. For each prior attempt: reason code, one-line failure, the fix required, and the last attempt's diff. Target ≤ 2k tokens.
5. Tool definitions.

**Tools:** `read`, `write`, `edit`, `bash`, `grep`, `glob`. No web, no package installs unless the task explicitly permits them.

**Output:** the JSON report in §6.3, as the final fenced block.

**Forbidden, stated in the system prompt:**

- Do not modify test files.
- Do not touch files outside `allowed_paths`.
- Do not add dependencies.
- Do not reformat unrelated code.
- Do not edit the `verify` block.
- Do not claim success without running the verify commands.

**Self-check:** the Worker must run the task's `verify` commands before reporting `done`. This alone removes most judge rejections, because the majority of failures are "it did not compile" and the Worker can see that itself.

**Fresh context every invocation.** Never carry a conversation across tasks. Context rot is the dominant cause of quality decay over a long run.

### 7.3 Judge

**Inputs** — and nothing else:

1. The task file (criteria + `verify` block).
2. `git diff base_commit..attempt_commit` (the patch).
3. Raw output of the verify ladder, run by the control plane.
4. Base hashes of test files and the verify block.
5. The list of files changed, from `git diff --name-status`.

**Explicitly excluded:** the Worker's chain of thought, its prose summary, and its notes. A persuasive rationale makes a judge more likely to approve a broken change. Give it criteria, diff, output.

**Output:** the verdict JSON in §6.4.

**Forbidden:** the Judge does not edit code, does not fix the Worker's mistakes, and does not write files. It reports.

**Model choice:** use a different model family from the Worker where possible. Shared weights share blind spots, and will confidently approve the same mistake twice.

### 7.4 Prompt assembly rules

- **Stable prefix first.** `AGENTS.md` and the system prompt are the cacheable prefix; task-specific content follows. This makes provider prompt caching effective.
- **No conversation history.** Each call is a fresh context.
- **Deterministic ordering.** Files are injected in sorted path order so the same task always produces the same prompt (reproducibility, and cache hits).
- **Token budget check before send.** If the assembled prompt exceeds the model's window, fail with `PROMPT_TOO_LARGE` rather than silently truncating.

---

## 8. Control plane

### 8.1 Scheduler

Sequential by default: lowest global id among `PENDING` tasks whose dependencies are all `PASSED`. Stage gating: if the last task of a stage has `human_review: true` and the stage is not approved, `next_task` returns `None` and the run pauses.

The dependency graph is parsed and validated at load time (no cycles, no dangling refs) even though v1 does not exploit parallelism.

### 8.2 Attempt lifecycle

```
1. assert clean workspace (git status --porcelain empty)
2. assert spec_hash unchanged
3. base_commit = git rev-parse <integration-branch>
4. git checkout -B task/pNNN base_commit
5. assemble prompt → runs/pNNN/attempt-N/prompt.md
6. spawn Worker with wall-clock limit → capture response
7. parse + validate worker report
8. git add -A && git commit -m "pNNN attempt N: <status>"
9. attempt_commit = HEAD
10. write diff.patch = git diff base_commit..attempt_commit
11. run guard checks (scope, tamper, verify-block hash)
12. run verify ladder L0→L4, stop at first failure → verify.log
13. spawn Judge with task + diff + verify output
14. parse + validate verdict
15. persist verdict, update state, append log, write meta.json
16. route: PASSED | READY | ESCALATED
```

Every step is idempotent or guarded. A crash between 8 and 15 is recoverable: the commit exists, the state says `RUNNING`, `recover` re-runs from step 9.

### 8.3 Git strategy

This is the highest-blast-radius part of the design. Without it, attempt 2 inherits attempt 1's half-finished edits and cannot tell what is broken.

| Event | Action |
|---|---|
| Run start | `workspace/` must be a git repo; integration branch = `main` (configurable) |
| Task start | `git checkout -B task/pNNN <integration-tip>` |
| Attempt end | `git commit -m "pNNN attempt N: <status>"` (always, even on failure) |
| Reissue | `git reset --hard <base_commit>` — clean slate (see D1) |
| Pass | `git checkout <integration> && git merge --no-ff task/pNNN && git tag pNNN-pass` |
| Escalate | leave branch in place for inspection; do not merge |

**The Judge reviews `git diff base_commit..attempt_commit`.** This is why the base commit is recorded per attempt: the diff is exactly the attempt's work, with no inherited noise.

**Files changed** is derived: `git diff --name-status base_commit..attempt_commit`. Never self-reported.

**Clean-state assertion:** before every attempt, `git status --porcelain` must be empty. If not, the harness halts with `DIRTY_WORKSPACE` — a stray artifact must never make a broken task look green.

### 8.4 Limits and budgets

All enforced by the harness, never by the prompt (I9).

| Limit | Scope | Default | On breach |
|---|---|---|---|
| `timeout_seconds` | per attempt, wall clock | 900 | `SIGTERM`, then `SIGKILL`; `TIMEOUT` |
| `max_iterations` | per agent, tool-call round trips | Worker 60, Judge 20 | stop, `ITERATION_CAP` |
| `max_tokens` | per attempt | 200000 | stop, `BUDGET_EXCEEDED` |
| `request_timeout_seconds` | per HTTP call | 300 | retry with backoff |
| `max_retries` | per HTTP call | 3 | `ENV_ERROR` |
| `max_total_cost_usd` | per run | configurable | halt run, `RUN_BUDGET_EXCEEDED` |
| `max_wall_clock_hours` | per run | configurable | halt run |

Plus **retry with exponential backoff** on transport errors, and a **fallback model per role** (config `roles.worker.fallback_model`).

### 8.5 Failure taxonomy and routing

Reason codes, not prose. The router acts on the code; the human reads the prose. This table is the contract.

| Reason code | Meaning | Consumes attempt? | Route |
|---|---|---|---|
| `BUILD_FAIL` | L0 compile/build failed | yes | reissue |
| `LINT_FAIL` | L0 lint/typecheck failed | yes | reissue |
| `TEST_FAIL` | L1/L2 test failed | yes | reissue |
| `ACCEPTANCE_FAIL` | L3 behavioural check failed | yes | reissue |
| `REGRESSION_FAIL` | L4 broke an earlier task | yes | reissue |
| `CRITERIA_UNMET` | rubric-scored criterion not met | yes | reissue |
| `MISSING_LOG` | worker report absent/malformed | yes | reissue |
| `TEST_TAMPERING` | tests weakened or skipped | yes | reissue |
| `TIMEOUT` | wall clock exceeded | yes | reissue |
| `SCOPE_VIOLATION` | diff outside `allowed_paths` | **no** (max 2) | reissue, then escalate |
| `ENV_ERROR` | endpoint/network/tooling failure | **no** (max 3) | retry, then `BLOCKED` |
| `AMBIGUOUS_SPEC` | task cannot be satisfied as written | **no** | escalate immediately |
| `SPEC_MUTATED` | task file changed mid-run | **no** | halt run |
| `DIRTY_WORKSPACE` | uncommitted changes before attempt | **no** | halt run |
| `BUDGET_EXCEEDED` | token/cost cap hit | **no** | escalate |
| `HARNESS_ERROR` | invalid JSON, internal fault | **no** (max 1) | retry, then escalate |

The distinction that matters: **`SCOPE_VIOLATION` and `ENV_ERROR` do not consume attempts.** A vague `allowed_paths` is a task-authoring problem, and a dead endpoint is not the Worker's fault. Charging them to the Worker's budget escalates good tasks for bad reasons.

### 8.6 Escalation

On `ESCALATED`, the control plane writes `escalations/pNNN.md` and applies `on_escalation`:

- `halt_stage` (default) — stop the stage, continue nothing until resolved.
- `halt_run` — stop everything.
- `continue` — mark dependents `BLOCKED` and move to the next independent task.

The report must end with a **specific question**, not a status. Example:

> Attempt 1 and 2 both fail at `middleware_test.go:42`: the test expects 401, the handler returns 500. The Worker's fix (empty-header check) is present in the diff. **Is the test wrong, or is the spec missing a requirement?**
> Resume with: `harness resolve p001 --action retry` (after editing the spec) or `--action skip`.

### 8.7 Crash recovery and locking

`ai-team/.lock` holds `{pid, host, started_at, heartbeat_at}`. The runner updates `heartbeat_at` every 10s.

`harness recover`:

1. Detects a lock with `heartbeat_at` older than 60s (or a dead PID on the same host).
2. For each task in `RUNNING`: resets `status` to `PENDING`, `git reset --hard base_commit`, quarantines partial `runs/…/attempt-N/` to `attempt-N.partial/`.
3. Removes the stale lock.
4. Prints what it did.

`harness run` refuses to start if a live lock exists.

---

## 9. Verification

### 9.1 The ladder

Run in order, **stop at the first failure**. Faster, and the failure message is more precise.

| Level | What | Source | Reason code |
|---|---|---|---|
| **L0** static | files exist, build, lint, typecheck | task `verify` + repo defaults | `BUILD_FAIL`, `LINT_FAIL` |
| **L1** unit | unit tests for the touched package | task `verify` | `TEST_FAIL` |
| **L2** integration | cross-module tests | task `verify` | `TEST_FAIL` |
| **L3** acceptance | does it actually do the thing (behavioural) | task `verify` | `ACCEPTANCE_FAIL` |
| **L4** regression | the accumulated suite | `ai-team/verify/all.sh` | `REGRESSION_FAIL` |
| **L5** human gate | stage approval | `human_review: true` | — |

L0–L4 are executed by the **control plane**, not the Judge. The Judge receives the raw output and interprets it. This keeps the Judge from being the thing that runs commands (and therefore from being able to "helpfully" fix them).

### 9.2 Scope fence

`allowed_paths` is mandatory. After the attempt commit:

```
git diff --name-only base_commit..attempt_commit
```

Every path must match at least one glob in `allowed_paths`. Any miss → `SCOPE_VIOLATION`, automatic reissue, **no attempt consumed** (max 2, then escalate).

This is the most common real-world failure of coding agents — the "helpful" refactor of an unrelated module — and it is invisible until the diff is 400 files long.

### 9.3 Anti-cheat

Run **before** the verify ladder. A model under pressure will make tests pass by weakening them.

| Check | Detection |
|---|---|
| Test files unmodified | SHA-256 of every `*_test.*` / `test_*.py` / `*.spec.*` vs base |
| No new skips | diff adds `t.Skip`, `@pytest.mark.skip`, `xfail`, `it.skip`, `describe.skip` |
| No error suppression | diff adds an OR-true fallback, `set +e`, `continue-on-error`, `--no-verify` |
| Verify block unchanged | hash of the `verify` block vs `spec_hash` |
| No CI config edits | diff touches `.github/`, `.gitlab-ci.yml`, `Makefile` test targets |
| No hardcoded expected values | heuristic: new literal equal to an assertion's expected value in the same hunk (warn only) |

Any hit except the last → `TEST_TAMPERING`, reissue, **consumes an attempt**.

### 9.4 Evidence rule

Every criterion the Judge marks `met: true` must cite a command and an output excerpt. The control plane enforces this mechanically: empty evidence → downgrade to `false`. No evidence, no pass.

### 9.5 Flake policy

On a `PASS`, re-run the verify ladder once. If the two runs disagree, mark the task `FLAKY` and escalate rather than `PASSED`. A test that passes 60% of the time is worse than one that always fails, because it teaches the harness to trust it.

### 9.6 Regression suite

Every `PASSED` task appends its `verify` commands to `ai-team/verify/all.sh`, wrapped in a per-task function so a failure names the originating task:

```bash
run_p001() {
  go build ./... || return 1
  go test ./internal/auth/... -run TestAuth -count=1 || return 1
}
```

L4 runs the whole file. This is cheap — the commands already exist — and catches the most expensive class of bug: task 12 silently breaking task 3.

---

## 10. CLI

```
harness init <path>              # scaffold ai-team/, validate workspace is a git repo
harness lint [--fix]             # validate every task file; exit 1 on any error
harness plan                     # print the execution plan (no model calls)
harness run [--dry-run]          # execute; --dry-run prints prompts, calls nothing
harness status [--json]          # regenerate STATUS.md, print summary
harness recover                  # clear stale lock, reset RUNNING tasks
harness resolve <id> --action retry|skip|edit-spec
harness unblock <id>             # BLOCKED → PENDING
harness approve <stage>          # release a stage gate
harness cost                     # per-task and total cost report
harness replay <id> --attempt N  # re-run the Judge on a stored attempt
```

`--dry-run` is not a nicety. It is how you debug the harness itself without burning tokens.

---

## 11. Observability

Per attempt, `runs/pNNN/attempt-N/` contains:

| File | Content |
|---|---|
| `prompt.md` | the exact assembled prompt |
| `response.json` | the raw model response(s), including tool calls |
| `events.jsonl` | append-only: `{ts, type, payload}` for every step |
| `diff.patch` | `git diff base_commit..attempt_commit` |
| `verify.log` | raw output of every ladder command, with exit codes |
| `meta.json` | timings, tokens, cost, iterations, limits hit |

`events.jsonl` is the machine record; `logs/pNNN.md` is the human rendering of it. Disk is cheap; a lost run is not.

---

## 12. Configuration

Layered: `config/base.yaml` → environment variables → `.env` (local only, gitignored, with a committed `.env.example`).

```yaml
defaults:
  api_style: openai
  temperature: 0.2
  max_output_tokens: 8192
  request_timeout_seconds: 300
  max_retries: 3
  retry_backoff: exponential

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
    fallback_model: ${JUDGE_FALLBACK_MODEL}
    temperature: 0.0
    max_iterations: 20

run:
  workspace: ./workspace
  team_dir: ./ai-team
  integration_branch: main
  max_attempts_default: 3
  task_timeout_seconds: 900
  max_total_cost_usd: 50
  max_wall_clock_hours: 12
  on_escalation: halt_stage        # halt_stage | halt_run | continue
  flake_check: true
  git:
    commit_per_attempt: true
    reset_on_reissue: true         # see D1
```

All endpoints are OpenAI-compatible (`/v1/chat/completions`): OpenAI, Azure OpenAI, vLLM, LM Studio, remote Ollama. One client, many backends.

---

## 13. Milestones and acceptance tests

Build in order. Each milestone's acceptance tests must pass before the next begins. Estimates assume one engineer.

### M0 — Skeleton (3–4 days)

Config loader, task parser + validator, state store with atomic writes, CLI skeleton, `lint`, `plan`, `--dry-run`.

**Acceptance:**
- `harness lint` rejects 6 seeded bad tasks (no `verify`, no `allowed_paths`, dangling `depends_on`, duplicate id, bad glob, missing body) with the right message for each.
- `harness plan` on a 10-task fixture prints the correct order and exits 0.
- State round-trips: write → read → identical; simulated crash mid-write leaves the previous file intact.
- `--dry-run` produces `prompt.md` for every task and makes zero HTTP calls (assert via a mock server that records requests).

### M1 — Single task, happy path (4–5 days)

Worker invocation, git branch/commit, verify ladder L0–L3, Judge, `PASSED`, merge.

**Acceptance:**
- On a fixture repo, `p001` runs end-to-end and reaches `PASSED`.
- All six artifact files exist and are non-empty.
- The merge lands on `main` with tag `p001-pass`.
- `git diff` of the merge contains only `allowed_paths` files.
- Re-running `harness run` after completion is a no-op (idempotent).

### M2 — Failure loop (4–5 days)

Reissue, reset-to-base, compressed failure history, attempt caps, escalation on exhaustion.

**Acceptance:**
- A fixture task that fails twice then passes produces exactly 3 attempts, 3 commits, 1 merge.
- Attempt 2's prompt contains attempt 1's reason code and fix, and is under 2k tokens of history.
- Attempt 2 starts from `base_commit` — attempt 1's edits are absent (`git diff` proves it).
- A task that always fails reaches `ESCALATED` after `max_attempts`, and `escalations/pNNN.md` contains a specific question and a resume command.

### M3 — Safety (4–5 days)

Scope fence, anti-cheat, timeouts, iteration caps, token/cost caps, reason codes, routing table.

**Acceptance:** five adversarial fixtures each produce the correct reason code and the correct attempt accounting:

| Fixture | Expected |
|---|---|
| Worker edits a file outside `allowed_paths` | `SCOPE_VIOLATION`, attempts unchanged |
| Worker deletes an assertion | `TEST_TAMPERING`, attempt consumed |
| Worker adds an OR-true fallback to a verify command | `TEST_TAMPERING`, attempt consumed |
| Worker loops forever | `TIMEOUT` at 900s, process killed, attempt consumed |
| Endpoint returns 500 always | `ENV_ERROR` ×3 → `BLOCKED`, attempts unchanged |

### M4 — Durability (3–4 days)

Lock file, heartbeat, `recover`, `STATUS.md` generation, escalation reports, `resolve`/`unblock`/`approve`.

**Acceptance:**
- `kill -9` during an attempt; `harness recover` resets the task to `PENDING`, resets the branch, quarantines partial artifacts; `harness run` resumes and produces no duplicate commits.
- `harness run` refuses to start against a live lock.
- `STATUS.md` regenerates identically from state (byte-for-byte) and carries the "do not edit" header.
- Hand-editing `STATUS.md` has no effect on the next run.

### M5 — Scale (4–5 days)

Regression suite accumulation, stage gates, cost tracking, `replay`.

**Acceptance:**
- A 20-task fixture completes; `verify/all.sh` contains 20 functions.
- Inject a break in task 3's area from task 12's change → task 12 fails with `REGRESSION_FAIL` naming `p003`.
- A stage gate pauses the run; `harness approve` releases it.
- `harness cost` reports per-task and total, matching the sum of `meta.json` values.
- `harness replay p007 --attempt 2` re-runs the Judge on stored artifacts without re-running the Worker.

### M6 — Hardening (3–4 days)

Flake detection, prompt caching, model fallback, docs, runbook.

**Acceptance:**
- A flaky fixture (passes 50% of the time) is marked `FLAKY` and escalated, not `PASSED`.
- Killing the primary endpoint mid-run triggers the fallback model and the run continues.
- The full 20-task fixture runs unattended overnight: zero manual intervention, complete artifacts, cost report produced.
- A new engineer can run the fixture from the README alone.

**Total: ~4 weeks for one engineer.** The control plane is roughly a third of the work; do not let it be estimated as glue.

---

## 14. Open decisions

These need the owner's call. Defaults are set so work is not blocked; change them before M2 if you disagree.

| # | Decision | Default | Why it matters |
|---|---|---|---|
| **D1** | On reissue, reset to base or keep the previous attempt's work? | **Reset to base** | Reset gives a clean diff and prevents compounding errors, but throws away partial progress. Cumulative is faster on large tasks but makes the diff noisy and can entrench a wrong approach. |
| **D2** | Does the Judge see the Worker's summary/notes? | **No** | A persuasive rationale increases approval of broken changes. But without it the Judge may miss intent. Compromise: give the Judge the task's `Context` section only. |
| **D3** | Stage gates on by default? | **Off** | "Minimal human input" is not "zero". A gate at each stage boundary is the cheapest place to spend attention, but it breaks unattended overnight runs. |
| **D4** | One model for all roles, or three? | **Two** (Worker + Judge, different families) | Three is more tunable but triples the config surface. One is cheapest but shares blind spots. |
| **D5** | Where does `AGENTS.md` come from? | **Human-authored per project** | Generating it from the repo is possible but unreliable; a wrong `AGENTS.md` poisons every task. |
| **D6** | Parallel execution in v1? | **No** | The graph is parsed but not exploited. Parallelism multiplies every failure mode (git conflicts, shared state, budget accounting). Ship sequential. |
| **D7** | Who owns task authoring and the linter in CI? | **Owner authors; linter runs in CI** | Task quality is the real bottleneck (see below). A vague task burns three attempts and escalates, and no harness engineering fixes that. |

**Two risks worth naming now.**

1. **Task quality is the bottleneck, not the harness.** A task that is not self-contained will fail regardless of how good the Worker is. Invest in the linter and a one-page authoring guide before M1.
2. **The Judge will be too lenient.** Models default to approval. Counter with the evidence rule (§9.4), a different model family (§7.3), and a 20-diff calibration set — known-good and known-bad patches — that you re-run whenever the judge prompt changes.

---

## 15. Appendices

### A. Task template

```markdown
---
id: pNNN
title: <imperative, ≤ 80 chars>
stage: stage-NN-<name>
depends_on: [pNNN]
allowed_paths:
  - path/to/dir/**
verify:
  - cmd: <command>
    expect_exit: 0
max_attempts: 3
timeout_seconds: 900
human_review: false
---

# Task: <title>

## Context

<Why this exists. What the codebase looks like now. Name every file the
worker needs. Assume zero prior context.>

## Requirements

- <Specific, testable requirement.>
- <Specific, testable requirement.>

## Acceptance criteria

- <What must be true. Prefer something a command can check.>
- <Prose criteria only for things that cannot be scripted.>

## Out of scope

- Do not modify <files/modules>.
- Do not add dependencies.
```

### B. Prompt skeletons

**Worker system prompt**

```
You are the Worker in an automated build harness. You implement exactly one
task, then stop.

Rules:
- Work only inside the allowed_paths listed in the task.
- Never modify test files, the verify block, or CI configuration.
- Never add dependencies unless the task explicitly permits it.
- Never reformat code you were not asked to change.
- Run the task's verify commands before reporting done.
- If you cannot complete the task, report status "blocked" with the reason.

Output: your final message must be a single fenced JSON block matching the
worker report schema. No prose after it.
```

**Worker task prompt**

```
## Project rules
{AGENTS.md}

## Task
{task file, verbatim}

## Relevant files
{files, sorted by path}

## Previous attempts
{compressed: attempt N — reason code — one-line failure — fix required — diff}

## Your job
Implement the task. Run the verify commands. Report.
```

**Judge system prompt**

```
You are the Judge in an automated build harness. You assess one attempt and
return a verdict. You do not edit code.

Rules:
- Judge only against the task's criteria and the command output provided.
- Every criterion you mark as met must quote the command and output that
  proves it. No evidence, no pass.
- Check the diff stays within allowed_paths.
- Check tests were not weakened.
- Be strict. A false pass is worse than a false fail.

Output: a single fenced JSON block matching the verdict schema.
```

**Judge task prompt**

```
## Task criteria
{task file}

## Diff
{diff.patch}

## Verification output
{verify.log, with exit codes}

## File list
{git diff --name-status}

## Base hashes
{test file hashes, verify block hash}

Return the verdict.
```

### C. Example generated `verify/all.sh`

```bash
#!/usr/bin/env bash
set -euo pipefail

run_p001() {
  go build ./... || return 1
  go test ./internal/auth/... -run TestAuth -count=1 || return 1
  test -f internal/auth/middleware.go || return 1
}

run_p002() {
  go test ./internal/api/... -count=1 || return 1
}

main() {
  local failed=0
  for fn in $(declare -F | awk '{print $3}' | grep '^run_p'); do
    if ! "$fn"; then
      echo "REGRESSION: $fn failed" >&2
      failed=1
    fi
  done
  return "$failed"
}

main
```

### D. Review → implementation map

Every finding from the v1 review, and where it is fixed.

| Finding | Fix | Section |
|---|---|---|
| Task file is both spec and state | Split into immutable `tasks/` + mutable `state/` | §5.2, §5.3 |
| "Done" not machine-checkable | `verify:` block, executed by control plane | §5.2, §9.1 |
| No timeouts / budgets / iteration caps | Four independent limits, harness-enforced | §8.4 |
| Files changed self-reported | Derived from `git diff --name-status` | §8.3 |
| No git strategy | Branch per task, commit per attempt, reset on reissue, merge on pass | §8.3 |
| `ai-team/` conflated with target repo | Two trees, separate git histories | §4 |
| No scope fence | `allowed_paths` + diff check, non-consuming | §9.2 |
| No escalation path | `escalations/pNNN.md` with a specific question + resume command | §8.6 |
| Manager as LLM | Deterministic scheduler + router | §7.1 |
| `STATUS.md` second source of truth | Generated, never authoritative | §5.4 |
| No structured output | JSON schemas + validation + one repair retry | §6 |
| No regression suite | Accumulating `verify/all.sh` | §9.6 |
| No anti-cheat | Six checks before the ladder | §9.3 |
| No observability | Six artifacts per attempt | §11 |
| No crash recovery | Lock + heartbeat + `recover` | §8.7 |
| Stage-local task IDs | Global zero-padded ids | §4 |
| Same model for judge | Different family required | §7.3 |
| No reason codes | Taxonomy + routing table | §8.5 |
| No flake policy | Double-run on pass | §9.5 |
| No cost tracking | `meta.json` + `harness cost` | §6.6, §10 |

### E. Glossary

| Term | Meaning |
|---|---|
| **Attempt** | One Worker invocation on one task, from a clean base commit to a verdict. |
| **Base commit** | The integration-branch tip an attempt started from. The diff is measured against it. |
| **Control plane** | All deterministic code: scheduler, runner, verifier, router, state. |
| **Ladder** | The L0–L5 verification sequence. |
| **Reason code** | A machine-readable failure classification that drives routing. |
| **Reissue** | A failed attempt that returns the task to `READY` with feedback. |
| **Spec hash** | SHA-256 of a task file, used to detect mid-run mutation. |
| **Stage gate** | A `human_review: true` pause at a stage boundary. |
| **Tampering** | Weakening tests or verification to force a pass. |
