# 01: one check run, three agents served

## Problem

Agent A starts the test suite (20 seconds here, often many minutes in real projects). Agent B needs the same answer and starts the same suite while A's run is still going. Agent C asks again after it passed. Without coordination the suite runs three times on the same files.

## What AIEFFICIENCY does

`aieff run` keeps a receipt for every check: outcome, author, time, the project state at the start and the end, and the log.

- When the same check already runs on the same project state, `aieff run` waits for that run instead of starting a second copy, and prints its receipt.
- When the same check already passed on the same files and environment, `aieff run` returns that receipt without running anything (the run took at least `[gate] min_seconds`, 15 s by default).
- `aieff result <id>` says whether the receipt still holds for the current files.

The demo runner `run_tests.py` is not one of the runners AIEFFICIENCY recognises by itself (pytest, unittest, cargo, npm test ...), so the demo's `.aiefficiency.toml` declares its inputs with a `[[checks.inputs]]` entry. Without it the receipts are kept but never reused ("result validity unknown").

## Run it

```powershell
pwsh -ExecutionPolicy Bypass -File examples\01-shared-receipt\run.ps1
```

About 25 seconds. Full transcript of our run: [expected-output.txt](expected-output.txt).

## Result

Agent B joins A's run:

```text
> aieff run -- python run_tests.py
[AIEFFICIENCY] an identical check #1 (`python run_tests.py`) is already running on this project state since <time> (just now), started by claude session agent-A (recorded by aieff run).
Waiting for it instead of starting a second run (add --force for a separate run).
[AIEFFICIENCY] check #1: PASSED (exit 0)
```

Agent C gets the receipt without a run:

```text
> aieff run -- python run_tests.py
[AIEFFICIENCY] not run again: check #1 (`python run_tests.py`) PASSED (exit 0) at <time> (just now), took 20 s, by claude session agent-A (recorded by aieff run), on the same project state (git HEAD 88964a3a + 0 changed/untracked path(s)). This is that earlier result, not a new run; say so when you report it. For an independent repeat (flakiness, changed environment or external state) add --force.
```

The receipt list shows one run:

```text
> aieff result --list
#1     <time> pass                holds              20 s  claude python run_tests.py
```

The suite ran once (20 s) instead of three times (60 s). `aieff run --force` runs it again on purpose, for example for a flaky test.
