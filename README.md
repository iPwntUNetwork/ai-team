# README.md — Agentic Coding Harness (Specification)

**Version** 2.0 · **Date** 11 December 2026
**Companion to** `BUILD.md` (the engineering blueprint). This file is the *what*; BUILD.md is the *how*.

---

## 1. What this is

A program that takes a pre-written build guide — decomposed into ordered, self-contained tasks — and executes it against a target codebase with minimal human involvement.

It is a **batch job runner whose units of work are performed by LLM agents**, with an executable verification gate between every unit and a durable, inspectable record of everything that happened.

It is not a chatbot, not an IDE plugin, and not an autonomous agent that decides what to build. The tasks are written by a human; the harness executes them.

## 2. The human's job

Exactly three things:

1. **Author the tasks** — the build guide, one file per task.
2. **Answer escalations** — when the harness is genuinely stuck, it asks a specific question.
3. **Approve stage gates** — if configured, at stage boundaries only.

Everything else is automated: selecting the next task, invoking the Worker, verifying, retrying, committing, recording state, reporting cost.

## 3. Design principles

| Principle | Meaning |
|---|---|
| **Files are the source of truth** | All state is on disk, human-readable, git-diffable. Kill the process at any moment; a restart resumes correctly. |
| **One writer per fact** | Every piece of state has exactly one component allowed to write it. |
| **The spec is immutable** | A task file never changes after authoring. Progress lives in a separate state file. |
| **Verification is executable** | "Done" means a command exited with the expected code — not that a model said it looked fine. |
| **Every attempt is isolated** | Fresh context, clean git state, bounded time and budget. A failed attempt leaves no residue. |
| **Everything is observable** | For any task, months later: the prompt, the response, the commands, the diff, the verdict, the cost. |
| **The control plane is deterministic** | No model call decides routing, retry, or state transitions. |

## 4. The three roles

### Manager — deterministic code

The director. It **never edits code** and **never writes to the target repository**.

- Reads project rules (`AGENTS.md`) and task state.
- Selects the next eligible task.
- Invokes the Worker, then the Judge.
- Routes the verdict: advance, reissue, or escalate.
- Maintains the run-level status view.
- Halts or continues on escalation, per configuration.

**The Manager is a scheduler function, not an LLM call.** `next_task(state) -> task_id | None` is pure, testable, and about fifty lines. A model is used in this role only to write escalation prose — never to decide routing.

### Worker — the implementer

Receives exactly one task and a fresh context.

- Reads the task, the project rules, and the relevant source files.
- Implements the change: creates and edits files.
- Runs the task's own verification commands as a self-check.
- Reports completion as structured JSON.

The Worker **does not decide whether it succeeded**. It reports; the Judge decides.

### Judge — the verifier

Receives the task, the diff, the command output, and the acceptance criteria — and nothing else.

- Confirms the report is present and well-formed.
- Confirms the diff is within the task's allowed scope.
- Interprets the verification output the harness produced.
- Checks for test tampering.
- Scores any criteria that cannot be scripted, with quoted evidence.
- Emits a verdict: pass, reissue, or escalate, with a reason code and actionable feedback.

The Judge **does not edit code** and **does not fix the Worker's mistakes**. It reports.

## 5. Repository layout

Two separate trees. This distinction is load-bearing.

```
project-root/
├── harness/          # the tool itself — what the team builds
├── ai-team/          # the run's working data — created by the harness
│   ├── AGENTS.md     # project rules, stack, commands, do-not-touch list
│   ├── STATUS.md     # generated run summary (never hand-edited)
│   ├── tasks/        # immutable task specs, grouped by stage
│   ├── state/        # per-task mutable state (JSON)
│   ├── logs/         # human-readable attempt logs
│   ├── verdicts/     # machine-readable judge verdicts
│   ├── runs/         # raw per-attempt artifacts
│   ├── escalations/  # human-actionable reports
│   └── verify/       # accumulated regression suite
└── workspace/        # the target repository — the thing being built
    └── .git/
```

**Why they are separate.** If the harness's bookkeeping lives inside the target repo, every commit is polluted, `git diff` is unreadable, and the Judge's scope check becomes meaningless.

**Task IDs are global and zero-padded** (`p001`, `p002`, …). Stage is a grouping label only.

## 6. Task format

Markdown with YAML frontmatter. The frontmatter is **immutable metadata**; the body is the instruction.

