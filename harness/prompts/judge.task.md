## Task criteria

Attempt: {{ATTEMPT}}

{{TASK_FILE}}

## Diff

The diff is exactly `base_commit..attempt_commit`, with no inherited noise.

```diff
{{DIFF}}
```

## Verification output

Every ladder command and its exit code. The harness ran these; you interpret them.

```text
{{VERIFY_LOG}}
```

## File list

`git diff --name-status` (authoritative; the Worker does not self-report this).

```text
{{FILE_LIST}}
```

## Base hashes

Test-file and verify-block hashes from the base commit, for tamper checking.

```text
{{BASE_HASHES}}
```

Return the verdict JSON now.
