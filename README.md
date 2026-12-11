# AIEFFICIENCY

**See what your AI agents' checks did, which results still hold for the current files, and keep heavy test runs from fighting over one machine.**

AIEFFICIENCY is a set of local hooks and a command-line tool for Claude Code and Codex. It records the checks your agents run as receipts that say what ran, on which files and with what outcome; lets other agents and later sessions read a receipt, or reuse it through `aieff run` while its inputs are unchanged; makes heavy test runs take turns on one machine; and reports where check time goes. It promises no time savings: the measured costs and gains, including where it did not help, are under [Performance and benchmarks](#performance-and-benchmarks).

Version 1.9.10 · Windows · Python 3.11+ · standard library only · optional 24h GitHub Releases check, no telemetry · [MIT license](LICENSE)

[Quick start](#quick-start) · [Features](#key-features) · [Benchmarks](docs/benchmarks/README.md) · [Examples](examples/README.md) · [Documentation](#documentation) · [Changelog](CHANGELOG.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/overview-dark.svg">
  <img alt="An AI agent runs a check through AIEFFICIENCY. With the same inputs, aieff run reuses the earlier receipt, and a plain shell command gets advice about the earlier run and then runs (the hook holds it only when a project sets [gate] hold = true). Otherwise the check runs and records a receipt with its result, inputs and log, which other agents and sessions read. Long checks feed a speed report, which can lead to the advisor and a priority task. At session start a card brings back the project state and lessons." src="docs/diagrams/overview-light.svg" width="960">
</picture>

## The problem

Coding agents often cannot see what other agents already checked, and a repeated or contended suite can cost minutes:

- A developer agent runs the 15-minute test suite and it passes. A reviewer agent opens the same branch ten minutes later and runs the same suite again on the same files.
- Two agents in two projects start their full suites at the same moment. Both compete for the same CPU cores, and both take twice as long.
- One test fails. The agent reruns the whole suite, then again, without noticing that the same test failed yesterday on other code and passes when run alone.
- The context is compacted in the middle of a task. The agent forgets which checks already passed and starts them again.
- A check that took 4 minutes last week now takes 12, and nobody notices until the day is gone.

## The solution

AIEFFICIENCY sits between the agent and the shell. It never edits code and never calls a model on its own.

- Every check that goes through it gets a **receipt**: the command, the files and environment it ran on, the outcome and the log.
- When an agent repeats a check through `aieff run` and the receipt still holds, it gets the earlier result instead of a second run. When it types the same check as a plain shell command, the hook by default only adds advice saying when, by whom and with what outcome it already ran, and lets the command run; a project can have the hook hold such a repeat with `[gate] hold = true`. A changed file, a changed environment or a deliberate second run (`aieff run --force`) always starts a fresh check.
- Heavy checks run through `aieff run` queue for a **machine slot**, so two such full suites do not slow each other down.
- After long checks it builds a **speed report**: failed and flaky runs, slowdowns, the slowest tests. When a report shows a real loss, it asks the lead agent to start a read-only **Advisor**.

## With and without AIEFFICIENCY

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/before-after-dark.svg">
  <img alt="Without AIEFFICIENCY: agent B reruns the same suite on the same files; two heavy suites compete for the CPU; after one failure the whole suite is rerun. With AIEFFICIENCY: agent B asks aieff run and gets agent A's receipt with no second run; the two heavy suites queue for the machine slot and run one after another; after a failure the failed tests are rerun first, then the full suite. Illustrative, not measured." src="docs/diagrams/before-after-light.svg" width="960">
</picture>

| Situation | Without | With |
|---|---|---|
| A second agent wants the same passing check | Runs it again | Gets the earlier receipt; `--force` runs it anyway |
| Two heavy suites start together through `aieff run` | Both slow down | One runs, the other waits in a visible queue (`aieff slot`) |
| A check is already running | A second copy starts | `aieff run` waits for the running one |
| Files change while a check runs | The result looks valid | The receipt is marked `STALE` |
| A context is compacted | Earlier checks are forgotten | A short card names the checks that still apply |
| A test fails now and then | Each failure looks new | The speed report shows the test failing and passing on the same code and counts the time those failures cost |

The picture is illustrative. Measured numbers, including where AIEFFICIENCY did not help, are under [Performance and benchmarks](#performance-and-benchmarks).

## Key features

**Automatic** means the hooks do it with no action from anyone. **Lead agent** means the session's main agent starts it, usually after a one-line request from AIEFFICIENCY. **On request** means a person or an agent runs a command.

| Feature | What it does | How it runs |
|---|---|---|
| Smart verification reuse | For a check that passed in the last 6 hours, took 15 s or more and ran on the same command, folder, files and environment: `aieff run` returns the earlier receipt; the same command typed in the shell gets advice about that run (held only with `[gate] hold = true`) | Advice automatic; reuse through `aieff run` |
| Shared verification receipts | `aieff run` records each check; `aieff result` and `aieff wait` let any agent or session read it, or wait for a running one instead of starting a copy | Automatic for checks run through `aieff run`; the installed rules tell agents to use it |
| Machine resource coordination | One heavy check runs at a time; a light full check (median under 60 s, also from other worktrees of the repository) skips the queue; a short job may run beside a long one; a job waiting 20 min is served first; `--heavy` measurements hold the machine alone; each run records the machine load | Automatic for `aieff run` checks; `aieff slot` shows the queue and warns when the holder shows no progress |
| Intelligent check scheduling | `aieff plan` lists targeted tests for the changed files with a reason for each, says when the full suite is due and which files no test covers | On request |
| Project change detection | Compares git state, file contents and environment before, during and after a check; build output folders by metadata; a check's own writes and agent worktrees inside the project are ignored | Automatic |
| Verification result validation | Reads the runner's own summary and JUnit results, not only the exit code (including Vite and `tsc`); names the state in words (`PASSED`, `FAILED`, `STALE`, `RUNNING`, `QUEUED`, ...) | Automatic |
| Performance analysis | Speed report after long checks: red runs, flaky tests, slowdowns under load, slowest tests, a worker replay; `aieff report --compare N M` with a verdict (helped, not visible, worse, insufficient data) | Automatic after long checks; reports on request |
| Value summary | `aieff report --value [--days N]` sums what is already recorded: hook cost by layer, estimated savings, checks with an unknown outcome, machine-slot runs, error rates and the size of the context AIEFFICIENCY adds | On request |
| Time-loss detection | `aieff report --losses` reads local client transcripts and lists waits, repeats and other lost time | On request |
| Advisor | A read-only agent that studies a series of long checks and returns up to five ranked, measured proposals, each with an id, and names its top one | Lead agent |
| Priority tasks | The Advisor's top remedy becomes a task of the repository: the lead sees one line until it is applied with evidence, declined or escalated to the owner; two receipts as evidence give a verdict (`aieff tasks`) | Line automatic; resolved by the lead agent |
| Maintainer | An agent that takes one confirmed AIEFFICIENCY defect, reproduces it and fixes it with a test in your clone | Lead agent ([profiles](agents/README.md) are copied once by hand) |
| Session continuity | At session start and after a compaction, a short card brings back the checks that still apply and the ones still running | Automatic |
| Project lessons | Confirmed lessons (`aieff lesson add`) are shown to agents at session start | Shown automatically; added on request |
| Local storage | One SQLite database and plain log files in the install folder; no project data leaves the machine | Automatic |
| Safe installation, updates, rollback | `aieff update` checks official GitHub Releases (at most once per 24 h, async) and installs verified updates after explicit user confirmation; `install --dry-run` shows every change; each edited file is backed up first; `deploy` and `rollback` switch releases; `uninstall` removes only AIEFFICIENCY's entries | Async check on session start; install on explicit user command |

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/smart-verification-dark.svg">
  <img alt="An agent runs a command. A test, build or lint gets a snapshot of its inputs: Git file IDs, declared files and the environment. If it passed before on these inputs, ran 15 s or longer and is at most 6 hours old, aieff run returns the receipt and a plain command gets advice and then runs (held only when a project sets [gate] hold = true); --force runs it again. If the same check is running, aieff run waits for its receipt. Otherwise the check runs and records a receipt: not reusable if its inputs changed during the run, otherwise valid until they change." src="docs/diagrams/smart-verification-light.svg" width="960">
</picture>

1. `install` adds hooks to Claude Code and Codex and a short rules block to their `CLAUDE.md` and `AGENTS.md`.
2. Before each shell command, a hook checks whether the command is a check that already has a valid receipt and, if so, tells the agent when and with what outcome it ran; by default it does not stop the command. After it, the hook records the outcome. Ordinary commands are recognised from their text and pass through without opening Git or loading Python's `json` and `re` modules (a command that changes folders, such as `cd X && ls`, still loads `re`), and without the database except for a timing sample of one call in 50. A hook that fails for its own reasons exits silently and never blocks the agent.
3. Checks run through `aieff run` get a full receipt with the exact exit code, the runner's summary and the files they ran on. Heavy ones take the machine slot.
4. Long checks get a speed report. When it shows an unexpected failure or a real slowdown, the lead agent sees one request line and decides whether to start the Advisor.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/machine-scheduling-dark.svg">
  <img alt="The machine slot. aieff run sends a heavy check (a declared full check, pytest with 2 or more workers, or --heavy) to the slot, unless it is a full check with a median under 60 seconds, which runs at once like a light check; hooks never wait for the slot. The slot holds one heavy check per machine; the others wait in a queue, full checks first and then by arrival, and a wait over 20 minutes goes first. A check of up to 2 minutes may run beside a holder expected to take 30 minutes or more; a --heavy measurement runs alone. aieff slot shows the holder, its activity and the queue, and warns after 10 minutes without progress." src="docs/diagrams/machine-scheduling-light.svg" width="960">
</picture>

More: [architecture](docs/architecture.md), [Advisor workflow](docs/diagrams/advisor-workflow-light.svg), [Maintainer workflow](docs/diagrams/maintainer-workflow-light.svg), [all diagrams](docs/diagrams/README.md).

## Performance and benchmarks

All figures come from one Windows 11 machine where several Claude Code and Codex agents worked at once, between 26 November and 11 December 2026; the hook benches ran on the same machine with release copies side by side, at rest unless noted. Each figure is labelled measured, simulation or estimate. Sums of waiting cover all agents on the machine, not the time one person waited.

| What | Result | Kind |
|---|---|---|
| Hook cost of one ordinary shell command, release 1.9.9 | 56 ms, against 77 ms for 1.9.8 in the same bench (Claude Code, call before + call after, whole process, medians, n = 60 interleaved, 11 Dec); Codex 57 against 79 ms | Measured |
| Same, release 1.8.9, in an earlier bench | 87 ms, against 169 ms for 1.8.8 (n = 20, 8 Dec); 94 ms with eight CPU-bound processes running | Measured |
| Hook time in use, 8–10 Dec | 43.7 min in 3 days; about 22.6 min of it starting the hook process (38 ms × 35,674 calls); about 89% of calls end at the text screen | Measured; start-up share estimated |
| Same, release 1.8.7, in an earlier bench with other commands (6 Dec) | 158 ms; not comparable with the 8 Dec bench | Measured |
| Time spent inside hooks in 9.8 days | at least 199.8 min in 100,780 calls | Measured |
| Check time saved by held repeats in the same days | 8.7 min, all in test and demo copies; none in real projects | Estimate |
| Machine-slot queue, 33 heavy jobs of one day | total wait 942 → 374 min, longest wait 122 → 69 min (1.8.6 rules; since 1.9.4 a `--heavy` measurement runs alone, which this does not model) | Simulation |
| Six full runs of one session | 100.7 min, of which 33.7 min were lost to one flaky test | Measured |
| Session with a held repeat (release 1.0.0, demo) | 45.7 → 35.6 s (−22%), but output tokens +51% | Measured, n = 5 |

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/benchmarks/queue-replay-dark.svg">
  <img alt="Simulation on 33 recorded heavy jobs of 6 Dec 2026. Total wait summed over all jobs: rule before 1.8.6 942 min, plain first-come first-served 885 min, 1.8.6 with durations from history only 764 min, 1.8.6 with declared durations 374 min. Longest wait of one job: 122, 95, 95 and 69 min. Since 1.9.4 no side job starts beside a --heavy measurement; the replay predates that rule." src="docs/benchmarks/queue-replay-light.svg" width="960">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/benchmarks/hook-process-dark.svg">
  <img alt="Whole hook process for one ordinary command, median of 60 interleaved calls on 11 Dec 2026, release 1.9.8 against 1.9.9: Claude Code before ls -la 38.2 to 28.0 ms, after ls -la 38.4 to 28.1 ms; Codex before Get-ChildItem 39.2 to 28.5 ms, after Get-ChildItem 39.5 to 28.4 ms; Claude Code before cd X && ls, which still parses the folder move, 42.4 to 40.9 ms." src="docs/benchmarks/hook-process-light.svg" width="960">
</picture>

The honest reading: on that machine the hooks cost more time than held repeats saved, because agents in real work mostly asked for fresh runs. The value so far came from the queue, the receipts and the reports, and the queue gain is a replay, not yet measured in use. That is why, since 1.8.9, the hook only advises on a repeat by default and ordinary commands take a faster path through the hook; 1.9.9 cut that path to about 28 ms per call, most of which is the start of Python itself. Full tables, charts, raw anonymised data and the method are in [docs/benchmarks](docs/benchmarks/README.md).

## Quick start

Put the repository in a permanent folder. In PowerShell, from that folder:

```powershell
python -I -B bin\aieff.py install --dry-run --client all
python -I -B bin\aieff.py install --client all
python -I -B bin\aieff.py doctor
```

The first command only shows what would change. `install` backs up every file it edits and keeps your own text in them. Codex asks you to approve new hooks once (`/hooks`); start a new session in each client afterwards. To type `aieff` instead of the full path, add the repository's `runtime\` folder to your user `PATH`.

Then, in a project with tests:

```powershell
aieff run -- uv run pytest -q          # run a check and record a receipt
aieff result --list                    # receipts of this project
aieff plan                             # which check to run next
aieff slot                             # who holds the machine and who waits
aieff tasks                            # the Advisor's priority task, if there is one
aieff report --speed --run 42          # where the time of check 42 went
```

For a new project the rules block points agents to the [setup guide](docs/setup.md#2-connect-a-project), which has them add `.aiefficiency.toml` and a `.gitignore` entry; review those files, or write them yourself as the guide shows, and the [examples](examples/README.md) walk through six situations you can reproduce. To remove everything: `python -I -B bin\aieff.py uninstall --client all`.

## Supported platforms and AI clients

| | Status |
|---|---|
| Windows 10 and 11 | Tested; Windows 11 is where all measurements were made |
| Linux, macOS | Not verified. The code has POSIX paths, but no release has been tested there |
| Claude Code | Hooks, rules block, read-only allow rules for `aieff result`, `report` and `slot`, agent profiles |
| Codex | Hooks (approved once in Codex), rules block, agent profiles |
| Other agents | No hooks; any agent that can run a shell command can call `aieff run`, `result` and `wait` |
| Python | 3.11 or newer, standard library only |

## Privacy and security

- Everything stays on your machine: one SQLite database, check logs and backups under the install folder. There is no telemetry.
- **Update Manager (1.9.1):** at most once every 24 hours, a detached background check sends a plain HTTPS `GET` to the official public GitHub Releases API (`aideakit/aiefficiency`) with no project paths, commands, session IDs, user data, or API keys. Notifications are shown once per new public stable release at session start. Updates are installed **only** after explicit user confirmation (`aieff update`). Turn automatic checks off anytime with `aieff update disable` (or `AIEFF_UPDATE_DISABLE=1`).
- AIEFFICIENCY never starts a model by default. The Advisor and Maintainer are started by your own agent in your own client, under that client's provider and settings.
- Hooks read the command an agent is about to run and the files of the project. Client transcripts are read only by `aieff report --losses`, on request.
- Hook error logs keep the error type and code location, never the command text.

See [SECURITY.md](SECURITY.md) for what is read and written and how to report a vulnerability.

## Documentation

| Page | Contents |
|---|---|
| [Setup](docs/setup.md) | Install, connect a project, the Advisor, agent profiles |
| [Usage](docs/usage.md) | Receipts, waiting, the machine slot, reports, priority tasks, launchers |
| [Configuration](docs/configuration.md) | `.aiefficiency.toml`, environment variables |
| [CLI reference](docs/cli.md) | Every `aieff` command and option |
| [Hooks](docs/hooks.md) | What the hooks do, files they touch, how to turn them off |
| [Architecture](docs/architecture.md) | Modules, state, data flow |
| [Benchmarks](docs/benchmarks/README.md) | Measurements, simulations, method, raw data |
| [Examples](examples/README.md) | Six reproducible scenarios |
| [Agents](agents/README.md) | Advisor and Maintainer roles and profiles |
| [Diagrams](docs/diagrams/README.md) | Sources and how to re-render |
| [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Changelog](CHANGELOG.md) | |

## Limitations

- Tested on Windows only. Linux and macOS are not verified.
- Hooks are installed for Claude Code and Codex only.
- A result is reused only when AIEFFICIENCY can see that nothing changed. Databases, network services and some environment changes are invisible to it: use `aieff run --force` for checks that depend on them.
- It does little for suites under 15 seconds: runs shorter than `[gate] min_seconds` (15 s) are never reused or held, because a held call costs the agent an extra model turn.
- The machine slot coordinates only checks that go through `aieff run`. A direct shell run bypasses it.
- Each hook call starts a Python process. Since 1.9.9 a call around an ordinary command takes about 28 ms on the idle test machine, most of it Python's own start. A call around a check costs more because it takes a snapshot of the project files: medians of about 270 ms before the check and 360 ms after it on the idle machine in the 1.8.9 bench, and 1.9.8 cut the in-process part by 22 to 37%. With few repeated checks, that cost is larger than the saving.
- Savings from fixing flaky tests or following Advisor proposals are not measured.
