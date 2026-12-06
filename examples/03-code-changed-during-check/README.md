# 03: a file changes while the check runs

## Problem

Agent A runs the test suite. Ten seconds in, agent B edits `calc.py`. The suite passes, but the code changed under it, so the green result belongs to neither the old nor the new version for certain. If another agent later reads it as "tests pass on the current files", it relies on a result nobody produced.

## What AIEFFICIENCY does

`aieff run` takes a snapshot of the project (Git HEAD plus changed and untracked files) at the start and at the end of the check, and compares it with the start every `[watch] interval_seconds` while the check runs.

- While the check still runs, its receipt already names the changed file and when it was first seen.
- When the check ends, the receipt says it does not describe a single state, names the files, and is marked `STALE` (exit code 4 of `aieff wait`, not a failure).
- Such a receipt is never reused: the next `aieff run` of the same check runs the suite again.

The demo sets `[watch] interval_seconds = 5` (default 30) so the change is caught while the 20-second suite runs. With `[watch] stop = true` the check would be stopped at the first change instead.

## Run it

```powershell
pwsh -ExecutionPolicy Bypass -File examples\03-code-changed-during-check\run.ps1
```

About 45 seconds. Full transcript of our run: [expected-output.txt](expected-output.txt).

## Result

While the check runs:

```text
> aieff result 1 --lines 0
[AIEFFICIENCY] check #1: RUNNING; exit code 3 means no result yet, not a failure
...
note: project files changed while it runs, 10 s after its start: calc.py
```

When it ends:

```text
> aieff wait 1 --timeout 120 --lines 2
[AIEFFICIENCY] check #1: PASSED (exit 0); STALE: it does not describe the current files (exit code 4, not a failure)
...
result does not describe a single state: project state changed or became unreadable during the check
note: project files changed while it ran: calc.py (first seen 10 s after its start)
```

Agent C's `aieff run` of the same check starts a new run (#2) on the edited files, and that receipt holds:

```text
[AIEFFICIENCY] check #2: PASSED (exit 0)
...
result HOLDS for the current files: files and declared inputs unchanged since it ran (git HEAD 057a6ad2 + 1 changed/untracked path(s))
```
