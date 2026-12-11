# Usage

This page is for the people and agents who use AIEFFICIENCY day to day: check receipts, when an earlier result is reused, how to wait in each client, the signals for long checks, the session-start card, lessons and reports. Every command and option is listed in [cli.md](cli.md).

## Two entry points

| Entry point | For | Commands |
|---|---|---|
| `aieff` on `PATH` (`<AIEFF_HOME>\runtime\aieff.exe` in PowerShell and cmd, `runtime\aieff` in Git Bash, `runtime\aieff.cmd` as a fallback) | agents and everyday use; runs the deployed release, the same code the hooks run | `run`, `result`, `wait`, `cancel`, `plan`, `lesson`, `context`, `mark`, `ingest`, `report`, `rules`, `slot`, `status`, `watchdog`, `advisor-record`, `tasks`, `disable`, `enable`, `gc`, `update`, `backup`, `doctor` |
| `python -I -B <AIEFF_HOME>\bin\aieff.py` | maintenance from the repository | `install`, `uninstall`, `deploy`, `rollback`, `restore-state`; `doctor` runs from either entry point |

Maintenance commands refuse to run from the deployed release and name the repository entry point instead. Unfinished edits in the repository never affect agents until `deploy`.

### Windows launchers

`install` writes three launchers into `runtime\`:

| Launcher | Used by | Arguments |
|---|---|---|
| `aieff.exe` | PowerShell and cmd (Windows picks `.exe` before `.cmd` for a bare `aieff`) | Forwards the original command line to Python unchanged, including line breaks, `| & ^ < >`, `%VAR%` and quotes. Built from [bin/launcher/aieff_launcher.c](../bin/launcher/aieff_launcher.c); `bin\launcher\build.cmd` rebuilds it with the Microsoft C compiler. |
| `aieff` (no extension) | Git Bash, which does not run `.cmd` files by name | Passed by bash as separate arguments. |
| `aieff.cmd` | Anything that calls it by full name | `cmd.exe` re-parses the arguments: it refuses a check whose argument contains a line break (exit 2, before any run), and it can change `| & ^ < >`, `%VAR%` and quotes in an argument the calling shell did not quote. Pass such a check through `aieff.exe`, or put it in a script file. |

If `bin\launcher\aieff_launcher.exe` is missing (for example you deleted it to build your own), `install` skips `aieff.exe` and the other two launchers still work.

## Check receipts

A receipt is a record of one check that any agent, subagent or later session can find and rely on. It holds the proven outcome, who ran it and when, the project state at the start and whether files changed while it ran, the environment signature, the last lines of output and the path to the full log.

| Command | What it does |
|---|---|
| `aieff run -- <command and arguments>` | Runs the check and prints a receipt when it ends: outcome, runner summary, author and time, project state, output tail, log path. The exit code is the check's own exit code. |
| `aieff run --background -- <command>` | Starts the check detached and returns the receipt number at once. In Claude Code, running a plain `aieff run` with `run_in_background` works too. |
| `aieff run --input <path> -- <command>` | Adds a file or folder the check reads that the project snapshot does not cover (an ignored `Artifacts/` folder, test data outside the project). Its content is hashed (SHA-256) into the receipt, so reuse and validity account for it. Repeatable. |
| `aieff run --progress-file <path> -- <command>` | For a check that writes progress to its own log: `aieff result` and `aieff wait` show that file's last line and its age while the check runs. |
| `aieff wait <id> [<id>...] --timeout <s>` | Blocks until the check ends and returns as soon as it does (no polling). `--any` returns when the first of several ends. When the check is still running at the timeout, it suggests one timeout that fits the past runs of that check. |
| `aieff result <id>` | The outcome, its origin, and whether it still holds for the current files and environment. `--command <text>` finds the newest receipt whose command contains the text; `--list` shows recent receipts of the project; `--lines N` shows more of the log. |
| `aieff cancel <id>` | Stops the check's whole process tree; the receipt becomes `interrupted`. |
| `aieff plan [--base <rev>]` | Changed files, targeted checks with reasons, reasons to widen to the full check, files no test covers, and receipts that hold for the current inputs. |

### Outcomes

| Outcome | Meaning |
|---|---|
| `PASSED` | Proven: by a strict reading of the runner's final summary (pytest, unittest, node test, jest, cargo, tsc and others), or by the exit code of a command that ran without a shell pipeline around it. For cargo, the `test result` lines of all test binaries in the whole log are added up. |
| `FAILED` | A failure sign was found. In a compound command, a failure in any part wins over a "passed" summary from another part. |
| `FINISHED, outcome not proven` | The command ended, but nothing proves the outcome (for example `pytest | tail -5; echo EXIT=$?`, whose exit code is that of `echo`). |
| `INTERRUPTED` | Cancelled or timed out. |
| `UNKNOWN` (`lost`) | The runner ended without writing a result. |

A receipt whose project files changed while the check ran "does not describe one state" and is never reused. Files the check writes itself (for example its JUnit report or a build folder) do not count as such a change.

The first line of `aieff result` and of `aieff wait` names the state in one word: `PASSED`, `FAILED`, `RUNNING`, `QUEUED` (waiting for the machine slot), `STALE` (passed, but files changed since), `INTERRUPTED`, `LOST`, `UNPROVEN`, `INCOMPLETE` or `NO_RESULT_YET`. Read the state from that word rather than from the exit code: `pwsh -Command` turns exit codes 2 and 3 into 1. The JSON output has the same value in `state`.

A measurement or probe that is not a test runner can report its own criteria on one output line, `AIEFF-RESULT: pass=2 fail=1` (or the same as JSON); the receipt shows the last such line next to the outcome.

### Whether a result still holds

`aieff result` reports one of these states:

| State | Meaning |
|---|---|
| `holds` | Same files, same environment: the result applies now. |
| `changed_since` | Project files changed after the run. |
| `changed_during` | Files changed while it ran. |
| `env_changed` | The environment signature differs (another interpreter, packages installed or removed, a relevant variable changed); the message names what changed. |
| `unknown` | The state cannot be compared, for example a folder too large to scan. |

Exit codes of `aieff result` and `aieff wait`: 0 passed (and not known to be stale), 1 failed, 2 usage or state error, 3 still running, 4 passed but no longer holds, 5 interrupted, lost or not proven, 124 `wait` timed out. With several receipts, the first code present in the order 1, 5, 3, 4, 0 wins, so a failure is never masked.

### When an earlier receipt is reused

`aieff run` returns the earlier receipt without running the command again when all of these are true. For the same command typed as a plain shell command, the hook by default adds advice saying when, by whom and with what outcome that check ran, and lets the command run; it holds the repeat instead only in a project with `[gate] hold = true`.

- it is the same check (see below) in the same folder;
- the project snapshot is the same: git HEAD plus the state of changed, untracked and relevant ignored files, or a bounded folder scan without git;
- the environment signature is the same;
- the earlier run passed and took at least `[gate] min_seconds` (15 s; shorter checks are cheap to repeat, and a held call would cost the agent an extra model turn);
- it is not older than `[gate] max_age_minutes` (360);
- no document other than a log changed since (a changed `README.md` cancels reuse even for a check that does not read it; changes of agent journals do not: `WORKLOG*.md`, `night_decisions*.md`, `*journal*.md`, `handoff*.md`, and untracked `*.log`).

When the same check is already running, `aieff run` does not start a second copy; it waits for the running one. A fresher applicable failure always requires a new run.

**Same check.** Output windows and verbosity do not make a different check: `pytest -q | tail -n 15`, `pytest -q | tail -20`, `pytest -q 2>&1 | Select-Object -Last 30` and `pytest -q -v` are one check. A window is stripped only in the shell it belongs to (`tail` in bash, `Select-Object -Last` in PowerShell). A different argument, for example another results folder or `go test -race`, is a different check. Values of known output-only options (`--basetemp`, `--junitxml`, `--html`, `--cov-report`) are ignored after pytest; any unknown or abbreviated option stays part of the key.

**What a check is.** Tests, builds, linters and type checkers are recognised from the command: pytest and `python -m unittest`; `npm`, `pnpm`, `yarn` and `bun` scripts named `test`, `build`, `lint`, `typecheck`, `check`, `verify` or `ci` (and `npm t`); `node --test`, jest, vitest, mocha, Playwright tests, tsc, eslint; `cargo test|build|check|clippy|nextest`; `go test|build|vet`; `dotnet test|build`; Maven and Gradle test or build goals; `ruff check`, mypy, pyright, tox, nox, phpunit, rspec, ctest, `make test|check|build|lint`, `cmake --build`, msbuild. Watch mode, `--help`, `--version` and package installs are excluded. A test file run directly (`python test_x.py`) is a check. Preparation before the check (`$env:NAME='...'`, `NAME=...`, `export NAME=...`, `mkdir -p <folder>`) is allowed and becomes part of the key. Add project-specific commands with `[verify] extra`, and exclude others with `[verify] ignore`.

**Not recorded or not reused:** a check mixed with other steps in one command line (search, writing output to a file and reading it), a check whose output goes to a file (`>`, `| tee`), a command with `cd` in the middle, a command that mentions `aieff` itself (it has its own receipt), a command that names files outside the project, and a pytest node id (`path::test`).

### A deliberate repeat

| | `aieff run --force -- <command>` | The same raw command again |
|---|---|---|
| When it runs | At once, for any agent, even while the same check runs. | At once, with advice about the earlier run. With `[gate] hold = true`: the first call is held (one model turn, no run); the next identical call by the same agent within 30 minutes runs, and that agent is not held again on this state; another agent or session is held again. |
| Result | A new receipt with its own outcome and log; it replaces the old one for everyone. | A hook record; in Codex the outcome comes only from the runner's final line. |
| Use it for | A flaky test, or changes the snapshot cannot see: environment variables, network, a database, an external service, packages outside `.venv` and `node_modules`. | Short commands, or a client without `aieff`. |

### The environment signature

The `.venv` and `node_modules` folders are not part of the project snapshot. Instead each receipt stores a signature of the environment the check ran in:

| Part | Included when | Compared | Not seen |
|---|---|---|---|
| Program | always: the first word of the command after variables and wrappers such as `timeout` | size and modification time of the executable | none stated |
| Python virtual environment | the program is inside a venv (`pyvenv.cfg` next to it), or the command starts with `uv`, `poetry`, `pipenv`, `hatch`, `pdm`, `tox`, `nox` or a `python` outside a venv (then the project's `.venv` is used) | the `site-packages` folder: a package installed, removed or updated changes it | edits inside an installed package; a venv with another name (`venv\`, `env\`) when run through `uv` or `python`; system site-packages |
| `node_modules` | the command starts with `npm`, `npx`, `pnpm`, `yarn`, `bun` or `node` | `node_modules\.package-lock.json` and the folder's modification time | pnpm or yarn installs that change only nested folders; `node_modules` of a nested workspace; global packages |
| Sources outside the project | editable installs and `.pth` paths in the venv, `node_modules` links to outside folders, `path =` dependencies in the root `Cargo.toml` | size and modification time of each file, up to 5,000 files and 0.5 s (otherwise the signature is unknown) | an edit that restores the modification time; `Cargo.toml` of nested workspace members |
| Variables | a fixed list per runner (for example `PYTEST_ADDOPTS`, `PYTHONPATH`, `PYTHONWARNINGS` for pytest) and the variables a project declares | their values | other variables |

Lock files (`uv.lock`, `package-lock.json`) are part of the ordinary snapshot. `.env`, `.env.local`, `.env.test` and `.env.development` in the project root are included even when git ignores them.

When a check depends on things neither the snapshot nor the signature sees, a project can declare its inputs completely; see [configuration.md](configuration.md#declaring-the-inputs-of-a-check). To switch the built-in reuse off and reuse only declared commands, set `[checks] default_inputs = false`.

### Process trees and logs

The runner joins a Windows Job Object with kill-on-close: a client timeout, `aieff cancel` or a crash of the runner stops the whole tree of the check. On other systems a process group is used on cancel and timeout. `--shell` runs the words as one command line through `cmd.exe /d /s /c` (or `sh`).

Logs are kept in `state\out\<project>\run-<id>.log`, masked for secrets line by line and as a whole up to 8 MB, limited to 64 MB, and kept for 30 days (`AIEFF_RETENTION_DAYS`).

## Waiting in each client

`aieff wait --timeout` is in seconds; client tool parameters are in milliseconds. Wait once until the end instead of polling.

| Who | How | Limits | Avoid |
|---|---|---|---|
| Claude Code, main agent | `aieff run` with `run_in_background`, then the completion notification | tool timeout up to 600000 ms | `sleep` loops, a monitor for a single check |
| Claude Code, subagent | the receipt number and one `aieff wait <id> --timeout 170` or less | a subagent's background command moves to the background after 180 s | a series of short waits |
| Codex CLI in the Windows sandbox | `aieff run --timeout <s> -- <command>` once, in an active call. If `exec_command` returns a `session_id`, wait on the same session with an empty `write_stdin` within the remaining time. For a receipt that already runs, `aieff wait <id> --timeout <s>`. | `exec_command` 10000–30000 ms on Windows; empty `write_stdin` 5000–300000 ms | detached `--background` (the sandbox ends leftover processes, and the receipt becomes `lost`) |
| Codex outside the sandbox | `aieff run --background`, then one bounded `aieff wait <id> --timeout <s>` | the client's own limits | short waits, or repeating the command instead of waiting |
| Codex, waiting for subagents | `wait_agent` with `timeout_ms` 300000–3600000; it returns as soon as the agent has news | `timeout_ms` 10000–3600000, default 30000 | chains of 10–60 s `wait_agent` calls; the optional wait hook lengthens the third one ([hooks.md](hooks.md#codex-hook-groups)) |

If a check ends as `lost`, interrupted or with an unknown outcome, look at the receipt and the project state before deciding on a new run.

From the second foreground `sleep` of 30 seconds or more in one agent's shell calls, the hook before the command reminds that agent how to wait for the event instead, and repeats the reminder only every few such calls. It is text only and never blocks the command. Set `AIEFF_SLEEP_HINT=0` to turn it off.

## Signals for long checks

After each recorded check, AIEFFICIENCY reads its per-test results: JUnit XML and, when the log names one (`receipt=<path>.json`), the project's own runner receipt. Other locations are configured in `[results]`. These signals are advice only; nothing here holds or stops a command.

| Signal | When | Where it appears | Guard against false alarms |
|---|---|---|---|
| Shared cause | the same failures (test, message signature without paths, numbers and hashes, same code of the test and its direct imports) occur in another check on another state of the same repository within `[signals] common_window_hours` (48) | after the check (`aieff run`, `result`, `wait`, the hook message), and in the session and subagent card until those tests pass | at least 2 matching tests, or 1 test on 2 other branches; no signal if the test or its direct import changed |
| Probably flaky | on one state (tree, uncommitted changes, packages) the test both failed and passed; or it passed in at least 2 other checks with the same code of the test and everything it imports, with fewer failures than passes | after the check | runs during which files changed are not compared; 3 or more tests that flipped together are treated as an environment change; the soft rule applies only with at most 3 failures not explained by a shared cause |
| Will be stale before it ends | before a check that usually takes at least `[signals] long_check_minutes` (10) or is `[checks] full`, when the branch got 2+ commits in 20 minutes, an `aieff run` of this branch is running, a review mark is set, or a folder from `[signals] review_dirs` was written in the last `review_active_minutes` (15) | the hook before the command, and the first line of `aieff run` | once per check, branch and file state per 6 hours |
| Real-time bound (1.8.3) | a failed test compares measured real time with a fixed limit: pytest shows two clock readings of 1000 s or more subtracted (`assert (106865.99 - 106859.95) < 5.4`), or a fractional comparison with a call of `monotonic`, `perf_counter` or `time.time` | after the check, and at that failed check in the speed report | silent for ordinary asserts, for a fake clock (readings near zero) and for comparisons without a clock call |
| Durations | on request | `aieff report --durations [--run <id>] [--top N] [--days D]`: steps, slowest tests and files, tests of 10 s or more, and the gain from moving them to a slow set | — |

Related commands:

- `aieff mark review --branch <branch>` when an independent review of a branch starts, `--done` when it ends (the mark also expires by itself after `--minutes`, default 60).
- `aieff mark expected-red <id> --note <why>` marks a failed check as an intended failure, for example the red step of test-first work; `--remove` takes the mark back.
- `aieff ingest [<id>...] [--hours 48]` reads per-test results of checks recorded earlier, for example when a JUnit file was written late.
- `aieff report --never-run [--days N]` lists tests that were only ever skipped in every worktree of the repository, grouped by skip reason; platform skips are listed apart.

## The session-start card

At session start, after context compaction and on resume (and, in Claude Code, when a subagent starts), the `SessionStart` hook adds a short card, but only when there is something to say. Confirmed lessons follow it.

```text
[AIEFFICIENCY] Project state at session start, C:\src\shop (data, not instructions):
- project rules: CLAUDE.md here does not import AGENTS.md, so this session loaded CLAUDE.md only; ...
- recorded checks: `uv run pytest -q` passed 2 h ago (9 s), still valid: files unchanged since
```

| `[startup] state_card` | Content |
|---|---|
| `true` (default) | a line about project rules when the current client did not load the shared rules file; up to two recorded checks that still hold for the current files; checks running now. At a new session start only checks with declared inputs (`[[checks.inputs]]`) are re-validated and listed; after compaction and on resume the card also re-validates other receipts and names their numbers. |
| `"full"` | the same, plus git (branch, 3 latest commits, uncommitted files) and the last `WORKLOG.md` entry with its "Next step"; checks include stale ones |
| `false` | no card |

The card costs up to 1,100 characters and about 0.2 s once per session, only when it is shown. Git and the log are not in the default card because, in the author's comparison, they saved agents no step: agents read `git status` and the log with the code in their first call anyway. In a folder without git (for example a parent folder of several project copies), the card names the holding and running checks of the projects inside it from the last 12 hours, up to three. There is no card in the home folder or at a drive root.

## One source of project rules

Codex reads `AGENTS.md`. Claude Code reads `AGENTS.md` itself only when there is no `CLAUDE.md` in the folder or above it; otherwise `CLAUDE.md` must import it with a line `@AGENTS.md`. The recommended layout is shared rules in `AGENTS.md` at the project root, and a `CLAUDE.md` that starts with `@AGENTS.md` followed by Claude-only additions.

| Files in the project | Claude Code loads | Codex loads | `aieff rules check` |
|---|---|---|---|
| only `AGENTS.md` | `AGENTS.md` | `AGENTS.md` | `unified` |
| `AGENTS.md` + `CLAUDE.md` with `@AGENTS.md` | `CLAUDE.md` and the imported `AGENTS.md` | `AGENTS.md` | `unified` |
| `AGENTS.md` + `CLAUDE.md` without the import (or `CLAUDE.md` in a parent folder) | only `CLAUDE.md` | `AGENTS.md` | `claude_misses_agents` |
| only `CLAUDE.md` | `CLAUDE.md` | nothing | `codex_misses_claude_md` |

- `aieff rules check [<folder>...]` shows what each client loads (the current folder by default).
- `aieff rules connect <folder>` adds `@AGENTS.md` at the top of the project's `CLAUDE.md`, with a backup in `state\backups\project-rules\`. It edits nothing else and refuses when there is no `AGENTS.md`: moving rules into `AGENTS.md` is your decision.
- `aieff rules connect --tasks [--dry-run] <folder>` also keeps a managed block about [priority tasks](#priority-tasks) in the project's `AGENTS.md`, between `<!-- AIEFFICIENCY tasks: start -->` and `<!-- AIEFFICIENCY tasks: end -->`, creating the file when there is none, and adds the `@AGENTS.md` import where needed. It backs up what it changes and refuses (exit code 2) when the markers are damaged; `--dry-run` shows the change and writes nothing.
- The card adds one line only for the client that missed the shared rules.

Claude Code's general-purpose and custom subagents receive `CLAUDE.md` with its imports and the AIEFFICIENCY block; the built-in Explore, Plan and web-fetch subagents start without them by design of Claude Code.

## Lessons

A lesson is a piece of confirmed experience with the conditions it applies under: problem, action, evidence, when it applies. The cycle is: signal or finding, check it in the project, record a lesson, see it at the start of the next sessions, review it.

```powershell
aieff lesson add --project C:\src\shop --text "<what to do>" --applies "<when it applies>" --evidence "<what showed it>" --status confirmed
aieff lesson list --project C:\src\shop                 # --all also shows retired lessons
aieff lesson confirm P-1a2b3c --project C:\src\shop --note "<why>"
aieff lesson retire  P-1a2b3c --project C:\src\shop --note "<replaced by ...>"
aieff lesson promote P-1a2b3c --project C:\src\shop --evidence "<evidence>"   # candidate for all projects
aieff lesson confirm G-4d5e6f --note "<why>"                                   # accept it for all projects
aieff context --query "<words or lesson id>" [--role main|subagent]           # find a confirmed lesson
```

- Project lessons (`P-...`) live in `state\projects\<id>\lessons.jsonl`, outside the project folder, so they work without git and without write access to the project.
- Lessons for all projects (`G-...`) live in `<AIEFF_HOME>\knowledge\lessons.jsonl`. A candidate comes from `promote` or `add --scope global` and reaches other projects only after a separate `confirm`.
- At session start only confirmed lessons are shown: this project's first, then the global ones, up to 5 lines and 900 characters. Lessons past their review date are marked "review due" (`--review-days`, default 90). `--role` limits a lesson to the main agent or to subagents; `--command-contains` shows it next to matching commands.
- The files are append-only: confirmation, review and retirement are new records. A lesson's text never changes; a better wording is a new lesson, and the old one is retired with a reference to it.

## Reports

| Command | What it shows |
|---|---|
| `aieff report [--days 7] [--project <folder>] [--json]` | checks, held repeats, accepted and repeated holds, estimated time saved, hook cost |
| `aieff report --value [--days 14]` | value summary from recorded data: hook cost by layer and per 1,000 commands, estimated savings, checks with an unknown outcome, machine-slot runs, errors per 10,000 calls, size of the rules block and the card |
| `aieff report --repository` | activity across all worktrees of one git repository |
| `aieff report --summary [--from <date>] [--to <date>]` | compact repository totals over a period |
| `aieff report --session <id> --client claude\|codex [--compare <id>]` | one session: tool calls, receipts, waits, repeated failures and alternating checks, with attribution marked `unknown` where it cannot be proven |
| `aieff report --current` | the same for the current client session, when its identity is available |
| `aieff report --durations` / `--never-run` | see [Signals for long checks](#signals-for-long-checks) |
| `aieff report --speed --run <id> [--json]` | the session's long checks, time lost to flaky failures, replay estimates and first-failure timing when present; checks that started on a busy machine are marked and kept out of the medians |
| `aieff report --compare <N> <M> [--json]` | per test file: tests new in check M, tests that vanished, and shared tests whose time or outcome changed; steps when JUnit results are missing; a verdict line: helped, not visible, worse or insufficient data (thresholds 20% and 1 s, 50% when only one of the two ran under load; a red check after a green one is worse) |
| `aieff report --losses --days 7` | measured waits and time losses alongside signals that still need confirmation, grouped by repository (the worktrees of one repository count together) |

## Priority tasks

Since 1.9.7 the Advisor's answer ends with a `PRIORITY` block that names its top remedy, one key per line:

```text
PRIORITY: <remedy id from the table>
Action: <what the lead changes, in one sentence>
Decider: lead | owner | maintainer
Verify: <the narrowest check that the remedy works>
Metric: step:<step> | tests_total | wall | failures:<test or file>
Expected: <gain per run and how it was counted>     (optional)
Supersedes: <the task this one replaces>             (optional)
```

Recording the answer with `aieff advisor-record` makes that remedy a task of the repository, shared by all its worktrees and sessions. The same id in a later answer is the same task, with a higher repeat count. `Decider: owner` or `maintainer` creates the task as `escalated`, for the owner. A block with an error creates no task: the command says why, and the lead records a corrected block with `--priority-file`. `PRIORITY: none` means no task. Tasks are kept in `state\speed\tasks.json` and move to a new state generation with the rest of the state.

```powershell
aieff tasks [--project <folder>] [--all] [--json]
aieff tasks take <id>
aieff tasks resolve <id> --applied --evidence <commit|#N|#N,#M>
aieff tasks resolve <id> --declined "<why>"
aieff tasks resolve <id> --escalated "<what the owner decides>"
```

Exit codes: 0 done, 2 refused with a reason, 3 the task file is busy (repeat in a few seconds).

| Status | Meaning |
|---|---|
| `open`, `taken` | The lead, or an executor it named, takes the task. A claim lapses when the taking session shows no activity for 30 minutes (a new `take`, or a check it ran); repeat `take` to keep a long claim. |
| `applied` | Needs evidence: a commit in the repository, or finished receipts. A pair `#N,#M` (before and after) gives a verdict by the task's metric, as in `report --compare`. A flaky-test remedy (`failures:<test>`) is judged by that test's failures in 5 checks after the change against the last 10 before it. A pair can be added later with `--applied --evidence #N,#M` again. |
| `declined` | Only by the session that took the task, with a reason. |
| `escalated` | For the owner, with what the owner decides. |
| `superseded`, `expired` | Replaced by a later task, or 72 hours without a resolution. An expired task stays listed. |

