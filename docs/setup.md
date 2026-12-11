# Set up AIEFFICIENCY

This walkthrough installs AIEFFICIENCY on Windows, connects a pytest project and records a check. It uses `C:\Tools\AIEFFICIENCY` as the installation folder and a pytest project as the example. Substitute the paths and test commands for your own checkout.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/setup-steps-dark.svg">
  <img alt="Four steps: 1 install with a dry run first, then doctor; 2 connect a project with .aiefficiency.toml and a .gitignore entry; 3 aieff plan and aieff run for the first receipt; 4 hand work over by receipt number with aieff result and aieff wait." src="images/setup-steps-light.svg" width="960">
</picture>

## 1. Install for your coding client

Keep the AIEFFICIENCY checkout in a permanent folder. Use a regular Python 3.11 or newer installation so the interpreter is available outside any one project's virtual environment. Install and start at least one supported coding client before registering its hooks.

Open PowerShell in the AIEFFICIENCY checkout. Preview the changes, install for the clients you use, then check the result.

```powershell
python --version
python -I -B bin\aieff.py install --dry-run --client all
python -I -B bin\aieff.py install --client all
python -I -B bin\aieff.py doctor
python -I -B bin\aieff.py status
```

Use `--client claude` or `--client codex` in both install commands to select one client. `doctor` runs simulated hook events and prints `"ok": true` on success. `status` lists the active release, interpreter, installed hook groups and rules blocks.

| Location | What appears there |
| --- | --- |
| `~/.claude/settings.json` | Seven Claude Code hook groups, covering shell events, session start, compaction and subagents |
| `~/.claude/CLAUDE.md` | A managed AIEFFICIENCY rules block for agents |
| `~/.codex/hooks.json` | Four Codex hook groups by default, covering shell events, session start and compaction |
| `~/.codex/AGENTS.md` | The same managed rules block |
| `runtime\` in the installation | The hook launcher, CLI launchers and a deployed copy of the release |
| `state\` in the installation | Client-file backups and local data as the tool runs, including receipts, logs and project lessons |

For **Codex**, open `/hooks`, approve the AIEFFICIENCY entries using the `runtime\aieff_hook.py` launcher, then start a new session. For **Claude Code**, open a project session with the registered hooks. To run `aieff` by name in your current PowerShell, add the runtime folder to that shell's `PATH` and check the version.

```powershell
$env:Path = "C:\Tools\AIEFFICIENCY\runtime;$env:Path"
aieff --version
```

Add the same folder to your Windows user `PATH` if you want the launcher in future terminals. You can also call `C:\Tools\AIEFFICIENCY\runtime\aieff.exe` directly. See [Hooks](hooks.md) for event mappings, custom client homes, Codex state access, updates and removal.

Optionally, copy the two agent profiles (`aiefficiency-advisor`, read-only, and `aiefficiency-maintainer`) into your clients, as described in [agents/README.md](../agents/README.md). Everything else works without them.

## 2. Connect a project

Open the project root in your coding client. The installed hooks already apply there. For a new project the rules block points the agent to this section, so in a project that has tests and no `.aiefficiency.toml` an agent that follows it makes the two changes below before its first long or full check. Review them, or write them yourself as shown. The examples below use a project with pytest available in the Python environment that runs its tests.

Add this entry to the project's `.gitignore` to keep the generated reports out of tracked files.

```gitignore
.check-results/
```

Create `.aiefficiency.toml` in the project root, or merge these sections into the existing file. Replace the test paths with paths that exist in your project.

```toml
[checks]
full = "python -m pytest -q --junitxml=.check-results/full.xml"
full_when = ["pyproject.toml", "conftest.py", "src/core/**"]

[[checks.rule]]
paths = ["src/api/**", "tests/api/**"]
run = "python -m pytest -q tests/api --junitxml=.check-results/api.xml"

[gate]
hold = false