```markdown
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
human_review: false
---

# Task: Implement user authentication middleware

## Context

The API server currently accepts every request. We need bearer-token
authentication backed by the local SQLite user table.

## Requirements

- Create `internal/auth/middleware.go` using only the standard library `net/http`.
- Validate `Authorization: Bearer <token>` against the `sessions` table.
- Return 401 with a JSON body on missing, malformed, or expired tokens.
- Return 500 only on genuine database errors.

## Acceptance criteria

- All tests in `internal/auth/middleware_test.go` pass.
- A request with no `Authorization` header returns 401, not 500.
- A request with a valid token reaches the handler with the user ID in context.

## Out of scope

- Do not modify the router, the database schema, or any file outside `internal/auth/`.
- Do not add third-party dependencies.
```

**Note what is absent from the frontmatter:** no `status`, no `attempts`, no `judge_feedback`. Those are mutable and live in `state/p001.json`. The task file is hashed at load time; if it changes mid-run, the harness halts.

### Rules for task authors

1. **A task must be self-contained.** A worker with zero prior context must be able to complete it. No "as discussed above", no "the file we made earlier" without naming it.
2. **Every task must have at least one verify command.** A task with no executable check is not a task, it is a wish.
3. **`allowed_paths` is mandatory.** It is the scope fence.
4. **`depends_on` is explicit**, even when the order is linear. It makes the graph machine-readable.

## 7. Execution order

Strictly sequential by default: tasks run in `depends_on` order, and within a stage in global id order. A task may not start until every task it depends on is final.

A dependency-graph mode (independent tasks concurrently) is a later milestone. Ship sequential first.

## 8. Log format

One log file per task, appended to across attempts, never overwritten. Human-readable Markdown, with a machine-readable event stream alongside it.

```markdown
# p001 — Implement user authentication middleware

## Attempt 1 · 2026-12-11T09:14:02Z · status: REISSUE

### Worker summary
Created `internal/auth/middleware.go` with bearer parsing and a
`RequireAuth` wrapper.

### Files changed
- A internal/auth/middleware.go
- M internal/auth/middleware_test.go   ← flagged: test file modified

### Commands run
$ go build ./...              → exit 0
$ go test ./internal/auth/... → exit 1

### Output (tail)
    middleware_test.go:42: expected status 401, got 500

### Judge verdict — REISSUE (reason: TEST_FAIL)
- **Failure:** nil pointer dereference when the `Authorization` header is absent.
- **Evidence:** `go test` output above, line 42.
- **Also:** `middleware_test.go` was modified. Revert it; tests are not yours to change.
- **Fix required:** check for an empty header before splitting on `"Bearer "`.

## Attempt 2 · 2026-12-11T09:31:47Z · status: IN_PROGRESS
```

Rules:

- The log is **append-only**. Never rewrite history.
- The Judge's verdict is appended to the log **and** written as a separate JSON verdict file. The log is for humans; the JSON is for the harness.
- **"Files changed" is derived from `git diff --name-status`**, not self-reported.

## 9. Configuration

Each role has its own model configuration. All endpoints are OpenAI-compatible (`/v1/chat/completions`), which covers OpenAI, Azure OpenAI, vLLM, LM Studio, and remote Ollama.

Layered config: `config/base.yaml` for defaults, environment variables for overrides and secrets, `.env` for local development only (gitignored, with a committed `.env.example`).

```yaml
roles:
  worker:
    base_url: ${WORKER_BASE_URL}
    api_key: ${WORKER_API_KEY}
    model: ${WORKER_MODEL}
    temperature: 0.2
    max_iterations: 60
  judge:
    base_url: ${JUDGE_BASE_URL}
    api_key: ${JUDGE_API_KEY}
    model: ${JUDGE_MODEL}
    temperature: 0.0
    max_iterations: 20
```

**Use a different model family for the Judge.** A judge sharing the Worker's weights shares its blind spots, and will confidently approve the same mistake twice.

## 10. Out of scope (v1)

- No web UI. CLI and files only.
- No multi-repo orchestration.
- No automatic task generation from prose. Tasks are authored by humans.
- No fine-tuning, no RAG, no vector store. If the codebase does not fit in a task's context, that is a task-decomposition problem.

---

*For architecture, state model, data contracts, agent contracts, the verification ladder, failure taxonomy, milestones and acceptance tests, see `BUILD.md`.*