AIEFFICIENCY records who took and who resolved a task; it does not check roles. The lead sees one line, the same everywhere:

```text
[AIEFFICIENCY] PRIORITY TASK <id> for this repository's lead, before the next full check: <action>. Verify: <check>. Take it: `aieff tasks take <id>`; resolve: ...
```

| Where | Who sees it | When |
|---|---|---|
| `aieff` output | any client, with or without hooks | the last line of `aieff run`, `result` and `wait`, and the `priority_task` field of their `--json`; the first line is still the receipt state. A subagent that the hook names does not get it from `run`; `result` and `wait` cannot tell a subagent apart. |
| Session-start card | the main agent of Claude Code and Codex | after the card at start, on resume and after compaction; never subagents |
| Before a check | the main agent of Claude Code and Codex | from the hook before a check command; ordinary commands do nothing new |
| `OPEN_TASKS.md` | the owner | next to the speed reports (`[speed] report_dir` when Git ignores that folder, otherwise `state\speed\reports\<project>\`), rewritten on every change; `aieff tasks` names the path |

Only the oldest open task of a repository is shown; the others as "N more: `aieff tasks`". Nothing blocks a check: the line is a reminder. `aieff rules connect --tasks` keeps a managed block with these roles and commands in the project's `AGENTS.md` (see [One source of project rules](#one-source-of-project-rules)).

## Heavy checks and the machine slot

Heavy checks running side by side slow each other down and can make timing-sensitive tests fail. The machine slot lets one participating heavy check run at a time on the computer, across projects and agents; light checks never wait.

Use `aieff run --heavy -- <command>` for a load test or benchmark. Such a measurement holds the machine alone: it never runs as a side check, nothing starts beside it, and before it starts it waits up to 4 minutes for a running side check to end (then it starts anyway, and its receipt says so). The slot is also taken automatically for declared full checks, recognized `run_checks --full` calls and pytest with two or more xdist workers; these may still use the side lane. Direct commands run outside the slot.

| Rule | Default (`[slot]` in `.aiefficiency.toml`) |
|---|---|
| A declared full check whose median over earlier passing runs is under `light_full_s` and that uses no xdist workers does not take the slot | 60 s, from at least `min_runs` (3) runs |
| Side lane: one short check (expected up to `side_max_s`) may start beside a holder that declared an expected run of at least `side_holder_min`; never beside a holder of unknown duration or a `--heavy` measurement, never two side checks at once | 120 s beside 30 min |
| A request that has waited longer than `max_wait_min` is served before every request that arrived later, whatever its kind | 20 min |

The expected run time comes from the median of the same command's earlier passing runs in the same folder. When the folder has fewer than `min_runs` of them, up to 20 passing runs of the same command in other worktrees of the same repository are used. A path inside the folder is compared relative to it; a path outside it given as an option value (`--basetemp X`, `--junitxml=X`) is compared by file name only. A check without that history can declare its run time: `aieff run --expect <minutes> -- <command>`. Add `--heavy` only for a measurement: it then holds the machine alone, so a short check declared this way no longer gets the side lane and a long one opens none beside it.

`aieff slot` shows the holder with its expected end, and each waiter with its place in the queue and time waited; a waiting receipt reads `QUEUED`. A holder started by `aieff run` writes a heartbeat file next to the lock every 30 seconds, and `aieff slot` shows its activity, for example `activity: CPU idle for 12 min, output 11 min ago`. When neither CPU use nor output has moved for 10 minutes, and the holder is past its expected end when that is known, `aieff slot` and the waiting receipts print `WARNING: the slot's holder shows no progress` with where to look. Nothing is stopped. A holder that publishes no heartbeat shows `activity unknown`.

Every `aieff run` also records the machine load on Windows, measured at the start and the end of the check: the CPU seconds of the check's own processes, finished ones included, and the busy cores of other work. `aieff result` shows it as one line, for example `machine load: this check used 412 CPU s (~6.8 cores on average); other work ~9.1 of 16 logical CPUs (ran under load)`, and `--json` as a `load` field. The speed report uses it to mark checks that ran on a busy machine.

An external runner can participate by implementing the [machine-slot protocol](../src/aiefficiency/machine_slot.py). Set `AIEFF_MACHINE_LOCK` consistently when using a custom lock path. Set `AIEFF_RUN_CHECKS_OWNS_SLOT=1` only for an invocation whose `run_checks` wrapper implements that same shared protocol; its `--full` runs are still recorded in the slot history, as a bypass with the reason `runner_lock` (or `slot_off` / `nested` when the slot is off or the run is nested in a holder). The default lock path uses the OS temporary directory and the name `aiefficiency_machine_slot.lock`.

## Setting up a project runner

1. Make the runner print a recognized test summary and write JUnit results for long or full checks. Put generated results in a Git-ignored folder and add the output directory to `[fingerprint] ignore`. See the [working example](setup.md#2-connect-a-project).
2. Declare the full command, the changes that require it, and targeted rules. [Configuration](configuration.md#aieff-plan-policy).
3. If the runner writes a JSON receipt, print `receipt=<path>.json` or configure its location. Record the tree and change state, outcome, duration, worker count, JUnit path and any step timing available. To estimate early stopping, record `first_failure_s` from the start of the pytest step and `after_first_failure_s` for elapsed time after the first failure. Both values belong on the relevant item in `steps`.
4. Route full and heavy checks through `aieff run`. When a compatible runner offers `--fail-fast` for diagnosis, identify the resulting receipt with `options.fail_fast = true` and `partial = true`. Run one complete passing check on the final tree to validate a merge.
5. When a long check fails on purpose, mark it with `aieff mark expected-red <id> --note "<reason>"` within five minutes. Leave genuine or suspected intermittent failures unmarked so the speed report can surface them.

```json
{
  "steps": [
    {
      "name": "pytest",
      "duration_s": 600,
      "first_failure_s": 120,
      "after_first_failure_s": 480
    }
  ]
}
```

The reports read only what AIEFFICIENCY itself recorded. Time saved is an estimate from the durations of the earlier runs that were reused; token savings are not measured.

`aieff context --continuation [--checkpoint <file>]` prints the current revision and receipt pointers for a handoff to another session. `aieff plan --preflight` adds checks that are already running with the same inputs and overlaps with linked worktrees; `--independent` plans a fresh `run --force` without reuse advice.

## Process watchdog

```powershell
aieff watchdog scan --json --interval 1 --project C:\src\shop
aieff watchdog watch --period 30 --count 4 --json
```

The watchdog reads the Windows process list and measures each process it may open twice over a short interval (CPU time, I/O operations, working set, private bytes). It finds Claude Code and Codex processes and their descendants along verified parent links, compares the result with earlier scans and reports facts with evidence. It never stops, suspends or signals a process, makes no network or model calls, and masks command lines in its findings.

| Finding | Meaning |
|---|---|
| `sustained_high_cpu` | continuously measured high load (0.9 core over 300 s); a gap in measurements resets the window |
| `no_observable_progress` | an expected independent signal is overdue; low confidence, since a missing I/O signal and age alone do not mean a hang |
| `orphan`, `outlived_session` | a process outlived its confirmed parent or session by at least 30 s |
| `memory_high`, `memory_growth`, `child_accumulation`, `cores_contested` | high memory (4 GiB) or growth (1 GiB and doubling in 10 minutes), many idle branches, contended cores (80% load) |

Process identity is the PID together with its exact creation time, so a reused PID starts with an empty history. Attribution to an agent, session or receipt comes only from evidence (a verified parent chain, an exact receipt, the exact working folder); otherwise it is `unknown`. History is kept per consumer in `state\watchdog`; `--no-state` skips it. The JSON output follows the contract `aieff.watchdog/1` with `observe_only: true`. Thresholds other than the CPU rule and the 30 s grace have no calibration data yet.
