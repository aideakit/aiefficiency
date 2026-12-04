# Set up AIEFFICIENCY

This walkthrough installs AIEFFICIENCY on Windows, connects a pytest project and records a check. It uses `C:\Tools\AIEFFICIENCY` as the installation folder and `Project_X` as an example project. Substitute the paths and test commands for your own checkout.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/setup-steps-dark.svg">
  <img alt="Four steps: 1 install, doctor and status; 2 connect a project with .aiefficiency.toml and a .gitignore entry; 3 aieff plan and aieff run for the first receipt; 4 hand work over by receipt number. Codex also asks you to approve the new hooks once." src="images/setup-steps-light.svg" width="980">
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

Add the same folder to your Windows user `PATH` if you want the launcher in future terminals. You can also call `C:\Tools\AIEFFICIENCY\runtime\aieff.cmd` directly. See [Hooks](hooks.md) for event mappings, custom client homes, Codex state access, updates and removal.

## 2. Connect a project

Open the project root in your coding client. The installed hooks already apply there. In a project that has tests and no `.aiefficiency.toml`, the rules block asks the agent to make the two changes below before its first long or full check and to tell you which files it created. Review them, or write them yourself as shown. The examples below use a project with pytest available in the Python environment that runs its tests.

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
rerun = false

[fingerprint]
ignore = ["*.md", "*.markdown", "*.rst", "*.log", ".check-results/"]

[speed]
report = true
agent = false
```

`[checks] full` identifies your complete check. `full_when` tells `aieff plan` when to suggest it. Each `[[checks.rule]]` maps changed paths to a focused check. With `[gate] rerun = false` you can observe the advice while repeated commands continue to run. Change it to `true` to let a hook hold the first eligible repeat of a matching passing check.

The `[fingerprint] ignore` list preserves the default exclusions and adds `.check-results/`. AIEFFICIENCY can detect changes to Git-ignored files, so it needs this entry for the JUnit output the check writes. Keep actual inputs to the check, such as data and fixture files, outside this output directory.

Projects can add configuration over time. For a runner that already writes its own JSON receipt, see the [receipt field mapping](configuration.md#per-test-results-from-your-own-runner) and the [first-failure timing example](usage.md#setting-up-a-project-runner).

## 3. Record and inspect a check

From the project root, first ask which checks fit the changes, then run one through AIEFFICIENCY. Use the same command in the project's Claude Code or Codex session to see attribution in the receipt.

```powershell
aieff plan
aieff run -- python -m pytest -q --junitxml=.check-results/full.xml
aieff result --list
```

`aieff run` prints the receipt number and outcome. Open that receipt with `aieff result 42`, substituting the number from your run. Check whether it still applies to your files and environment before sharing it with another agent. Use `aieff wait 42 --timeout 170` for a receipt that is still running.

For a benchmark or load test, use `aieff run --heavy -- <command>`. Declared full checks and parallel pytest runs normally participate in the machine slot automatically. `aieff slot` shows the holder and waiting checks.

## 4. How agents are called

| Role | Who calls it | What AIEFFICIENCY supplies |
| --- | --- | --- |
| Main agent | The developer starts Claude Code or Codex | A session card when there is applicable evidence, check receipts and advice on shell events |
| Coding subagent | The lead uses the coding client's normal delegation tools | In Claude Code, delegation advice when the brief names a known check, plus a subagent-start card when relevant |
| Local speed report | AIEFFICIENCY starts a Python background job after a qualifying check, or the developer runs `aieff report --speed --run <id>` | A report on the session's long checks using stored timing and test evidence |
| Advisor | AIEFFICIENCY starts an authenticated headless Claude Code process when enabled and eligible | The process can read the report and project files with Claude Code's `Read`, `Grep` and `Glob` tools. The report carries its findings back to the lead. |

For a task handoff, the lead can pass a receipt number and ask the next agent to check it. For example, “Inspect receipt 42 with `aieff result 42`. If it still applies, use it for the current files. Run the focused check for files you change and return its receipt.”

### Enable the Advisor

Verify that `claude --version` runs in the environment used by the coding client and that Claude Code is signed in. A check can come from Codex or Claude Code. The Advisor itself uses the Claude Code CLI. The public package supplies the Advisor prompt and read tools.

In the project's `.aiefficiency.toml`, update its existing `[speed]` block.

```toml
[speed]
report = true
agent = true
model = "sonnet"
effort = "medium"
daily_agent_runs = 2
min_gap_minutes = 60
```

1. Run a qualifying check from the coding session. The default threshold is seven minutes. The background report requires a finished receipt with a proven outcome and recorded session.
2. The report job looks for a new unexpected failure or a comparable full-check slowdown. The default slowdown trigger is at least `1.3×` the median of three or more previous comparable passes. The rate settings apply per repository. If a failure was deliberate, run `aieff mark expected-red 42 --note "intentional failing regression test"` within five minutes, substituting the actual receipt number.
3. If `aieff run` leaves the speed job pending, the next supported hook starts it. A later hooked action in the lead session can show a notice with the report path. The default folder is `Artifacts/AIEFFICIENCY/` when Git ignores it. Otherwise the file goes under `state/speed/reports/` in the installation.
4. Open the report and review the Advisor's suggestions. The lead or project owner decides what to change and which follow-up check will measure the effect.

With the Advisor enabled, report and source context can be sent to the configured model provider. Set `agent = false` to keep automatic reporting local. The on-demand speed command reads recorded test data in either mode.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `aieff` is unavailable in PowerShell | Use the runtime launcher's full path or add `runtime\` to `PATH`. |
| Codex stays quiet | Check `aieff status`, approve changed hooks in `/hooks`, and start a new session. If the agent cannot open the state database, check [state access](hooks.md#codex-sandbox). |
| A raw shell check has an unproven outcome | Use `aieff run` so the runner can record the exit status. |
| A passing receipt says files changed while the check ran | Check the named paths. If the check wrote a JUnit report there, add its output directory to `[fingerprint] ignore`. |
| No speed report | Check the receipt's duration, outcome, recorded session and JUnit results. Read `aieff report --speed --run <id>` for the data available now. |
| A speed report has no Advisor review | Check `[speed] agent`, Claude Code access, the trigger and the repository's rate limits. The Advisor section can show why a review was skipped. |

[Configuration keys](configuration.md) · [Everyday usage](usage.md) · [CLI reference](cli.md)