[fingerprint]
ignore = ["*.md", "*.markdown", "*.rst", "*.log", ".check-results/"]

[speed]
report = true
agent = true
```

`[checks] full` identifies your complete check. `full_when` tells `aieff plan` when to suggest it. Each `[[checks.rule]]` maps changed paths to a focused check. With `[gate] hold = false` (the default since 1.8.9; written out here only to show the key) a repeated shell command gets advice about the earlier run and still runs, while `aieff run` returns a receipt that still holds. Change it to `true` to let the hook hold the first eligible repeat of a matching passing check. `[gate] rerun = false` turns reuse off altogether, `aieff run` included.

The `[fingerprint] ignore` list preserves the default exclusions and adds `.check-results/`. AIEFFICIENCY can recognize a newly created Git-ignored report as output from the check. The directory exclusion also keeps later overwrites of these reports from invalidating a receipt. Keep check inputs, such as data and fixture files, outside this directory.

Projects can add configuration over time. For a runner that already writes its own JSON receipt, see the [receipt field mapping](configuration.md#per-test-results-from-your-own-runner) and the [first-failure timing example](usage.md#setting-up-a-project-runner).

## 3. Record and inspect a check

From the project root, run `aieff plan` and select a check that fits the changes. For a change under `tests/api/`, the sample configuration suggests this targeted check.

```powershell
aieff plan
aieff run -- python -m pytest -q tests/api --junitxml=.check-results/api.xml
aieff result --list
```

For a baseline or a required full check, use `aieff run -- python -m pytest -q --junitxml=.check-results/full.xml`. Run any targeted checks suggested by the plan first. Run the check from the project's Claude Code or Codex session to see that session's attribution in the receipt.

`aieff run` prints the receipt number and outcome. Open that receipt with `aieff result 42`, substituting the number from your run. Check whether it still applies to your files and environment before sharing it with another agent. Use `aieff wait 42 --timeout 170` for a receipt that is still running.

For a benchmark or load test, use `aieff run --heavy -- <command>`: it holds the machine alone, with no side check beside it. Declared full checks and parallel pytest runs normally participate in the machine slot automatically. `aieff slot` shows the holder, its activity and the waiting checks.

## 4. How agents are called

| Role | Who calls it | What AIEFFICIENCY supplies |
| --- | --- | --- |
| Main agent | The developer starts Claude Code or Codex | A session card when there is applicable evidence, check receipts and advice on shell events |
| Coding subagent | The lead uses the coding client's normal delegation tools | In Claude Code, delegation advice when the brief names a known check, plus a subagent-start card when relevant |
| Local speed report | AIEFFICIENCY starts a Python background job after a qualifying check, or the developer runs `aieff report --speed --run <id>` | A report on the session's long checks using stored timing and test evidence |
| Advisor | By default (`advisor = "lead"`), the lead of the session that ran the check, after an AIEFFICIENCY request line, as a read-only subagent of its own client. With `advisor = "background"`, AIEFFICIENCY starts an authenticated headless Claude Code process | A task file with the measured facts and the report path. The lead records the answer with `aieff advisor-record`; a background run can read with Claude Code's `Read`, `Grep` and `Glob` tools. The report carries the findings back to the lead. |

For a task handoff, the lead can pass a receipt number and ask the next agent to check it. For example, “Inspect receipt 42 with `aieff result 42`. If it still applies, use it for the current files. Run the focused check for files you change and return its receipt.”

### The Advisor

The Advisor is on by default since 1.8.5. It runs in the client of the session that ran the check: a Codex session's lead starts a Codex subagent, a Claude Code session's lead starts a Claude Code subagent, and the lead chooses the model and reasoning effort. No extra sign-in is needed. The role is [agents/AIEFFICIENCY_ADVISOR.md](../agents/AIEFFICIENCY_ADVISOR.md); with the `aiefficiency-advisor` profile installed, the lead starts it by name. Each request gets a new advisor; earlier answers of the series stay in the report and its folder, and the task file lists earlier proposals with their status.

These are the defaults; a project's `[speed]` block needs them only to change a value:

```toml
[speed]
report = true
agent = true
advisor = "lead"
daily_agent_runs = 2
min_gap_minutes = 60
```

When the lead's next shell call shows the request line, the lead starts the subagent with the named task file and then records the answer:

```powershell
aieff advisor-record --case <case id> --file <file with the final message> --model <model> --effort <effort> --tokens <input>,<cache_read>,<cache_write>,<output> --duration <seconds>
aieff advisor-record --case <case id> --declined "<why>"
aieff advisor-record --case <case id> --proposal 2 --status applied --evidence <commit|#N|#N,#M>
aieff advisor-record --case <case id> --proposal 3 --status declined --reason "<why>"
```

The answer is kept verbatim as `advisor_<request>.md` next to the report (`--answer` is accepted as another name for `--file`). The model, effort, tokens and duration are recorded as the lead reports them; the clients do not confirm them to AIEFFICIENCY. Use `unknown` for model or effort and leave out `--tokens` when the client does not show them; the report then says the cost is unknown. Tokens are stored by kind and never summed. A declined request does not count against the rate limits, and its checks do not trigger another request. After acting on a proposal, mark it `applied` with evidence (a commit, or receipts `#N,#M` before and after, from which AIEFFICIENCY writes a verdict), `declined` or `escalated` with a reason, or `not-done`, so the next advisor sees it; `measured` is written only by AIEFFICIENCY. The answer's `PRIORITY` block becomes the repository's [priority task](usage.md#priority-tasks), resolved with `aieff tasks resolve`.

