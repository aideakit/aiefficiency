# AIEFFICIENCY

Check receipts, coordination and performance diagnostics for Claude Code and Codex.

**Version 1.8.1** · Windows · Python 3.11+ · [MIT license](LICENSE)

When several coding agents work on a repository, they can rerun the same suite, start heavy checks at the same time or spend a long run rediscovering a flaky test. AIEFFICIENCY records what each check established, shows when that evidence still applies, and measures where long checks spend their time.

[Setup guide](docs/setup.md) · [Install](#installation) · [Run a check](#everyday-use) · [Advisor](#speed-reports-and-advisor) · [Project_X case study](docs/project-x-case-study.md) · [Changelog](CHANGELOG.md)

## What it does

| When | AIEFFICIENCY |
| --- | --- |
| An agent needs evidence for the current change | Records a receipt with the outcome, file state, environment and output. Agents can inspect or wait for the same receipt. |
| A check already passed | Holds the first eligible repeat on the same inputs and shows the previous result. A deliberate repeat or `--force` runs it again. |
| Several sessions need the same machine | Queues participating full checks, parallel pytest runs and workloads marked `--heavy`. Light commands can continue. |
| A full run fails or slows down | Reports failed test IDs, repeated failures, confirmed flaky behavior, time outside pytest and worker replay estimates when the evidence is available. |
| An agent needs to choose the next check | `aieff plan` finds targeted checks, explains when to widen coverage, and identifies running or applicable receipts. |
| A session resumes or loses context | The session card brings back applicable receipts, active checks and confirmed lessons. |

`aieff report --losses` inspects recorded activity for lock waits, stopped checks and other time costs. `aieff watchdog scan` observes process activity. See [Usage](docs/usage.md).

## How it fits into a project

`Project_X` is an anonymized engineering project used to illustrate the workflow. The project or its orchestrator assigns work and sets the merge criteria. AIEFFICIENCY observes checks across agents and returns evidence they can use.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/overview-dark.svg">
  <img alt="Project_X assigns tasks to Claude Code and Codex. Their shell events go to the AIEFFICIENCY hooks, their long checks go through aieff run and the machine slot. Both write receipts with files, environment and outcome, which return to the agents as held repeats, the session card and aieff plan." src="docs/images/overview-light.svg" width="980">
</picture>

## What's new in 1.8.1

The speed report can read first-failure timing from a project's pytest step. It shows when the failure arrived, how long the step continued, and how much of that time an early stop might have avoided. Parallel workers can still finish tests they already started. Partial fail-fast receipts stay distinct from completed full checks.

| Release | Added |
| --- | --- |
| 1.7.4 | A machine-wide slot for participating heavy checks. |
| 1.7.5–1.7.7 | A report for a session's long checks and background analysis with an optional Advisor. |
| 1.7.8 | Stronger correlation between AIEFFICIENCY receipts and compatible project runner receipts. |
| 1.7.9–1.8.0 | A per-repository cooldown and an Advisor trigger based on an unexpected failure or a measured slowdown. |
| 1.8.1 | First-failure timing in the speed report and recognition of partial fail-fast runs. |

See the [changelog](CHANGELOG.md) for update steps and other changes since 1.5.6.

## Speed reports and Advisor

The local speed analysis uses receipts and JUnit results to compare runs and replay recorded test durations across different worker counts. Read it with `aieff report --speed --run <id>`. This works without a model.

The optional **Advisor** uses Claude Code in headless mode to examine a specific problem and propose a change that preserves coverage. Enable it per repository with `[speed] agent = true`. When enabled it can send report and source context to the configured model provider and uses that account's model access. The public configuration uses Sonnet at medium effort unless the project overrides it.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/advisor-dark.svg">
  <img alt="After a long check of 7 minutes or more AIEFFICIENCY writes a local speed report. On a new unexpected failure or a 1.3 times slowdown, and only when the project enabled the Advisor and it is within its rate limits, a read-only Advisor review is added. The lead chooses the next check." src="docs/images/advisor-light.svg" width="980">
</picture>

By default a long check takes at least **7 minutes**. A slowdown trigger starts at **1.3×** the median of at least **three** comparable passing runs. An enabled Advisor starts at most **twice per repository in a rolling 24-hour window**, at least **60 minutes apart**. A fresh failure has a **five-minute** grace period for the `expected-red` mark. See [Speed reports and Advisor settings](docs/configuration.md#speed-reports-and-advisor).

## Project_X in practice

Six recorded full checks took **100.7 minutes**. Three failed. Two failures involved the same test, which passed on the same files and packages in other runs. Those two runs took **33.7 minutes**, about one third of the series.

| Full checks | Runs | Wall time |
| --- | ---: | ---: |
| Passed | 3 | 43.7 min |
| Failed with the same flaky test | 2 | 33.7 min |
| Other failure, flakiness unconfirmed | 1 | 23.3 min |

This is one historical series. The findings show where time went and what a follow-up check could test. They do not establish savings from fixing the test or running the Advisor. The case study includes replay accuracy, model usage by token category and what the new 1.8.1 receipt fields would let a project measure next. [Read the case study](docs/project-x-case-study.md).

Earlier hook benchmarks and 30-day usage figures are available with their measurement scope. [Read the measurements](docs/measurements.md).

## Installation

Use a permanent checkout and a regular Python installation. The hooks use the interpreter you install with. The package has no runtime dependencies. Git improves snapshot precision and speed.

From the checkout in PowerShell, preview the client changes, then install and check them.

```powershell
python -I -B bin\aieff.py install --dry-run
python -I -B bin\aieff.py install --client all
python -I -B bin\aieff.py doctor
python -I -B bin\aieff.py status
```

Use `--client claude` or `--client codex` to install for one client. In Codex, review the AIEFFICIENCY hooks in `/hooks`, approve them and start a new session. Add the checkout's `runtime\` folder to your user `PATH` to type `aieff` directly. The hook notices also show the full launcher path.

| Installation target | Added by `install` |
| --- | --- |
| Claude Code | Hook groups in `~/.claude/settings.json` and a managed rules block in `~/.claude/CLAUDE.md` |
| Codex | Hook groups in `~/.codex/hooks.json` and the same rules block in `~/.codex/AGENTS.md` |
| AIEFFICIENCY checkout | A deployed copy and launchers under `runtime\`, plus local state and backups under `state\` |

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/install-dark.svg">
  <img alt="install deploys launchers and a release into runtime, creates state, adds hook groups and a rules block to ~/.claude and ~/.codex. Following the rules block, the agent later creates .aiefficiency.toml and a .gitignore entry in a project that has tests." src="docs/images/install-light.svg" width="980">
</picture>

Your own text in `CLAUDE.md`, `AGENTS.md` and the settings files stays as it was, including line endings. `uninstall` removes only the AIEFFICIENCY entries.

The hooks apply automatically when a configured client opens a project. A project gets its own check policy from `.aiefficiency.toml` in its root. The rules block asks the agent to create that file, and the `.gitignore` entry for test reports, the first time it works in a project that has tests. The agent tells you which files it created. You can also write them yourself. Start with the [setup guide](docs/setup.md) for a complete configuration example and a first receipt. See [Hooks](docs/hooks.md) for exact events, approval and removal.

## Everyday use

```powershell
aieff run -- uv run pytest -q --junitxml=.check-results/pytest.xml
aieff result --list
aieff result 42
aieff wait 42 --timeout 170
aieff plan
aieff slot
aieff report --speed --run 42
aieff report --losses --days 7
```

Use the receipt number printed by your run in place of `42`. Use `aieff run --force -- <command>` when a fresh check is required, for example after a database or network service changes. Use `aieff run --heavy -- <command>` to queue a benchmark or load test. See the [CLI reference](docs/cli.md).

A project's `.aiefficiency.toml` can describe its full check and keep repeat handling in advisory mode.

```toml
[checks]
full = "uv run pytest -q --junitxml=.check-results/pytest.xml"
full_when = ["pyproject.toml", "src/core/**"]

[gate]
rerun = false

[fingerprint]
ignore = ["*.md", "*.markdown", "*.rst", "*.log", ".check-results/"]

[speed]
agent = false
```

Add `.check-results/` to the project's `.gitignore` to keep the reports out of Git. The `[fingerprint]` entry above also excludes those generated files from the state AIEFFICIENCY compares before and after the check. See the [configuration reference](docs/configuration.md).

### Who launches what

| Component | How it starts |
| --- | --- |
| Main coding agent and task subagents | You or the coding client start them as usual. AIEFFICIENCY hooks supply context and check receipts during the session. |
| Local speed report | AIEFFICIENCY queues it after a qualifying long check. Use `aieff report --speed --run 42` for an on-demand report from recorded results. |
| Advisor | With `[speed] agent = true`, AIEFFICIENCY can start a background Claude Code process when a failure or slowdown meets the trigger and rate limits. The lead receives a report notice on a later hooked action. |

[Connect a project and enable the Advisor](docs/setup.md#enable-the-advisor).

## Support and limits

- Windows is the tested platform. Linux and macOS have partial implementation coverage.
- Result reuse depends on the state the tool can observe. Network services, databases and some file or environment changes need a fresh run.
- The machine slot coordinates participating commands. A direct shell run can bypass it.
- Codex hook evidence depends on recognized runner output for raw shell checks. Use `aieff run` when you need an exit code and a complete receipt.
- Worker replays keep recorded test times fixed. Use a real comparison on the same tree to measure the effect of contention or a different worker count.

[Architecture and snapshot limits](docs/architecture.md) · [Contributing and running tests](CONTRIBUTING.md)
