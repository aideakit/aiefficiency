# Examples

Six short scenarios you can run on your own machine. Each one builds a throwaway demo Git repository, plays one or more coding agents with the `aieff` CLI (and, where the scenario needs it, the hook the way Claude Code calls it), and prints what AIEFFICIENCY answers.

| Example | Problem | What AIEFFICIENCY does | Run time |
|---|---|---|---|
| [01-shared-receipt](01-shared-receipt/) | Two or three agents want the same 20-second test suite. | The second agent waits for the run already going; the third gets its receipt instead of a rerun. One run serves all three. | ~25 s |
| [02-heavy-checks-queue](02-heavy-checks-queue/) | Several agents start heavy checks at once and slow each other down. | One check holds the machine slot, the others read `QUEUED`; `aieff slot` shows holder and queue; a short `--heavy` check queues too, because a measurement holds the machine alone. | ~2 min |
| [03-code-changed-during-check](03-code-changed-during-check/) | A file is edited while the check runs, so its result describes no single state. | The receipt names the changed file while the check still runs, says it does not describe one state, and is never reused. | ~45 s |
| [04-resume-after-compaction](04-resume-after-compaction/) | The agent's context is compacted and it no longer knows what it ran. | The `SessionStart` hook (source `compact`) lists the checks that still hold and the ones running now; `aieff context --continuation` prints the same pointers for a handoff. | ~45 s |
| [05-check-got-slower](05-check-got-slower/) | The full check suddenly takes much longer than usual. | `aieff report --speed --run <id>` names the slowdown as a ratio to the median of the earlier passing runs. | ~50 s |
| [06-advisor-finds-a-loss](06-advisor-finds-a-loss/) | A long check fails and nobody looks at what it cost. | The lead agent gets a request line and a task file for a read-only advisor; the advisor's answer is recorded with `aieff advisor-record`, appears in the speed report, and its `PRIORITY` remedy becomes a repository task. No model is called in the demo. | ~30 s |

Run times are from one run on a desktop PC; most of each run is the demo tests sleeping.

## Prerequisites

- Windows (the tested platform), with Windows PowerShell 5.1 or PowerShell 7.
- Python 3.11 or newer as `python` on `PATH`, or pass `-Python <path to python.exe>` (a path without spaces: examples 05 and 06 write it into a `[checks] full` command line).
- Git on `PATH`.
- This repository cloned. Nothing has to be installed: the examples run the CLI straight from the checkout (`python -I -B bin\aieff.py ...`), and none of them needs `aieff install`.

## Running an example

```powershell
cd <your clone>
pwsh -ExecutionPolicy Bypass -File examples\01-shared-receipt\run.ps1
# or: powershell -ExecutionPolicy Bypass -File examples\01-shared-receipt\run.ps1 -WorkDir D:\scratch -Python C:\Python312\python.exe
```

Each script prints a transcript: `===` and `---` lines are the script's own narration, `> aieff ...` and `> hook ...` lines are the commands, and the lines after them are AIEFFICIENCY's real output. `expected-output.txt` in each folder is the transcript of our run, for comparison.

## Isolation

Every script works inside one demo folder, `<WorkDir>\<example>` (default `WorkDir`: `%TEMP%\aieff-examples`):

| What | Where |
|---|---|
| Demo Git repository | `<demo>\demo-repo` |
| AIEFFICIENCY state (database, logs, speed reports) | `<demo>\aieff-state` (`AIEFF_STATE_DIR`) |
| AIEFFICIENCY home (global lessons, runtime) | `<demo>\aieff-home` (`AIEFF_HOME`) |
| Machine-slot lock | `<demo>\machine-slot.lock` (`AIEFF_MACHINE_LOCK`) |
| Client folders | `CLAUDE_CONFIG_DIR` and `CODEX_HOME` point to `<demo>\client-claude` and `<demo>\client-codex`; in our runs neither folder was created |

The scripts also clear the variables a coding agent sets for its commands (`CLAUDECODE`, `CLAUDE_CODE_*`, `CODEX_*`) and any `AIEFF_*` settings, then set `CLAUDE_CODE_SESSION_ID` themselves to play agents such as `agent-A` or `lead-A`. So nothing points at your real AIEFFICIENCY state, `~/.claude` or `~/.codex`, and the scripts write only inside the demo folder. The environment and the current folder are restored when a script ends. A rerun replaces the demo folder of that example (only a folder these scripts created, marked by `.aieff-demo`); delete `<WorkDir>` when you are done. No admin rights and no network are needed.

The shared setup is in [demo-common.ps1](demo-common.ps1); the demo project the scripts copy is [demo-project/](demo-project/): a tiny module, a unittest suite whose tests sleep to stand in for real work, a runner that writes a JUnit report, and a stand-in load test. All of it is demo data.

## About the captured output

`expected-output.txt` files come from one demo run. They are anonymised: the demo folder reads `<demo>`, the checkout `<aieff>`, clock times `<time>`, process IDs `<pid>`, and hashes derived from local paths `<project-id>` or `<case>`. Receipt numbers, durations and Git hashes are kept (the demo commits use a fixed author and date; a checkout with other line endings still gets other hashes). Your run will differ in times, paths, possibly Git hashes, the `machine load` figures, and a few tenths of a second.

Advice lines name the command as plain `aieff`: these demos do not install, so there is no runtime launcher; the same command is `python -I -B bin\aieff.py`. An installed AIEFFICIENCY names `<AIEFF_HOME>\runtime\aieff.cmd` instead.
