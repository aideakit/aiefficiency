# Changelog

Versions use `x.y.n` with `n` from 0 to 9; 1.9.10 is a one-off exception.

## 1.9.10

**Upgrading from 1.9.9.** `aieff update` installs it and refreshes the rules block. After a manual update, run `deploy` and then `install --rules-only`. The hook commands and the database schema did not change, so Codex does not ask to approve the hooks again and `rollback` returns to 1.9.9 on the same state.

**Behavior changes**

- The rules block has a policy for `--force`: "Default to `aieff run` without `--force`. Declare additional inputs with `--input`. Use `--force` only when a fresh execution is technically necessary or explicitly requested by the user", followed by when it is necessary (state outside the snapshot, or a project rule that requires an independent run). Nothing blocks `--force`; it is guidance. The block was shortened to stay under 3,000 characters by removing repeated wording; no instruction was dropped. `install` replaces the block in place and leaves the rest of `CLAUDE.md` and `AGENTS.md` unchanged.
- A JUnit import, often inside a post hook, spends about 0.5 s at most on the work of removing old per-test rows (a wait for the database write lock is not counted). On a loaded machine a cold read of the rows to remove once took 6 s and hit the hook deadline. Past the budget the rows stay for the next import or the daily cleanup.
- `aieff run -- … run_checks.py --full` that goes without the slot now gets a row in the slot history (`slot_runs`) with its start and end, like other heavy checks: bypass `runner_lock` when the runner takes the shared lock itself (`AIEFF_RUN_CHECKS_OWNS_SLOT=1`), `slot_off` or `nested` in those cases. The slot behaves as before.

## 1.9.9

This release follows 1.9.1 on GitHub and includes 1.9.2–1.9.8, which were not published separately.

**Upgrading from 1.9.1.** `aieff update` installs it and refreshes the rules block, which changed in 1.9.7. After a manual update, run `deploy` and then `install --rules-only`. The hook commands did not change, so Codex does not ask to approve them again. The database schema is now 11 (machine-load columns): `deploy` prepares a separate copy of the state for the new release and keeps the old one, so `rollback` stays possible.

**Behavior changes**

- Agents may see a new line, `[AIEFFICIENCY] PRIORITY TASK …`, after `aieff run`, `result` and `wait`, after the session-start card and before a check command. It names the Advisor's top remedy for the repository until someone resolves it (see below).
- `aieff run --heavy` now holds the machine alone: no side check starts beside it.
- A wrapper that exits 0 over a pytest, unittest or node summary with failed tests is now `unknown`, not passed. `tsc` output with `error TS…` or `Found N errors` is `FAILED` even with exit code 0.
- `aieff advisor-record --status done` still works but is read as "applied (without evidence)"; use `--status applied --evidence <commit|#N,#M>`.

**A lighter hook (1.9.2–1.9.9)**

