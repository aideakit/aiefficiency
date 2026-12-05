# Changelog

Versions use `x.y.n` with `n` from 0 to 9.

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