For the earlier behaviour, set `advisor = "background"` with `model` and `effort` (Claude model families only). Then verify that `claude --version` runs in the environment used by the coding client and that Claude Code is signed in.

1. Run a qualifying check from the coding session. The default threshold is seven minutes. The background report requires a finished receipt with a proven outcome and recorded session.
2. The report job looks for a new unexpected failure or a comparable full-check slowdown. The default slowdown trigger is at least `1.3×` the median of three or more previous comparable passes. The rate settings apply per repository. If a failure was deliberate, run `aieff mark expected-red 42 --note "intentional failing regression test"` within five minutes, substituting the actual receipt number.
3. If `aieff run` leaves the speed job pending, the next supported hook starts it. A later hooked action in the lead session shows the request line (or, in background mode, a notice with the report path). The default folder is `Artifacts/AIEFFICIENCY/` when Git ignores it. Otherwise the file goes under `state/speed/reports/` in the installation.
4. Open the report and review the Advisor's suggestions. The lead or project owner decides what to change and which follow-up check will measure the effect.

When the lead runs the Advisor, report and source context go to the model provider of the lead's client. Set `agent = false` to keep automatic reporting local. The on-demand speed command reads recorded test data in either mode.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `aieff` is unavailable in PowerShell | Use the runtime launcher's full path or add `runtime\` to `PATH`. |
| Codex stays quiet | Check `aieff status`, approve changed hooks in `/hooks`, and start a new session. If the agent cannot open the state database, check [state access](hooks.md#codex-sandbox). |
| A raw shell check has an unproven outcome | Use `aieff run` so the runner can record the exit status. |
| A passing receipt says files changed while the check ran | Check the named paths. If the check wrote a JUnit report there, add its output directory to `[fingerprint] ignore`. |
| No speed report | Check the receipt's duration, outcome, recorded session and JUnit results. Read `aieff report --speed --run <id>` for the data available now. |
| A speed report has no Advisor review | Check `[speed] agent`, the trigger and the repository's rate limits. In lead mode the report says when a review waits for the lead; in background mode check Claude Code access. The Advisor section can show why a review was skipped. |

[Configuration keys](configuration.md) · [Everyday usage](usage.md) · [CLI reference](cli.md)