- The hook of an ordinary shell command no longer loads Python's `json` and `re` modules: events are parsed by Python's built-in JSON scanner and small hand-written readers, with the same results (the tests compare each reader with the expression it replaced). In a bench of 60 interleaved calls on an idle machine, the whole hook process around `ls -la` went from 38 to 28 ms for Claude Code, and around `Get-ChildItem` from 39 to 28 ms for Codex. A command that changes folders (`cd X && ls`) still parses the move: 42 → 41 ms. Most of the remaining time is the start of Python itself. See the [chart](docs/benchmarks/README.md#hook-process-of-an-ordinary-command-release-199) (1.9.9).
- Regular expressions compile on first use, and rarely needed modules load only when used. In-process medians: an ordinary command's full hook path 46 → 36 ms; the hook before `aieff run` in a large project 70 → 44 ms; before pytest in the AIEFFICIENCY repository 201 → 157 ms (1.9.8).
- Snapshots work on a private copy of the Git index in the state folder (`cache/index/`); the project's own index is only read. In a freshly created worktree, where Git re-reads every file until its index is rewritten, `git status` went from 270–470 ms to about 20 ms (1.9.8).
- Parsed project receipts are cached (`cache/receipts/`): on 2,546 real receipts the hook before a project runner went from 829 to 361 ms (median), with the same answer for every file (1.9.8).
- Hashes of the files a snapshot had to read are cached (`cache/content/`; hashes only, never file contents), so a fresh worktree no longer runs out of the scan budget on every snapshot (1.9.2).
- The hook before `aieff run` takes a snapshot only for a long check. `AIEFF_SCREEN=0` turns off the text screen of ordinary commands, for diagnosis (1.9.5).

**Priority tasks from the Advisor (1.9.7)**

- The Advisor gives each remedy an id (`[id]` at the start of its Change cell) and names its top remedy in a `PRIORITY` block. `aieff advisor-record` turns that remedy into a task of the repository, shared by its worktrees and sessions. The owner gets `OPEN_TASKS.md` next to the speed reports.
- New `aieff tasks [list|take|resolve]`. The lead takes a task, then resolves it with `--applied --evidence <commit|#N|#N,#M>`, `--declined <why>` (only the session that took it) or `--escalated <what the owner decides>`. A task expires after 72 hours and stays listed; a claim lapses after 30 minutes without activity of the session that took it. Remedies that the owner or the maintainer decides start as escalated.
- With a pair of receipts as evidence, AIEFFICIENCY writes the verdict: helped, not visible, worse or insufficient data (thresholds 20% and 1 s; 50% when only one of the two runs was under load). `aieff report --compare N M` prints the same verdict and compares steps when JUnit results are missing.
- `aieff advisor-record --proposal N --status applied|declined|escalated|not-done` with `--evidence` or `--reason`; `measured` is written only by AIEFFICIENCY. `--priority-file` records a corrected PRIORITY block; `--tokens unknown` is accepted. A repeated proposal is recognised by its id or its words, and earlier duplicates are folded into the first one.
- New `aieff rules connect --tasks [--dry-run]` keeps a short priority-tasks block in the project's `AGENTS.md`.
- The rules block gained one sentence about the PRIORITY TASK line.
- `aieff report --losses` groups documents by repository, so the worktrees of one repository count together.

**Machine slot (1.9.4)**

- `aieff run --heavy` marks a measurement (a load test or benchmark): it never runs as a side check, and before it starts it waits up to 4 minutes for a running side check to end (after that it starts anyway, and its receipt says so).
- Every `aieff run` records the machine load on Windows: CPU seconds of the check's own processes and the busy cores of other work. `aieff result` shows a "machine load" line, `--json` a `load` field, and the speed report uses it to mark checks that ran under load.
- History by repository: when a folder has fewer than `[slot] min_runs` passing runs of a command, its expected duration comes from up to 20 passing runs of the same command in other worktrees of the repository. Paths outside the folder given as option values (`--basetemp`, `--junitxml`) are compared by file name.
- The slot holder writes a heartbeat every 30 seconds. `aieff slot` shows its CPU and output activity and warns when neither has moved for 10 minutes. Nothing is stopped automatically.

**Receipts and checks (1.9.2–1.9.9)**

- Vite builds and `tsc` run through `npm|pnpm|yarn|bun run` or `npx`: `✓ built in …` gives `PASSED` when the output has no failure line; Vite's build-failure lines and TypeScript errors give `FAILED`.
- Words such as `release`, `publish` or `deploy` in folder and data paths (for example `--basetemp …\release-192-full`) no longer make a test command look like a publishing command; only names of scripts and programs count.
- A nested repository inside an agent folder of the project (`.worktrees`, `.claude`, `.codex`, `.agents`, `.cursor`, `.vscode`, `.playwright-mcp`) is not a project input, so an agent's worktree inside the project no longer makes every snapshot unknown.
- Built-in reuse is refused, also with `--input`, when pytest reads settings above the project root, with `--lf`, in watch mode and with `uv` of another folder. A literal `run_checks` launcher call gets built-in inputs (its interpreter, tools and branches), except with its own `--force`, `--changed` or `--python`.
- `aieff report --compare` matches tests that have no file path. The advice about recent failures clears after a later passing full run.

**Update Manager fixes (1.9.5)**

- Rolling back a failed update of a Git checkout uses `git reset --keep`, so uncommitted edits survive (it used `--hard`). Ctrl+C during `deploy` also rolls back; a failed restore keeps `runtime\.update-backup-*` and reports `rolled_back: false`. A busy notification cache no longer rolls back a successful update.

## 1.9.1

This release follows 1.8.8 on GitHub and includes the fast-path optimizations and value summary of 1.8.9–1.9.0 plus the new Update Manager.

**Behavior change for 1.8.8 users:** the hook no longer holds a repeated shell check by default. It adds advice about the earlier passing run (when, by whom, how long, outcome) and lets the command run; a shell repeat of a check that is still running is no longer stopped either. To keep the 1.8.8 hold, set `[gate] hold = true` in `.aiefficiency.toml`. `aieff run` reuses and joins receipts as before.

**Update Manager (1.9.1)**

- **Automatic public release checks:** checks official GitHub Releases (`aideakit/aiefficiency`) asynchronously at most once every 24 hours per installation via a detached background process triggered on `SessionStart`. Never blocks ordinary hooks or runs synchronous network calls in hooks; uses one shared local cache (`state/update-state.json`) across Claude Code, Codex, projects, and subagents, with file locking to prevent concurrent duplicate requests and full offline / rate-limit handling.
- **User-visible notifications:** when a newer stable public release is available (ignoring drafts, prereleases, and local dev versions newer than public), `SessionStart` surfaces a concise notification directly to the user (`systemMessage`) with sanitized highlights from official release notes, `Update: aieff update`, and the canonical release URL. Shown once per version; never repeated on every session, subagent, or command.
- **CLI controls:** `aieff update check`, `aieff update status`, `aieff update` (interactive confirmation or `--yes`; `--dry-run`; `--sha256`; `--require-checksum`), `aieff update later [--days N]`, `aieff update skip [VERSION]`, `aieff update disable`, `aieff update enable`.
- **Safe updates with automatic rollback:** downloads only from verified official GitHub HTTPS URLs, validates SHA-256 checksums (when provided or required), rejects unsafe archives (path traversal, symlinks, zip bombs, version mismatches, invalid syntax), refuses to overwrite local source edits or run while checks are active, backs up the database and managed code, reuses `deploy` + `install --rules-only` + `doctor`, never touches Codex `hooks.json` automatically, and rolls back code, rules, and runtime automatically if verification fails.
- **Upgrading from 1.8.8 or 1.9.0:** earlier versions do not include Update Manager, so update once using the existing manual flow (`git pull` or extract release archive, then `python -I -B bin/aieff.py deploy` and `install --rules-only`). Starting with 1.9.1, future releases notify automatically.

**Fast hook path and less context (1.8.9–1.9.0, included)**

- Two-stage text screen (`screen.py`) lets ordinary shell commands exit without opening SQLite, Git, or heavy modules, with 1-in-50 sampled cost accounting; removes `repeat_output` advice on ordinary commands; records every heavy machine-slot run (`slot_runs`, SQLite schema 10); sets `[gate] hold = false` by default (advise without holding unless `[gate] hold = true` is set in `.aiefficiency.toml`; `aieff run` reuse/join unchanged).
- New `aieff report --value --days N` aggregates hook cost layers, savings, `unknown` outcomes, slot runs, error rates, and injected context sizes.
- Managed rules block shortened to under 3,000 characters; startup card skips unconditional `WORKLOG.md` output on `resume` (keeps `compact` recovery).

## 1.8.8

This release follows 1.8.5 directly; 1.8.6 and 1.8.7 were not published separately, and their changes are included here.

**Machine slot**

- A declared full check whose median over at least three earlier passing runs is under 60 seconds and that uses no xdist workers no longer takes the slot (`[slot] light_full_s`, `min_runs`).
- Side lane: one short check (expected up to 2 minutes) may start beside a holder that declared an expected run of at least 30 minutes; never beside a holder of unknown duration, never two at once (`[slot] side_max_s`, `side_holder_min`).
- A request that has waited longer than 20 minutes is served before every request that arrived later (`[slot] max_wait_min`).
- `aieff run --expect <minutes>` declares the expected run time of a check without history. `aieff slot` shows the holder's expected end and each waiter's place and time waited.
- In a replay of one day's 33 recorded heavy jobs, these rules cut the summed wait from 942 to 374 minutes and the longest single wait from 122 to 69 minutes. This is a simulation on recorded jobs, not a measurement; see [benchmarks](docs/benchmarks/README.md).

**Receipts and checks**

- The first line of `aieff result` and `aieff wait` names the state in one word (`PASSED`, `FAILED`, `RUNNING`, `QUEUED`, `STALE`, ...), and the JSON has the same value in `state`, because `pwsh -Command` turns exit codes 2 and 3 into 1.
- `aieff run --input <path>` hashes a file or folder outside the project snapshot into the receipt. `aieff run --progress-file <path>` shows the last line of a progress log while the check runs.
- Files a check writes itself are no longer reported as changes during the run. Untracked build output (`bin`, `obj`, `dist`, `node_modules`, `target`, `out`) is compared by metadata and does not use up the scan budget. Snapshots of repositories with such folders change once after the update.
- A measurement can report its criteria on a line `AIEFF-RESULT: pass=N fail=M`; the receipt shows it next to the outcome.
- Fixed: a project receipt's `worktree_clean` field is read when `clean` is missing; a copy with uncommitted changes to a test no longer marks that test as probably flaky from committed history; a partial RED or INCOMPLETE project receipt is named in the note.
- Fewer `database is locked` errors in hooks while a large JUnit import runs: the import now reads outside its write transaction (about 4,300 database pages under the lock before, about 77 after), and a hook that meets a busy database continues and still records its check once.

**Windows launcher**

- `runtime\aieff.exe` forwards the original command line to Python unchanged, so a multi-line check and arguments with `| & ^ < >`, `%VAR%` or quotes reach the check intact. Windows prefers it to `aieff.cmd` for a bare `aieff`. Source and build script: `bin/launcher/`. `aieff.cmd` remains and refuses an argument with a line break instead of running a changed command.

**Speed reports and the Advisor**

- Checks that started on a busy machine are marked and kept out of the medians; time outside pytest, after the JUnit write and the replay model's error are reported as separate numbers; run-to-run noise uses the median absolute deviation; worker counts above the physical core count are marked unreliable in the replay; early-stop estimates count only working runs, not merge gates.
- Each review request gets a fresh advisor. The task file lists the series' earlier proposals with their status, and the advisor's answer is kept verbatim as `advisor_<request>.md`.
- `aieff advisor-record --file <answer>` (also `--answer`), `--tokens input,cache_read,cache_write,output`, `--duration <s>`, and `--proposal N --status done|measured|not-done`.
- New `aieff report --compare <N> <M>`: per test file, tests new and vanished between two checks and shared tests whose time or outcome changed.
- New [agents/](agents/README.md) folder: the `aiefficiency-advisor` (read-only) and `aiefficiency-maintainer` roles with Claude Code and Codex profiles.

**Other**

- `install` adds six read-only allow rules to the Claude Code settings (`aieff result|report|slot` for Bash and PowerShell), so reviewer subagents in a restrictive permission mode can read receipts; `uninstall` removes exactly them.
- From the second foreground `sleep` of 30 seconds or more in one agent's shell calls, the hook reminds that agent how to wait for the event instead (`AIEFF_SLEEP_HINT=0` turns it off).
- The managed rules block describes the new advisor and maintainer steps and how to read receipt states.
- Fixed: `aieff report --speed --run N` shows a recorded advisor answer, as the report file does; the list of proposals keeps the underscores of file names (`tests/test_calc.py`); a fresh `aieff run` no longer ends with "This is the receipt of that run, not a new run"; advice names the runtime launcher only when it is deployed, otherwise `aieff`.
- Documentation: a new README; editable diagrams in light and dark (`docs/diagrams/`); [benchmarks](docs/benchmarks/README.md) with anonymised data, method and the cases where the hooks cost more than they saved, replacing `docs/measurements.md` and the Project_X case study; six reproducible [examples](examples/README.md); `SECURITY.md`.
- To update from 1.8.5, pull the new sources, run `python -I -B bin\aieff.py install --dry-run`, then `install` (the rules block and the Claude Code permissions change; the hook commands do not, so Codex approvals stay valid). Copying the agent profiles is optional.

## 1.8.5

- The Advisor is on by default (`[speed] agent = true`). Since 1.8.4 AIEFFICIENCY starts no model by itself: after a failed or slower long check it asks the session's lead agent, which decides whether to start a read-only subagent. Set `[speed] agent = false` to keep speed reports local.
- The project template in [setup](docs/setup.md) now writes `agent = true`.
- To update from 1.8.4, pull the new sources and run `python -I -B bin\aieff.py deploy`; `install` is not needed. A project that set `agent = false` keeps it.

## 1.8.4

- The Advisor now runs in the client of the session that ran the check. With `[speed] agent = true` and the new default `[speed] advisor = "lead"`, AIEFFICIENCY no longer starts Claude Code itself. It writes a task file with the measured facts and shows the lead agent one request line. The lead, in Claude Code or Codex, starts a read-only subagent of its own client with a model and effort it chooses.
- New command `aieff advisor-record --case <id> --answer <file> --model <model> --effort <effort>` puts the subagent's final message into the speed report. The model and effort are stored as the lead reports them, because the clients do not report them to AIEFFICIENCY. `--declined "<why>"` turns the request down; a declined request does not count against `daily_agent_runs` or `min_gap_minutes`, and its checks do not trigger a new request.
- While a request waits, later long checks of the session refresh its task without counting again. The request line is repeated only for a new reason.
- `[speed] advisor = "background"` keeps the 1.8.3 behaviour: AIEFFICIENCY runs Claude Code headless with `model` and `effort`.
- The managed rules block tells the lead what to do with the request line. To update from 1.8.3, pull the new sources, run `python -I -B bin\aieff.py deploy`, then `install --dry-run` and `install` (the hooks do not change). See [The Advisor](docs/setup.md#the-advisor).

## 1.8.3

- A receipt whose project files changed during the run names the changed paths (up to five, then a count; a moved Git HEAD or branch first). Before, it only said that project files changed.
- `aieff run` compares the project snapshot with the start while the check runs (`[watch] interval_seconds`, default 30). The first change is noted in the running receipt and in the output of a foreground run. The poll uses `git status` and `git ls-files` only, so it never rewrites the Git index.
- `[watch] stop = true` stops the check at the first change: the receipt is `interrupted` with verdict `inputs_changed`, the machine slot is released and `aieff run` exits with code 5. It is off by default.
- A failed test that compares measured real time with a fixed limit is named after the check and in the speed report: under machine load such a test fails without a code defect. In one project's 955 recorded failures the rule flagged 5 tests, all of them such asserts.
- See [Changes while a check runs](docs/configuration.md#changes-while-a-check-runs). To update from 1.8.2, pull the new sources and run `python -I -B bin\aieff.py deploy`; `install` is not needed.

## 1.8.2

- Speed reports show early-stop times under a minute in seconds. A run that stopped 1.8 s after its first failure used to read "Up to 0.0 min"; it now reads "Up to 1.8 s". Times of a minute or more stay in minutes.
- To update from 1.8.1, pull the new sources and run `python -I -B bin\aieff.py deploy`. The hooks and the rules block do not change, so `install` is not needed.

## 1.8.1

- Long-check speed reports use `first_failure_s` and `after_first_failure_s` from the project receipt's pytest step to estimate the time an early stop might avoid. Earlier receipts can still provide an estimate based on JUnit ordering.
- The project runner adapter recognizes `run_checks --full --fail-fast` and keeps partial receipts out of ordinary full-run comparisons and validity checks.
- Public installations keep the model-based Advisor off until a project enables it. The CLI uses a portable, built-in read-only prompt and tool list.
- The machine slot uses a neutral default lock name. External compatible runners can use `AIEFF_MACHINE_LOCK` and explicitly declare that their `run_checks` wrapper owns the slot.
- The managed rules block asks agents to connect a project on first use: in a project with tests and no `.aiefficiency.toml`, the agent creates the file from the setup guide, adds `.check-results/` to `.gitignore` and tells the user.
- Run `python -I -B bin\aieff.py install --dry-run` and then `install` with the same launcher when upgrading from 1.5.6. This refreshes both the runtime and the managed rules. Review any changed Codex hook registrations in `/hooks`.

## 1.7.4 through 1.8.0

- Added the machine slot for participating heavy checks, daily state backups, improved project receipt correlation and diagnostics for hook deadlines and stopped checks.
- Added local loss and speed reports, worker replay estimates and background speed analysis. The optional Advisor looks for new unexpected failed checks or comparable slowdowns and follows per-repository rate limits.
- Added `aieff mark expected-red` support to the speed workflow so deliberate failures can be excluded from Advisor triggers.

## 1.5.7 through 1.7.3

- Improved recognition of shell wrappers, quoting and pipelines, and strengthened Git snapshot checks for index and file changes.
- Added targeted-first guidance, measured wait and stalled-run reporting, long-check duration notices, loss analysis and SQLite backups.

## 1.5.6 (2026-12-02)

A cheaper hook process for ordinary shell commands. Advice, holds and stored data are unchanged; the hook set and the rules block did not change, so `deploy` is enough and `install` is not needed.

- The hooks before and after an ordinary command (Claude Code, Codex, and Claude Code's `PostToolUseFailure`) no longer import modules they never use: `dataclasses` with `inspect`, `subprocess`, `shutil`, `uuid` and `procwin` with `ctypes`. Together these took about 28 ms of a 113 ms hook call (`python -X importtime`).
- `_record.frozen_record` replaces `@dataclass(frozen=True)` for `RunChecksInvocation`, `Actor` and `CheckInputs`; it gives `__init__` with defaults, equality, hashing, `repr`, immutability and `__match_args__`, and nothing else from `dataclasses`.
- `_lazy.lazy_module` binds `shutil`, `subprocess` and `procwin` in `checkrun.py` and `subprocess` in `fingerprint.py`, and imports them on first use; `uuid` is imported inside `cancel`. A check still loads `subprocess` at its first git call.
- Paired bench against 1.5.5 (20 alternating runs, median): after an ordinary command 25–29 ms faster, before it 14 ms faster, check hooks and session start about 10 ms faster. That is about 22% less per ordinary command, or about 2,150 s over 30 days at the author's command rate. Held repeats still save less time than the hooks cost.
- One database transaction per post event, which would have saved about 5 ms more, was tried and not taken: with 3 to 8 hooks writing at once it lost every write of 1 to 4 events out of 240 (`database is locked` after 2 s) and made other writers wait longer.
- New test file `tests/test_hook_import_cost.py`.

## 1.5.5 (2026-12-02), first public release

The first public version. Compared with the author's private 1.5.5 it differs only in what makes it portable:

- `install` writes the Python that runs it into the hook commands (`pythonw.exe` next to it on Windows) instead of a fixed interpreter path; `AIEFF_PYTHONW` still overrides it.
- The optional external helper tools (a stricter test-verdict parser and ChangeCheck for `aieff plan`) are used only when `AIEFF_TOOLS_ROOT` points to them.
- The managed rules block links to `docs/usage.md` of the installation (`{AIEFF_HOME}` is filled in by `install`) and no longer mentions the author's maintenance agent.
- `bin/aieff.cmd` uses `python` from `PATH`, or `AIEFF_PYTHON`.
- Documentation rewritten in English: `README.md` and `docs/`. The README reports measured results (30 days of use, hook speed of 1.4.5 against 1.5.1) with charts in `docs/images/`.
- Test files named by topic (for example `test_busy_state_database.py`) instead of by the audit or review that added them; sample paths in tests and comments no longer come from the author's machine. The tests themselves are unchanged.

## How the features arrived

- **1.0**: hold a repeated check on unchanged files; no-progress advice for the same failure or the same output; lessons.
- **1.1**: the session-start card; one source of project rules (`aieff rules check|connect`).
- **1.2**: check receipts (`aieff run`, `result`, `wait`, `cancel`, `plan`); environment signature; the optional Codex `wait_agent` hook; one Claude Code handler per event instead of keyword-filtered handlers (1.2.10).
- **1.3**: per-test results and long-check signals (shared cause, flaky test, stale before it ends, durations).
- **1.4**: session, repository and period reports; `aieff context`; plan preflight; the process watchdog; advice to the lead before a Claude Code subagent starts; bounded storage of per-test results.
- **1.5**: holds work without per-project input declarations for direct calls of known runners; faster git snapshots; fewer false holds (git-ignored inputs, pytest cache settings, sources linked from outside the project, shell-aware output windows); the Codex shell environment is part of a Codex receipt.
