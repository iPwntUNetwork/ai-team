# ai-team harness

A deterministic batch runner for pre-written coding tasks. The Manager is code;
the Worker writes code; the Judge assesses it; every step is gated by executable
verification and recorded on disk.

The product specification is in [`../README.md`](../README.md) and the
engineering blueprint is in [`../BUILD.md`](../BUILD.md). This file is the
operator's runbook.

## Requirements

- Python 3.11 or newer (standard library only; no third-party packages)
- Git
- Bash (the wrapper and regression suite use it)
- An OpenAI-compatible endpoint for the Worker, Judge, and Planner, or mock mode

## Layout

```
project-root/
├── harness/                  # this tool
│   ├── bin/harness           # run without installing
│   ├── config/base.yaml      # defaults
│   ├── config/.env.example   # secret template
│   ├── prompts/              # Worker, Judge and Planner prompts
│   ├── src/ai_team/          # implementation
│   └── tests/                # unit + end-to-end tests
├── ai-team/                  # run data (files are the source of truth)
│   ├── AGENTS.md
│   ├── tasks/<stage>/pNNN.md
│   ├── state/                # mutable JSON, one file per task
│   ├── logs/                 # human-readable attempt logs
│   ├── verdicts/             # Judge verdict JSON
│   ├── runs/                 # raw per-attempt artifacts
│   ├── escalations/          # actionable human reports
│   └── verify/all.sh         # accumulated regression suite
└── workspace/                # target repository (separate git repo)
```

Never put harness bookkeeping inside `workspace/`; it would pollute every
commit and make the scope fence meaningless.

## Configure

```bash
cp harness/config/.env.example harness/config/.env
$EDITOR harness/config/.env
```

All endpoints are OpenAI-compatible (`/v1/chat/completions`). Set a different
model family for the Judge than for the Worker. Required variables:

```text
WORKER_BASE_URL WORKER_API_KEY WORKER_MODEL
JUDGE_BASE_URL  JUDGE_API_KEY  JUDGE_MODEL
```

`WORKER_FALLBACK_MODEL` and `JUDGE_FALLBACK_MODEL` are optional. Real environment
variables override `.env`, and `.env` never overrides a real variable.

## Run

From the project root:

```bash
./harness/bin/harness lint                 # validate every task
./harness/bin/harness plan                 # dependency order, no model calls
./harness/bin/harness run --dry-run        # write prompts, call nothing
./harness/bin/harness run                  # execute eligible tasks
./harness/bin/harness status               # regenerate STATUS.md
./harness/bin/harness cost                 # per-task and total cost
```

Other commands:

```bash
./harness/bin/harness recover              # clear a stale lock, reset RUNNING tasks
./harness/bin/harness resolve p001 --action retry
./harness/bin/harness resolve p001 --action skip
./harness/bin/harness resolve p001 --action edit-spec
./harness/bin/harness unblock p001         # BLOCKED -> PENDING
./harness/bin/harness approve stage-01     # release a stage gate
./harness/bin/harness replay p001 --attempt 2
```

`run` is idempotent: once every task is final it makes no model calls, commits,
or new attempts. It refuses to start against a live lock or a dirty workspace.

## Author tasks with the Planner

If you have a goal but no task files yet, use the interactive Planner:

```bash
./harness/bin/harness author          # alias: plan-chat
```

Describe what you want to build in ordinary prose. The Planner asks focused
questions, then, when you type `/generate`, returns a complete build guide. The
harness validates the guide with the same parser used by `lint` and writes one
task file per unit of work:

```text
ai-team/tasks/<stage>/pNNN.md
```

The guide is a single JSON object (`project`, `summary`, `tasks`). Each task
carries `id`, `title`, `stage`, `depends_on`, `allowed_paths`, `verify`, and the
body sections (`context`, `requirements`, `acceptance_criteria`, `out_of_scope`).
Ids are normalized to `p001`, `p002`, ...; dangling dependencies, cycles,
missing verification, invalid globs, and duplicate ids are rejected before
anything is written. Existing task files are never overwritten without
`--force`, and a new guide is validated together with the tasks already in the
target directory, so incremental authoring stays safe.

Chat commands:

```text
/generate   ask the Planner for the complete guide now (/done also works)
/save       write the last validated guide
/show       print the last validated guide summary
/help       show the command list
/quit       exit without writing
```

Useful options:

```bash
./harness/bin/harness author --out drafts      # write somewhere else
./harness/bin/harness author --yes             # skip the save confirmation
./harness/bin/harness author --force           # overwrite existing task files
```

The Planner uses the `planner` role. If `PLANNER_*` is not set it reuses the
Worker endpoint and model:

```text
PLANNER_BASE_URL PLANNER_API_KEY PLANNER_MODEL
```

After writing, run `harness lint` and `harness plan` before `harness run`.

## The demo

The repository ships a 20-task demo that builds `workspace/calc`, a tiny
standard-library Python utility package. Tasks are grouped into four stages;
the last task of the first three stages has `human_review: true`, so the run
pauses at each stage boundary until:

```bash
./harness/bin/harness approve stage-01-core
./harness/bin/harness approve stage-02-text
./harness/bin/harness approve stage-03-collections
```

Then continue with `harness run`. The demo is a real workload, not a mock: it
uses the configured Worker and Judge.

The workspace starts with `calc/__init__.py` and a `.gitignore`. Each task
adds one function and verifies it with `python3 -c ...` assertions.

## Verify the harness itself

Tests use a scripted mock provider, so they need no network and no API keys:

```bash
make test          # or: python3 -m unittest discover -s harness/tests -t harness -v
```

The suite covers:

- configuration layering, `.env` precedence, and environment overrides
- the task parser/validator, including the six seeded bad tasks
- Planner rendering, id/dependency normalization, guide validation, and the
  interactive `author` command (including the repair round)
- atomic state writes and crash safety
- scheduler and routing tables
- scope fence, test tampering, CI edits, error suppression, verify mutation
- the L0–L4 ladder, regression attribution, and idempotent suite growth
- end-to-end happy path, retries, reset-to-base, escalation, timeouts,
  environment errors, stage gates, recovery, cost, replay, flake detection, and
  model fallback
- a generated 20-task fixture with a 20-function regression suite

For manual offline experiments, set:

```bash
HARNESS_MOCK=1 HARNESS_MOCK_SCRIPT=/path/to/script.json \
  ./harness/bin/harness run
```

The mock script format is documented in `harness/src/ai_team/llm.py`. The test
suite generates scripts on the fly; copy one from a temporary test project if
you want a starting point.

## Key guarantees

- **Task specs are immutable.** Each task is hashed at load. A mid-run edit
  halts with `SPEC_MUTATED`; use `resolve --action edit-spec` only after review.
- **Attempts are isolated.** Each attempt starts from the integration tip on
  `task/pNNN`; a reissue resets to its recorded base commit.
- **Everything is recorded.** Each attempt has `prompt.md`, `response.json`,
  `events.jsonl`, `diff.patch`, `verify.log`, and `meta.json`.
- **The Judge does not execute commands.** The control plane runs the ladder
  and gives the Judge the output. Evidence-free criteria are downgraded.
- **No model decides routing.** Reason codes drive the router; prose is for
  humans.
- **Merges and tags are deterministic.** A PASS merges with `--no-ff` to the
  integration branch and tags `pNNN-pass`.
