# Configuration

AIEFFICIENCY works without configuration. A project can change its behaviour with a `.aiefficiency.toml` file in the project root, and a few environment variables change it for a whole client launch.

## The project root

The project root of a working folder is the nearest folder above it with `.git`. Without git it is the nearest folder with one of these markers: `.aiefficiency.toml`, `pyproject.toml`, `package.json`, `Cargo.toml`, `go.mod`, `AGENTS.md`, `CLAUDE.md`, `.hg`, `.svn`. Without a marker it is the folder itself. A nested project with its own `.aiefficiency.toml` inside a git repository is snapshotted as a separate folder; files above it (for example a parent `conftest.py`) are not part of its snapshot.

## `.aiefficiency.toml`

All keys are optional. Defaults are shown.

```toml
enabled = true                 # false switches AIEFFICIENCY off for this project, lessons included

[verify]
extra = []                     # substrings that also mark a verification command, e.g. ["node test.cjs"]
ignore = []                    # substrings never treated as verification, e.g. ["pytest -m slow"]

[gate]
rerun = true                   # false: no reuse at all; the hook only advises and `aieff run` always runs the command
hold = false                   # true: the hook also holds (denies) the first repeat of a shell check that has a reusable
                               # earlier run or a running same check (needs rerun = true); false (default since 1.8.9):
                               # the hook adds advice about the earlier run and lets the command run
max_age_minutes = 360          # how old a passing result may be to be offered instead of a rerun
min_seconds = 15               # reuse only runs that took at least this long (a held call costs a model turn)

[fingerprint]
ignore = ["*.md", "*.markdown", "*.rst", "*.log"]   # changes here do not count as a new state; [] counts everything

[startup]
state_card = true              # true: compact card; "full": also git and the last WORKLOG.md entry; false: no card

[wait]
extend_agent_waits = true      # Codex: lengthen wait_agent after two timed-out short waits (needs --codex-wait)

[results]                      # per-test results of a check, when its log does not name the files itself
junit = []                     # JUnit globs (from the project root) written during the run, e.g. ["reports/*.xml"]
receipts = []                  # globs of the project's own runner receipts, e.g. ["out/receipts/*.json"]

[results.receipt]              # field paths inside such a receipt; a missing field is "unknown"
tree = "tree"                  # git tree hash of the checked files; also: branch, clean, dirty, changed_during,
                               # junit, steps, packages, workers, duration

[signals]
long_check_minutes = 10        # advice before a check that usually runs at least this long
common_window_hours = 48       # how far back to look for the same failures on other branches
review_dirs = []               # folders of running reviews, from the repository's main folder, e.g. ["Artifacts/reviews/*"]
review_active_minutes = 15     # a review folder written within this time counts as a running review
durations_notice = true        # one line on where a finished long check's time went, once a day per repository and
                               # session, and the cost of a red one an unstable test caused; false: neither line

[watch]                        # while an `aieff run` check runs (1.8.3)
interval_seconds = 30          # compare the project snapshot with the start this often; 0 turns polling off
stop = false                   # true: stop the check at the first change of its inputs

[speed]
report = true                  # refresh the local long-check speed report
agent = true                   # Advisor reviews after a failed or slower long check; false turns them off
advisor = "lead"               # 1.8.4: the session's lead starts it in its own client; "background": AIEFFICIENCY
                               # starts Claude Code itself with model, effort and timeout_minutes below
minutes = 7.0                  # long-check threshold
slowdown_factor = 1.3          # compare with the median of previous comparable passes
busy_load_pct = 50             # a check run with at least this share of the CPUs busy is "under load": out of medians
min_gap_minutes = 60.0         # minimum time between Advisor starts per repository
daily_agent_runs = 2           # maximum starts per repository in a rolling 24-hour window
report_dir = "Artifacts/AIEFFICIENCY"
model = "sonnet"
effort = "medium"
timeout_minutes = 20.0

[slot]                         # the machine slot's queue; medians are of the same command's passing runs here
light_full_s = 60              # the declared full check with a median under this and no xdist workers skips the slot
min_runs = 3                   # ...counted only from at least this many runs
max_wait_min = 20              # a request waiting longer is served before later requests of any kind (0: never)
side_max_s = 120               # side lane: one check expected up to this may start beside a holder
side_holder_min = 30           # ...expected to run at least this long, in minutes (0 in either: no side lane)

[checks]                       # project policy for `aieff plan`; keys go before [[checks.rule]] and [[checks.inputs]]
full = ""                      # the complete check, e.g. "uv run pytest -q"
full_when = []                 # changed paths that call for the complete check, e.g. ["pyproject.toml", "src/core/**"]
targeted_first = true          # with [[checks.rule]]: advise its targeted checks before the full check when none ran
default_inputs = true          # reuse direct calls of known runners without a declaration (see below)

[[checks.rule]]                # any number of rules
paths = ["src/api/**"]         # changed files matching these globs...
run = "uv run pytest -q tests/api"   # ...are covered by this command ({files} = those files)

[[checks.inputs]]              # a complete input declaration for one direct command (see below)
argv = ["python", "-m", "pytest", "tests/api"]
cwd = "."
files = []
env = []
```

