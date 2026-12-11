# AGENTS.md — demo project rules

## Stack

- Language: Python 3.11+ (standard library only)
- Package: `calc/`
- Build: `python3 -m compileall -q calc`
- Test: `python3 -m unittest discover -s tests -t .` (no test suite in this demo; use task verify commands)
- Lint: `python3 -m compileall -q calc`

## Commands

- Build: `python3 -m compileall -q calc`
- Verify: the task's own `verify` commands

## Rules

- Do not modify files outside the task's `allowed_paths`.
- Do not modify `calc/__init__.py`, this file, or any task file.
- Do not add third-party dependencies. Standard library only.
- Do not reformat unrelated code.
- Keep changes minimal and focused on the task.
- Every public function needs a docstring.

## Do not touch

- `ai-team/` (harness bookkeeping)
- `.git/`
- `calc/__init__.py` unless a task explicitly allows it
