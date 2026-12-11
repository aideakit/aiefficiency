# Architecture

AIEFFICIENCY is one Python package (`src/aiefficiency`, standard library only) used in two ways: as a hook process that Claude Code and Codex start for their events, and as the `aieff` command line. Both read and write one SQLite database shared by all sessions, agents and projects on the machine.

## Principles

- **Local verification and analytics.** Hooks, receipt matching and speed calculations use deterministic rules over local inputs. AIEFFICIENCY itself calls no model. The Advisor (on by default, `[speed] agent = false` turns it off) is a read-only subagent the session's lead starts in its own client; only `[speed] advisor = "background"` makes AIEFFICIENCY start Claude Code.
- **Fail open.** Any error inside a hook is logged and the hook exits silently with code 0. A guard armed before the payload is read ends any hook call after 6 s. The agent's command is never rewritten or wrapped.
- **Only proven outcomes.** A run counts as passed only when the runner's summary or the command's own exit code proves it. Everything else is failed, not proven, interrupted or lost.
- **A stored result is never passed off as a new run.** A reused receipt, the advice on a repeat and a held repeat say when and by whom the result was produced; a held repeat also asks the agent to report it that way.
- **Advise by default, hold only on request.** Since 1.8.9 the hook only advises on a repeated shell check; it holds one only in a project with `[gate] hold = true`. In the author's measurements holds saved 8.7 minutes in ten days, all in test copies, and each held call costs the agent an extra model turn, so the default no longer stops the agent.
- **No network in hooks.** Hooks make no network calls. The only automatic network access is the optional release check of the Update Manager: a detached process started from `SessionStart` at most once every 24 hours sends one HTTPS `GET` to GitHub Releases, with no project data. `aieff update check` makes the same request on demand, and `aieff update` downloads a release only on an explicit command.
- **Hooks run a deployed release.** The repository sources can be edited, or even broken, without affecting running sessions until `deploy`.
- **Minimal global footprint.** Hook entries in the clients' settings and one managed block in their global instruction files, generated from one source. AIEFFICIENCY never writes Codex trust state and never edits a project's own rules except on an explicit `aieff rules connect`.
- **Hooks are kept only where data shows a net gain.** For example, hooks after file reads were dropped because identical re-reads were 8 of 8,690 in three weeks of the author's transcripts, while each hook call would have cost about 75 ms.

## Components

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/architecture-dark.svg">
  <img alt="Claude Code and Codex send hook events (PreToolUse, PostToolUse, PostToolUseFailure, SessionStart, PreCompact, SubagentStart) and agents call the aieff CLI. Both run the deployed runtime: checkrun and verdict for receipts, classify and fingerprint for the input snapshot, signals and detectors for the card, lessons and repeats, machine_slot for heavy checks, and speed and tasks for reports, advisor requests and priority tasks, all over local state: one SQLite database plus caches of snapshots and receipts. An ordinary shell command leaves at a text screen, before Git, the database or Python's json module load (re loads only for a command that changes folders). The lead agent starts the read-only Advisor and the Maintainer; hooks never start agents." src="diagrams/architecture-light.svg" width="900">
</picture>

