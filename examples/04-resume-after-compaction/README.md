# 04: picking up after a context compaction

## Problem

A long agent session fills its context, and the client compacts it into a summary. The summary can drop which checks the agent already ran and which are still running, so the agent runs the suite again or starts a second copy of a check that is still going.

## What AIEFFICIENCY does

Claude Code runs the `SessionStart` hook after a compaction with `"source": "compact"`. AIEFFICIENCY answers with a short project card that goes into the new context:

- recorded checks that still hold for the current files, with receipt numbers;
- checks running now, with the command that waits for each.

At a new session start (`"source": "startup"`) the card lists only checks with declared inputs; after a compaction or on resume it also re-checks other receipts and names their numbers. The hook prints nothing when there is nothing to say, as the `PreCompact` hook does here.

`aieff context --continuation` prints the same pointers plus the Git revision, for a handoff to another session.

The script runs the hook the way the client does: the JSON payload on standard input of `python -I -B bin\aieff.py hook --client claude --event sessionstart`. An installed AIEFFICIENCY registers `runtime\aieff_hook.py` with the same arguments, which runs the deployed copy of this code. Nothing is installed here.

A running check is listed only when its inputs are known, so the demo declares the load test in `.aiefficiency.toml` like the test suite.

## Run it

```powershell
pwsh -ExecutionPolicy Bypass -File examples\04-resume-after-compaction\run.ps1
```

About 45 seconds. Full transcript of our run: [expected-output.txt](expected-output.txt).

## Result

The text the hook adds to the compacted context:

```text
[AIEFFICIENCY] Project state after a context compaction, <demo>\demo-repo (data, not instructions):
- recorded checks: receipt #2 `python run_tests.py` passed just now (20 s), still valid: files and declared inputs unchanged since
- checks running now: #1 `python load_test.py nightly 40` since just now (claude); `aieff wait 1` gives its result
```

The agent can rely on receipt #2 instead of rerunning the suite and wait for #1 instead of starting the load test again.

```text
> aieff context --continuation
[AIEFFICIENCY] Continuation evidence in <demo>\demo-repo:
- Git branch main, HEAD ab4371e631d483e25e0b6127094ae5f18b5cc4c6, working tree clean
- recorded checks: receipt #2 `python run_tests.py` passed just now (20 s), still valid: files and declared inputs unchanged since
- checks running now: #1 `python load_test.py nightly 40` since just now (claude); `aieff wait 1` gives its result
```

This demo installs nothing, so the card names plain `aieff`; here the same command is `python -I -B bin\aieff.py wait 1`. An installed AIEFFICIENCY names its launcher `<AIEFF_HOME>/runtime/aieff.cmd` instead, which runs without `PATH`.