### Documents, logs and output folders

`[fingerprint] ignore` lists files whose changes do not make a new project state. Documents still matter: when a document other than an agent journal (`WORKLOG*.md`, `night_decisions*.md`, `*journal*.md`, `handoff*.md`, untracked `*.log`; a `*.log` tracked by Git counts as a document) changed after a passing run, the project state differs, so the hook neither advises nor holds and `aieff run` runs the check again. A changed journal does not: a held repeat names the changed journals and says to run again if the check reads them. Set `ignore = []` to count logs too.

An entry ending with a slash, such as `"_build_output/"`, removes that whole folder from the snapshot. Use it for folders a check writes into.

### `aieff plan` policy

Without a policy, `aieff plan` matches Python tests by module name and import lines, a Rust crate by file path (`cargo test -p <crate>`), and Node tests by file name and `require`. A policy makes it precise:

```toml
[checks]
full = "uv run pytest -q"
full_when = ["pyproject.toml", "uv.lock", "conftest.py", "src/core/**"]

[[checks.rule]]
paths = ["src/api/**", "tests/api/**"]
run = "uv run pytest -q tests/api"

[[checks.rule]]
paths = ["ui/**"]
run = "npm test -- {files}"
```

`plan` only advises. A project's own rule that a full check is mandatory before a merge still applies when `plan` finds no reason to widen.

### Declaring the inputs of a check

Since 1.5.0 a direct call of a known runner (`python -m pytest`, `python -m unittest`, `pytest`, `uv run pytest`, `cargo test`, `npm test`, `node --test`) is reused without any declaration: its inputs are the project snapshot, its environment signature and a fixed list of variables that runner reads. Set `[checks] default_inputs = false` to reuse only declared commands.

When a check reads more than that, declare its inputs completely. Any `[[checks.inputs]]` entry also turns off the built-in reuse for the project.

```toml
[[checks.inputs]]
argv = ["python", "-m", "unittest", "test_fixture"]
cwd = "."                         # optional, relative to the project root
files = ["local-settings.txt"]    # extra files relative to the root, git-ignored ones included
env = ["FIXTURE_MODE"]            # names of non-secret environment variables the check depends on
```

- `files` and `env` are both required; an empty list states that there are no such inputs.
- The receipt stores a signature of the values, not the values. A variable name that looks like a secret (`password`, `token`, `api_key` and similar) makes the configuration invalid, and reuse stays off in the project until it is fixed. The same happens with any value of the wrong type; the session-start card and `aieff plan` name the error.
- A duplicate declaration, a read error, a missing variable or incomplete evidence means a fresh run.
- Do not declare a check that depends on the network, a service, an external database, global packages that change, the clock, or uncontrolled writes during the test. Leave it undeclared and use `aieff run --force` when you need a fresh result.

The snapshot compares files at the start and at the end of a run. A file that changed and returned to the same bytes in between is not noticed.

For a single run, `aieff run --input <path> -- <command>` adds a file or folder outside the snapshot (an ignored data folder, a fixture outside the project). Its content is hashed with SHA-256 into the receipt, so a later reuse needs the same content. Untracked build output inside the project (`bin`, `obj`, `dist`, `node_modules`, `target`, `out`) is compared by file metadata only and does not use up the scan budget.

### Changes while a check runs

Since 1.8.3 a receipt whose project files changed during the run names the changed paths (up to five, then a count; a moved Git HEAD or branch first), so an agent can tell its own document edit from someone else's code change. Exclusions are the same as for the snapshot.

`aieff run` also compares the snapshot with the start every `[watch] interval_seconds` while the check runs. It uses `git status` and `git ls-files` only, never `git diff`, so it does not rewrite the Git index. The first change goes into the running receipt's note (`aieff result` and `aieff wait` show it) and, for a foreground run, into its output. Polling then stops and the end comparison decides as before. A check shorter than the interval is never polled, and a slow snapshot is polled less often. An incomplete snapshot (a file being written, a nested repository) is not treated as a change.

With `stop = true` the check stops at the first change: the process tree is ended, the machine slot is released, the receipt is `interrupted` with verdict `inputs_changed` and is never reused, and `aieff run` exits with code 5. Checks recorded by the hook, not by `aieff run`, are not polled and do not name paths.

### Per-test results from your own runner

