# AIEFFICIENCY

**AIEFFICIENCY keeps AI coding agents from rerunning tests that already passed, and shows where their test time goes.**

Version 1.8.2 · Windows · Python 3.11+ · no runtime dependencies · [MIT license](LICENSE)

[Install](#install) · [Setup guide](docs/setup.md) · [Commands](#everyday-commands) · [Real example](#a-real-example) · [Changelog](CHANGELOG.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/overview-dark.svg">
  <img alt="AI agent A runs the tests, which take 20 minutes. AIEFFICIENCY records receipt 42: passed, files unchanged, environment unchanged. AI agents B and C get receipt 42 with no wait. A changed file, a different environment or a deliberate second run starts a fresh check." src="docs/images/overview-light.svg" width="960">
</picture>

## In plain words

Think of a shift log on a factory floor. When one AI agent runs the tests, AIEFFICIENCY writes down what was tested, on which files, in which environment, and the result. The next agent reads that entry instead of running the same 20-minute suite again. If a file or the environment changed, the entry no longer applies and the check runs fresh.

It works with any AI coding agent that can run a shell command. Everything runs locally in plain Python. Only the optional Advisor calls an AI model, and only after a project turns it on.

## What it does

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/capabilities-dark.svg">
  <img alt="Six features: a receipt for every check; skips needless repeats; shares results between agents; heavy checks take turns; finds lost time in flaky tests, repeated failures and slow runs; calls AI only when needed." src="docs/images/capabilities-light.svg" width="960">
</picture>

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/advisor-dark.svg">
  <img alt="Step 1: an agent runs a test or a check. Step 2: plain Python records the result. If there is no real problem, the agent keeps working and no model is called. If there is a real problem, the optional read-only AI Advisor gives advice to the agent." src="docs/images/advisor-light.svg" width="960">
</picture>

To turn the Advisor on for a project, add `[speed] agent = true` to its `.aiefficiency.toml`. See [Advisor settings](docs/configuration.md#speed-reports-and-advisor).

## What it can save

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/savings-dark.svg">
  <img alt="Three agents need the same 20-minute test run. Without AIEFFICIENCY each runs it: 60 agent-minutes. With it, one run is shared: 20 agent-minutes, 40 minutes saved. Over 30 days on one installation, held repeats saved 8.7 minutes." src="docs/images/savings-light.svg" width="960">
</picture>

Your savings depend on how often your agents repeat the same check. The [measurements](docs/measurements.md) page has the 30-day figures.

## A real example

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/project-x-dark.svg">
  <img alt="Six full test runs of Project_X took 100.7 minutes: 43.7 minutes for 3 passing runs, 33.7 minutes for 2 runs that failed on the same flaky test, 23.3 minutes for 1 other failure." src="docs/images/project-x-light.svg" width="960">
</picture>

The flaky test failed in two runs and passed on the same files in others. [Read the case study](docs/project-x-case-study.md).

## Where it helps most

| Situation | What you get |
| --- | --- |
| Several agents or sessions work in one repository | One passing run serves all of them |
| The full test suite takes minutes, not seconds | Fewer long repeats and shorter waits |
| Tests sometimes fail for no clear reason | A report of flaky tests and the time they cost |
| Big suites from different projects share one machine | Heavy checks take turns; light commands keep going |

It does little for a suite that finishes in under 15 seconds: repeating such a check is cheaper than holding it, so AIEFFICIENCY lets it run.

## Install

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/install-dark.svg">
  <img alt="Step 1: run install, one command that backs up your settings first. Step 2: agents get hooks and a rules block in each coding client's settings. Step 3: the agent adds .aiefficiency.toml to a project on first use. Uninstall removes only AIEFFICIENCY's entries." src="docs/images/install-light.svg" width="960">
</picture>

Put the repository in a permanent folder. In PowerShell, from that folder:

```powershell
python -I -B bin\aieff.py install --dry-run --client all
python -I -B bin\aieff.py install --client all
python -I -B bin\aieff.py doctor
```

The first command only shows what would change. `install` backs up every file it edits, and your own text in them stays as it was. Some coding clients ask you to approve new hooks once; start a new session afterwards. To type `aieff` instead of the full path, add the repository's `runtime\` folder to your user `PATH`.

The first time an agent works in a project that has tests, it creates `.aiefficiency.toml` and a `.gitignore` entry for test reports, then tells you which files it created. To write them yourself, follow the [setup guide](docs/setup.md).

To remove the hooks and the rules block, run `python -I -B bin\aieff.py uninstall --client all`.

## Everyday commands

| Command | What it does |
| --- | --- |
| `aieff run -- <test command>` | Runs a check and records a receipt |
| `aieff result --list` | Lists recent receipts and whether each one still applies |
| `aieff wait 42` | Waits for check 42 to finish |
| `aieff plan` | Suggests the next check: a targeted one or the full suite |
| `aieff report --speed --run 42` | Shows where the time of run 42 went |

Use the receipt number your run printed in place of `42`. When you need a fresh run, for example after a database or a network service changed, use `aieff run --force -- <command>`. All commands are in the [CLI reference](docs/cli.md).

## Support and limits

- Windows is the tested platform. Linux and macOS are partly covered.
- The automatic hooks and the rules block are installed for two coding clients today: Claude Code and Codex. Any other agent can call `aieff` directly. The optional Advisor runs through the Claude Code CLI.
- A result is reused only when AIEFFICIENCY can see that nothing changed. Databases, network services and some environment changes are invisible to it, so use `--force` for checks that depend on them.
- For an exact exit code and a complete receipt, run checks through `aieff run`.
- The machine slot coordinates only the commands that go through it. A direct shell run can bypass it.
- Savings beyond skipped repeats, such as fixing a flaky test or following Advisor advice, are not measured yet.

## Documentation

[Setup](docs/setup.md) · [Usage](docs/usage.md) · [Configuration](docs/configuration.md) · [CLI](docs/cli.md) · [Hooks](docs/hooks.md) · [Architecture](docs/architecture.md) · [Measurements](docs/measurements.md) · [Contributing](CONTRIBUTING.md)