| Part | Role |
|---|---|
| Hook launcher `runtime/aieff_hook.py` | The only path written into client settings. It reads `runtime/current`, puts the active release on `sys.path` and runs it. Its text never changes, so Codex approvals survive updates. |
| CLI launchers `runtime/aieff.py`, `aieff.exe`, `aieff.cmd`, `aieff` | The same for the command line, in forms that work in PowerShell, cmd and Git Bash. `aieff.exe` passes the original command line through unchanged ([Windows launchers](usage.md#windows-launchers)). |
| Releases `runtime/releases/<version>-<time>-<hash>/` | Copies of the package published by `deploy`. `runtime/current` names the active and the previous release with the state folder each one uses; `rollback` swaps them. A release with a newer database schema gets its own copy of the state, so the previous release can still run on the old one. |
| State `state/` | `aieff.sqlite3` (WAL mode, short busy timeout), check logs, project lessons, backups, error logs, `update-state.json` (the shared cache of the release check), `speed/` (speed reports, advisor cases and the repositories' priority tasks) and `cache/` (private copies of Git indexes, file contents read for snapshots and parsed project receipts; an entry is used only while the source's size and times match, and a damaged cache file costs only a fresh read). |
| Global lessons `knowledge/lessons.jsonl` | Lessons confirmed for all projects. |
| Managed rules block `rules/agent_rules_block.md` | Written into `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md` by `install`. |

The database records only what AIEFFICIENCY itself observes: verification runs and receipts (`runs`), signals, repeat streaks, per-context counters, per-test results (`tests`, `run_meta`), hook and CLI timings (`measurements`; the older `perf` table is still read but no longer written) and, since schema 10 (1.8.9), one row per heavy `aieff run` that decided about the machine slot (`slot_runs`: arrival, start, wait, lane, outcome or bypass reason) and, since schema 11 (1.9.4), the machine load of each `aieff run` (`machine_busy_cores`, `own_cpu_s`, `logical_cpus`). Rows older than the retention period (30 days) are removed by a cleanup that runs at most once a day from `SessionStart`, or by `aieff gc`. Per-test rows of passing tests are kept for 2 days (7 days for slow ones); failures and skips for 30 days; all rows of a test that ever failed are kept.

## What happens on a shell command

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/smart-verification-dark.svg">
  <img alt="An agent runs a command. A test, build or lint gets a snapshot of its inputs: Git file IDs, declared files and the environment. If it passed before on these inputs, ran 15 s or longer and is at most 6 hours old, aieff run returns the receipt and a plain command gets advice and then runs (held only when a project sets [gate] hold = true); --force runs it again, for example for external state. If the same check is running, aieff run waits for its receipt. Otherwise the check runs and records a receipt: not reusable if its inputs changed during the run, otherwise valid until they change." src="diagrams/smart-verification-light.svg" width="900">
</picture>

0. **Screen the text** (`screen.py`, since 1.8.9). A two-stage text screen decides whether a shell event needs the full path. Stage 1 looks for words and word pairs of checks and hook triggers; stage 2 refines those hits with the exact command rules. An ordinary command leaves the hook here, without opening the database or Git; anything the screen cannot read takes the full path. One ordinary call in 50 is timed and recorded. Since 1.9.9 this path loads neither `json` nor `re`: the event is read by `_fastjson.py` (Python's built-in JSON scanner) and small hand-written readers in `events.py`, each tested against the expression it replaced, and the folder-move rules run only when the command contains a move verb or a `-C`, `--cwd`, `--directory` option. `AIEFF_SCREEN=0` turns the screen off.
1. **Normalise the event** (`events.py`). Claude Code and Codex payloads become one `Event`: client, session, agent, tool kind (shell, wait, read, edit), phase (pre, post, post-failure, session start, compaction, subagent start), command, working folder, output. For Codex, the environment that Codex imposes on every shell command is applied while the event is processed, so the receipt describes the environment the command really ran in.
2. **Classify the command** (`classify.py`). Is it a verification command? The key drops output windows (`| tail -n N`, `| Select-Object -Last N`, `2>&1`) in their own shell, verbosity flags and known output-only options, and keeps everything else. A check mixed with other steps, a redirected check and a command with `cd` in the middle are not keyed.
3. **Find the scope** (`roots.py`, `fingerprint.py`). The project root, then a bounded snapshot: with git, HEAD plus the changed, untracked and relevant ignored files (sizes, times and blob ids, so an unchanged file is not read); without git, a folder walk of at most 20,000 files and 1.5 s. Since 1.9.8 Git runs on a private copy of the project's index in `state/cache/index/` (the project's own index is only read), so a fresh worktree is not re-read file by file on every snapshot; file contents that had to be read are cached in `state/cache/content/` by path, size, times and blob id (1.9.2). A nested repository inside an agent folder of the project (`.worktrees`, `.claude`, `.codex`, `.agents`, `.cursor`, `.vscode`, `.playwright-mcp`) is not an input. The environment signature covers the program, its virtual environment or `node_modules`, sources linked from outside the project and the variables that runner reads.
4. **Decide** (`detectors.py`). Advise, hold (a repeated check only with `[gate] hold = true`; a Python call waiting on an empty standard input always, once) or stay silent. Advice is `additionalContext`; a hold is a `PreToolUse` denial whose reason the model reads.
5. **Record** (`detectors.py`, `verdict.py`, `results.py`, `signals.py`). After the command: the outcome (only when proven), the snapshot before and after, the output tail and a masked log; per-test results from JUnit or the project's runner receipt; signals for long checks.

`aieff run` (`checkrun.py`) follows the same rules but writes the receipt itself, without a client event: it starts the command in a Windows Job Object with kill-on-close, writes a masked log, judges the outcome, compares the snapshot before and after, records the machine load at the start and the end (Windows), and stores the receipt. That is why background checks and checks started from either client are visible to every agent.

## Heavy checks: the machine slot

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/machine-scheduling-dark.svg">
  <img alt="The machine slot. aieff run sends a heavy check (a declared full check, pytest with 2 or more workers, or --heavy) to the slot, unless it is a full check with a median under 60 seconds, which runs at once like a light check; hooks never wait for the slot. The slot holds one heavy check per machine; the others wait in a queue, full checks first and then by arrival, and a wait over 20 minutes goes first. A check of up to 2 minutes may run beside a holder expected to take 30 minutes or more; a --heavy measurement runs alone. aieff slot shows the holder, its activity and the queue, and warns after 10 minutes without progress." src="diagrams/machine-scheduling-light.svg" width="900">
</picture>

The slot is an OS-held lock on one byte of a lock file in the system temporary folder, plus one OS-held ticket file per waiter. A crashed or killed holder releases it with its process, so the slot is never left taken. Only `aieff run` waits for it; hooks never wait. A `--heavy` measurement also takes `<lock>.side`, so no side check starts beside it. The holder started by `aieff run` rewrites `<lock>.beat` every 30 seconds with its CPU time and the time its log last grew, which `aieff slot` turns into the holder's activity and the no-progress warning. External runners can join through the same files; extra JSON fields are ignored by older readers (the contract is at the top of [machine_slot.py](../src/aiefficiency/machine_slot.py)).

## Specialised agents

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/advisor-workflow-dark.svg">
  <img alt="After a long check of 7 minutes or more, pass or fail, the speed report covers the session's long checks of the last 24 hours. On a new red check or a slowdown, the lead gets one advisor request line, at most two a day; a check marked expected-red is skipped. The lead starts a read-only advisor, which ranks remedies and names one in a PRIORITY block. aieff advisor-record turns it into a priority task, shown to the lead until it is resolved. When it is the lead's call, the lead applies it and resolves it with evidence, two receipts or a commit, and AIEFFICIENCY writes a verdict: helped, not visible, worse or insufficient data, which the next advisor request lists. Gate, slot, rule or tool changes are the owner's call." src="diagrams/advisor-workflow-light.svg" width="900">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/maintainer-workflow-dark.svg">
  <img alt="A confirmed case with expected behaviour, observed behaviour and evidence goes to a fresh maintainer, one case per context. It reproduces the case and classifies it as an AIEFFICIENCY defect, configuration, normal policy or a defect of the working project. A defect is fixed as a class on its own branch with a test, checked with targeted tests and the full suite through aieff run, and handed back for merge." src="diagrams/maintainer-workflow-light.svg" width="900">
</picture>

Hooks never start a model. The lead agent starts the Advisor or the Maintainer as a subagent of its own client, with roles from [agents/](../agents/README.md). Only `[speed] advisor = "background"` makes AIEFFICIENCY start Claude Code itself.

## Modules

| Module | Purpose |
|---|---|
| `hook.py` | Hook entry point for both clients; fail-open, 6 s deadline, import-light hot path. |
| `_record.py`, `_lazy.py` | Keep the hot path import-light: a frozen record class without `dataclasses`, a module name that is imported on first use, and regular expressions compiled on first use (`lazy_pattern`). |
| `_fastjson.py` | Reads a hook event's JSON object with Python's built-in scanner, without importing `json` or `re`; any other text goes to `json.loads`, so results and errors stay the same. |
| `screen.py` | The two-stage text screen that lets ordinary shell commands leave the hook without the database or Git. |
| `stdin_python.py` | Recognises a Python call that would wait until the tool's timeout for a program on an empty standard input on Windows. |
| `events.py` | Normalises Claude Code and Codex hook payloads into one `Event`. |
| `classify.py` | Recognises verification commands and builds their keys. |
| `detectors.py` | Per event: add advice, hold a repeat (with `[gate] hold = true`), or stay silent. |
| `fingerprint.py` | Bounded snapshots of the working tree, on a private copy of the Git index and with a cache of file contents, and the environment signature of a check. |
| `roots.py` | Finds the project root of a working folder. |
| `config.py` | Reads `.aiefficiency.toml`. |
| `verdict.py` | Decides the outcome of a run: pass only when proven. |
| `checkrun.py` | Receipts: `aieff run`, `result`, `wait`, `cancel`. |
| `procwin.py` | Process helpers: liveness with PID-reuse protection, waiting on a process, kill-on-close jobs (Windows via ctypes on kernel32; process groups elsewhere). |
| `results.py` | Reads per-test results (JUnit, the project's runner receipt) once a check ends. |
| `project_receipts.py` | Reads finished receipts of an external project runner (`scripts/run_checks.py` format) for reports, with a cache of parsed receipts. |
| `machine_slot.py` | Coordinates participating heavy checks through an OS-backed lock and a queue: light full-check bypass, side lane, queue aging, measurements that hold the machine alone, the holder's activity record. |
| `speed.py`, `speed_agent.py` | Build long-check speed reports and request the read-only Advisor from the lead; record its answers, the status of its proposals and its PRIORITY block. |
| `tasks.py` | Priority tasks of a repository: storage, take and resolve, expiry, verdicts, the task line and `OPEN_TASKS.md`. |
| `run_compare.py` | `aieff report --compare`: per-test or per-step differences between two checks and the verdict; a test's failures before and after a change. |
| `sleep_hint.py` | The reminder about long foreground `sleep` calls. |
| `losses.py` | Reads existing local transcripts and receipts to measure waits and surface possible losses. |
| `backup.py` | Takes local SQLite and project lesson backups. |
| `signals.py` | Shared-cause, flaky-test and "stale before it ends" signals; advice only. |
| `plan.py` | `aieff plan`: changed files, targeted checks, reasons to widen, uncovered files. |
| `execution_advice.py` | The preflight part of `aieff plan`: running checks with the same inputs, overlaps with linked worktrees. |
| `delegation_advice.py` | Before a Claude Code subagent starts: tells the lead about a receipt for a check named in the brief. |
| `startup.py` | The session-start and post-compaction card. |
| `project_rules.py` | `aieff rules check\|connect [--tasks]`: one source of project rules for both clients, and the priority-tasks block in `AGENTS.md`. |
| `lessons.py` | Lessons: append-only JSONL, project and global scope. |
| `messages.py` | The short texts agents see. |
| `redact.py` | Masks common secret forms before command text or output is stored. |
| `store.py` | SQLite store: schema, retention, cleanup. |
| `report.py`, `session_report.py`, `repository_report.py`, `period_summary.py`, `never_run.py` | Read-only reports over the same data. |
| `attribution.py` | Which client, session and subagent an event or receipt belongs to; `unknown` when it cannot be proven. |
| `watchdog.py` | Observe-only watchdog of agent processes (Windows). |
| `value_report.py` | `aieff report --value`: a read-only value summary of recorded hook cost, savings, unknown outcomes, slot runs, errors and context size. |
| `update_manager.py` | `aieff update` and the release check: the 24-hour background check, the shared cache, the session-start notice, and a verified install with backup and automatic rollback. |
| `install.py` | Install, check and remove hooks and the rules block; deploy and roll back releases. |
| `runtime_launch.py`, `runtime_state.py` | Release selection for the launchers; separate state copies for releases with different database schemas. |
| `paths.py` | Locations of the program, the runtime and the state. |
| `cli.py` | The `aieff` command line. |

## Design decisions and the data behind them

These decisions were made from the author's transcripts, A/B rounds and live probes in Claude Code and Codex on Windows. The numbers describe that data, not a general benchmark.

- **Exact repeats are rare, waiting is not.** In three weeks of transcripts (540 Claude Code sessions, 147 Codex sessions, 118 thousand tool calls), exact repeats of a check with no edit in between were 5 of 3,976 runs, and 0 across sessions. The main repeated waste was waiting: 31 series of identical waits in Codex. This moved the focus from holds alone to receipts and single waits.
- **The outcome comes from the summary line, not the exit code.** Agents almost always append `| tail -n N` or `; echo EXIT=$?`, so the exit code the client sees is that of `tail` or `echo`. Trusting it would record false passes; two such false records were observed before the rule was changed.
- **Output windows are the same check.** In the first A/B round, a developer and a reviewer wrote the same check as `| tail -n 15` and `| tail -20`, and nothing was held. The key now strips such windows (at most four, in their own shell; stripping more was quadratic on long command lines).
- **A 15-second threshold.** A held call costs the agent an extra model turn (5–8 s plus re-reading context), so short checks are cheaper to repeat. The same threshold also limits advice and `aieff run` reuse.
- **One Claude Code handler per event, without `if` filters.** A live probe showed that Claude Code runs every matching `if` handler as its own process, and all of them for a command it cannot split. With 16 keyword handlers the hook ran 2.3 times per shell command on average (3,918 launches for 1,681 commands in one day); one handler runs exactly once.
- **The session card shows only what an agent cannot cheaply learn.** The first card included git state and the last log entry; a comparison showed no saved step or second, because agents read them anyway. The default card now holds only the project-rules gap and checks that still hold.
- **Documents count, logs do not.** A changed document cancels reuse even for a check that does not read documents: an extra run is cheaper than trusting a stale result.
- **"Access denied" is not "ended".** In the Codex sandbox, opening a process started outside it fails. A process counts as ended only when its PID is gone from the process list; otherwise its state is unknown and the receipt is left as it is.
- **Receipt author from the process tree.** When both clients' environment variables are present (Codex started from a Claude Code shell, or the reverse), the client is the nearest agent process among the command's parents; without that evidence the receipt says `ambiguous` instead of guessing.
- **Stale-before-it-ends is advice only.** On a busy day 13 of 15 long checks became stale within an hour with or without the advice, so the signal cannot separate those runs from the rest; it is shown once per check, branch and state.
- **Watchdog: age plus CPU is not a hang.** On a labelled set, "old and busy" found 1 of 4 hangs with 2 false alarms in 3; "outlived its verified parent by 30 s" found 3 of 4 with no false alarms in 3. Only the second became a warning.

## Limits of the design

- Databases, network services and most environment variables are outside both the snapshot and the environment signature.
- Codex passes no exit code to hooks and sends no event for a command that went to the background.
- The snapshot compares files at the start and end of a run; a change that is reverted in between is not seen.
- `aieff plan` matches tests statically.
- Watchdog thresholds other than the CPU and orphan rules have no calibration data.