If a project has its own check runner that writes a JSON receipt, point to the files with `[results] receipts` or print `receipt=<path>.json` in the check log. The built-in mapping reads `tree`, `branch`, `clean`, `dirty_sha256`, `tree_changed_during_run`, `pytest.junit`, `steps`, `python.packages_sha256`, `workers` and `duration_s`. Override the paths under `[results.receipt]` for a different format. See [setting up a project runner](usage.md#setting-up-a-project-runner) for first-failure timing.

### Speed reports and Advisor

The local speed job runs after a qualifying completed check with a recorded session and outcome. A project can change `minutes`. A recognized full check can also qualify at the built-in seven-minute floor when `minutes` is higher. The report uses stored test results and receipts. If Git ignores the report path under `report_dir`, the report is written there. Otherwise it goes under `<state>/speed/reports`.

With `agent = true` (the default since 1.8.5), a report can trigger the Advisor. It runs only for an unexpected failed check it has not reviewed or a qualifying slowdown, subject to the gap and rolling limit.

With `advisor = "lead"` (the default since 1.8.4), AIEFFICIENCY starts no model itself. It writes a task file with the measured facts, marks the report as waiting, and shows the lead of the session that ran the check one request line on its next shell or wait call. The lead starts a new read-only `aiefficiency-advisor` subagent of its own client (Codex or Claude Code; see [agents](../agents/README.md)) with a model and effort it chooses, then records the final message verbatim with `aieff advisor-record` (see [setup](setup.md#the-advisor)). The model, effort, token counts by kind and duration are kept as reported by the lead. Each request gets a fresh advisor; its task file lists the earlier proposals of the series with their remedy ids and status (applied, declined, escalated, not done, and the measured verdict of an applied one), and their answers stay in the report folder as `advisor_<request>.md`. The request counts against the limits; a declined one gives its count back. While a request waits, later long checks of the session refresh its task without a second count, and the line is repeated only for a new reason.

With `advisor = "background"`, AIEFFICIENCY runs the Advisor itself through an authenticated Claude Code CLI with `model` and `effort`. The model receives the report context and may read local source through the Claude Code read tools. Set `agent = false` to keep the reports local. Set `report = false` to stop automatic speed reports. `aieff report --speed --run <id>` still reads recorded data on request.

The slowdown comparison uses 3–10 comparable passing checks from the preceding 30 days. It groups by run family and checks worker count when known. A fresh unexpected failure gives the agent up to five minutes to mark a deliberate failure with `aieff mark expected-red <id> --note "<reason>"`.

## Environment variables

| Variable | Effect |
|---|---|
| `AIEFF_DISABLE=1` | hooks do nothing in this client launch |
| `AIEFF_MODE=advise` | advice only: repeated checks are never held, `aieff run` never returns an earlier receipt or joins a running one, the Codex wait rule is off (the one-time hold of a Python call waiting on empty input stays) |
| `AIEFF_MODE=off` | everything off, card and lessons included |
| `AIEFF_HOME` | the AIEFFICIENCY folder; set by the launchers, override only for a second, separate installation |
| `AIEFF_STATE_DIR` | another state folder (database, logs, backups) |
| `AIEFF_PYTHONW` | the interpreter `install` writes into the hook commands |
| `AIEFF_RETENTION_DAYS` | how long receipts, signals and logs are kept (default 30) |
| `AIEFF_TOOL_USE_ID` | the client's tool call id, when a wrapper passes it; links an `aieff run` receipt to that call |
| `AIEFF_DEBUG_PAYLOAD=1` | append the shape of each hook payload (no values) to `state\payload-shapes.jsonl`, up to 1 MB |
| `AIEFF_MEASURE_EARLY=1` | also time the fast path for commands that are not checks, for `aieff report` |
| `AIEFF_SCREEN=0` | turn off the text screen: every shell command takes the hook's full path (for diagnosis; slower) |
| `AIEFF_MACHINE_LOCK` | use a specific shared lock file for the machine slot |
| `AIEFF_MACHINE_SLOT=off` | bypass the slot for this invocation and its children |
| `AIEFF_RUN_CHECKS_OWNS_SLOT=1` | let a compatible `run_checks` wrapper acquire the shared slot itself |
| `AIEFF_SPEED_AGENT=0` | turn off background speed jobs for this process and its children |
| `AIEFF_BACKUP=0` | turn off automatic daily database backups |
| `AIEFF_SLEEP_HINT=0` | turn off the reminder about long foreground `sleep` calls |
| `AIEFF_UPDATE_DISABLE=1` | turn off the automatic 24-hour check for new releases and the session-start notice about them, for this environment; a manual `aieff update check` still works. `aieff update disable` does the same for the whole installation |
| `AIEFF_TOOLS_ROOT` | optional folder of external helper tools: `agent\test-verdict-cli.cjs` for a stricter test verdict and `ChangeCheck\cli.cjs` for `aieff plan` in Node projects. These tools are not part of this repository; without the variable the built-in logic is used. |
| `CLAUDE_CONFIG_DIR`, `CODEX_HOME` | where `install`, `uninstall` and `status` look for the clients' settings |

`AIEFF_HOOK_DEADLINE_S` and `AIEFF_RUNTIME_CONTROL_DIR` exist for the test suite and the launchers; leave them unset.
