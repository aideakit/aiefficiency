# Hooks

This page lists every hook AIEFFICIENCY registers, what each one does, how installation changes your client settings, and how to approve, pause, update and remove the hooks.

In the commands below, `<AIEFF_HOME>` is the folder you installed AIEFFICIENCY into (for example `C:\Tools\AIEFFICIENCY`). Maintenance commands (`install`, `uninstall`, `deploy`, `rollback`, `restore-state`) run from the repository entry point, `python -I -B <AIEFF_HOME>\bin\aieff.py`. Everyday commands for agents run the deployed release through `<AIEFF_HOME>\runtime\aieff.exe` or `aieff.cmd` (or `aieff`, once `runtime` is on `PATH`).

## What is installed and where

| File | What AIEFFICIENCY adds |
|---|---|
| `~/.claude/settings.json` | 7 hook groups (table below), and six read-only allow rules: `Bash(aieff result *)`, `Bash(aieff report *)`, `Bash(aieff slot *)` and the same three for `PowerShell`, so reviewer subagents in a restrictive permission mode can read receipts. `uninstall` removes exactly these rules. |
| `~/.claude/CLAUDE.md` | a managed rules block between `<!-- BEGIN AIEFFICIENCY ... -->` and `<!-- END AIEFFICIENCY -->` |
| `~/.codex/hooks.json` | 4 hook groups, 6 with `--codex-wait` |
| `~/.codex/AGENTS.md` | the same managed rules block |
| `<AIEFF_HOME>\runtime\` | stable launchers `aieff_hook.py` (hooks), `aieff.py`, `aieff.exe`, `aieff.cmd` and an extensionless `aieff` for Git Bash (agents; see [Windows launchers](usage.md#windows-launchers)), deployed releases in `releases\<version>-<time>-<hash>\`, the publication pointer `current` |
| `<AIEFF_HOME>\state\` | database `aieff.sqlite3`, saved check logs `out\<project>\`, project lessons, backups `backups\`, `errors.log` |

`CLAUDE_CONFIG_DIR` and `CODEX_HOME` are respected when they point the clients elsewhere. Codex hooks are skipped with a note when the Codex home folder does not exist.

The hooks are global: they work in every project and folder, with or without git, for the main agent and for subagents. There is no per-project installation; a project changes the behaviour with `.aiefficiency.toml` ([configuration.md](configuration.md)).

### Claude Code hook groups

| Event | Matcher | Timeout | What the hook does |
|---|---|---|---|
| `PreToolUse` | `Bash\|PowerShell` | 15 s | Decides whether the command is a check and whether an equal check already passed on the same files and environment. By default adds one line of advice about the earlier run (when, by whom, how long, outcome) and lets the command run; with `[gate] hold = true` in a project it holds the first such repeat (`permissionDecision: deny` with the earlier result). Always holds once a Python call that would wait for a program on an empty standard input until the tool timeout; the same call again runs. Ordinary commands are recognised from their text and exit without opening Git or loading Python's `json` and `re` modules (a command that changes folders, such as `cd X && ls`, still loads `re`), and without the database except for a timing sample of one call in 50. Before a check command of the main agent, also shows the repository's [priority task](usage.md#priority-tasks), if there is one. |
| `PreToolUse` | `Agent\|Task` | 10 s | Before a subagent starts: if its brief names a check that already has a receipt, tells the lead agent the receipt number and outcome. Never denies. |
| `PostToolUse` | `Bash\|PowerShell` | 15 s | Records the outcome of a check, reads per-test results, adds post-check signals (shared cause, flaky test). |
| `PostToolUseFailure` | `Bash\|PowerShell` | 15 s | The same for a command that exited with a non-zero code. |
| `SessionStart` | (all) | 10 s | The session-start card and confirmed lessons, then the repository's priority task for the main agent; also runs after context compaction and on resume. Runs the daily database cleanup. Since 1.9.1 also starts the background release check at most once every 24 hours and shows the user a notice once per new release (see below). |
| `PreCompact` | (all) | 10 s | Starts a new context count after compaction, because the agent no longer has the earlier output. |
| `SubagentStart` | (all) | 10 s | Tells a subagent which checks hold for the current files and which are running now, plus applicable lessons. |

Each group has exactly one handler and no `if` filter, so every shell command starts the hook once before and once after it. (Claude Code runs every matching `if` handler as its own process, and all of them for a command it cannot split, such as one with `$(...)` or a `for` loop; earlier versions with keyword filters launched the hook 2.3 times per command on average.) Hooks after `Read` and `Edit` are not installed: in three weeks of the author's transcripts, identical re-reads were 8 of 8,690.

A Claude Code handler looks like this:

```json
{
  "type": "command",
  "command": "C:\\Python313\\pythonw.exe",
  "args": ["-I", "-B", "C:\\Tools\\AIEFFICIENCY\\runtime\\aieff_hook.py", "--client", "claude", "--event", "pre"],
  "timeout": 15
}
```

### Codex hook groups

| Event | Matcher | Timeout | What the hook does |
|---|---|---|---|
| `PreToolUse` | `^Bash$` | 15 s | Same as Claude's `PreToolUse` for shell commands. |
| `PostToolUse` | `^Bash$` | 15 s | Records the outcome. Codex has no failure event and passes no exit code, so the outcome comes from the runner's final summary line. |
| `SessionStart` | (all) | 10 s | Card and lessons, as in Claude Code. |
| `PreCompact` | (all) | 10 s | Starts a new context count, as in Claude Code. |
| `PreToolUse` (opt-in) | `wait_agent\|collaborationwait_agent\|multi_agent_v1wait_agent` | 10 s | After two `wait_agent` calls of one agent timed out in a row, lengthens the third short wait to 300 s. Changes only `timeout_ms`. |
| `PostToolUse` (opt-in) | same as above | 10 s | Tracks the wait results that drive the rule above. |

Codex matches a filter made only of letters, digits, `_` and `|` by exact name, and passes namespaced tool names joined without a separator (`collaborationwait_agent`), which is why the wait matcher lists three spellings. Install the wait groups with `install --client codex --codex-wait`; remove them with `--no-codex-wait`; a plain re-install keeps whatever is installed. Switch the rule off for a project with `[wait] extend_agent_waits = false`, or everywhere with `AIEFF_MODE=advise`.

A Codex handler is one PowerShell command line:

```json
{
  "type": "command",
  "command": "& \"C:\\Python313\\pythonw.exe\" -I -B \"C:\\Tools\\AIEFFICIENCY\\runtime\\aieff_hook.py\" --client codex --event pre",
  "timeout": 15
}
```

### Which Python the hooks use

`install` writes the interpreter it runs with into the hook commands: `pythonw.exe` next to it when that exists (no console window per hook), otherwise the interpreter itself. Set `AIEFF_PYTHONW` before `install` to choose another one. Run `install` with a Python that stays in place; a project's `.venv` is a poor choice because deleting it breaks every hook.

## How installation edits your files

- Every file is copied to `<AIEFF_HOME>\state\backups\<time>\` before it changes.
- The write is atomic (temporary file and rename). If the file changed while `install` was preparing it, nothing is written and you are asked to run it again.
- After writing, the file is read back, and everything that is not an AIEFFICIENCY entry must be unchanged; otherwise the command stops with an error. Line endings (CRLF or LF) are kept.
- A repeated `install` replaces AIEFFICIENCY's own groups in place and never adds duplicates. When nothing changed, the result says `"changed": false`.
- AIEFFICIENCY recognises its own handlers by the launcher name together with `--client claude|codex`, so a foreign hook that merely mentions a file called `aieff.py` is never touched.
- In Codex, AIEFFICIENCY's groups are appended at the end of each event list. Codex keys its trust approvals by position, so the approvals of your other hooks do not move.
- `--dry-run` prints what would change and writes nothing.

The managed rules block is generated from [`rules/agent_rules_block.md`](../rules/agent_rules_block.md); `{AIEFF_HOME}` in it becomes your installation folder. Edit that file, not the block in `CLAUDE.md` or `AGENTS.md`; the next `install` replaces the block. `aieff status` and `doctor` report a block that is out of date.

## Hook releases: deploy and rollback

The hooks never run the files in `src\`. `deploy` (also run by `install`) copies the current sources into `runtime\releases\<version>-<time>-<hash>\` and switches the pointer `runtime\current` to it atomically. Calls already in progress finish on the old release. Because the hook command text never changes between releases, Codex approvals survive updates.

| Task | Command |
|---|---|
| Publish the code you just pulled or changed | `python -I -B bin\aieff.py deploy` |
| Check whether the active release matches the sources | `aieff status` → `runtime.current_matches_repo` |
| Return to the previous release and its state | `python -I -B bin\aieff.py rollback` |
| Restore a state backup into a fresh folder | `python -I -B bin\aieff.py restore-state <backup> <destination>` |

Run `install` again only when the hook set or the rules block changed (use `install --rules-only` to update only existing managed rules blocks without touching `hooks.json` or `settings.json`). When a new release changes the database schema, `deploy` prepares a separate copy of the state for it and keeps the old one, so `rollback` stays possible.

## Automatic update checks and safe updates (1.9.1)

AIEFFICIENCY checks official GitHub Releases (`aideakit/aiefficiency`) asynchronously at most once every 24 hours per installation and caches the result in `state\update-state.json` (shared across Claude Code, Codex, all projects, and subagents). Ordinary shell hooks never perform network calls.

- **Notifications:** when a newer stable public release is found (never drafts, prereleases, or local versions newer than public), `SessionStart` displays a short user-visible notice (`systemMessage`) once per version. Release notes are sanitized and never injected into AI instructions.
- **Commands:**
  - `aieff update status` — installed version, latest cached version, auto-check state, install type, and release notes.
  - `aieff update check` — manual check immediately (ignores the 24-hour interval).
  - `aieff update` — download, verify, back up, deploy, and run `doctor` after explicit user confirmation (`--dry-run` previews; `--yes` skips the interactive prompt after user approval; AI agents must not run updates without explicit permission). Refuses to overwrite local source edits or run while checks are active, never modifies Codex `hooks.json` automatically, and rolls back automatically if `deploy` or `doctor` fails.
  - `aieff update later [--days N]` — snooze reminders (default 7 days).
  - `aieff update skip [VERSION]` — skip a specific version (newer versions still notify).
  - `aieff update disable` / `aieff update enable` — disable or re-enable automatic 24-hour checks (`AIEFF_UPDATE_DISABLE=1` also disables them).
- **Privacy:** no telemetry; only a plain HTTPS `GET` to GitHub Releases. No project, command, or user data is sent.
- **Upgrading from 1.8.8 or 1.9.0:** earlier versions do not include Update Manager, so update once manually (`git pull` or extract the release archive into your install folder, keeping `state\` and `runtime\`, then run `python -I -B bin\aieff.py deploy` and `python -I -B bin\aieff.py install --rules-only`). From 1.9.1 onward, notifications are automatic.

Claude Code re-reads `settings.json` in sessions that are already open, so `install`, `uninstall`, `disable`, `deploy` and `rollback` take effect at once in every session.

## Codex: approving the hooks

Codex does not run a new or changed hook until you approve it. AIEFFICIENCY never writes Codex trust state and does not use `--dangerously-bypass-hook-trust`.

1. Start `codex` in a terminal. In the "Hooks need review" dialog, approve the four hooks whose command contains `runtime\aieff_hook.py` (six with `--codex-wait`). If the dialog does not appear, enter `/hooks`, select each such hook and press `t`.
2. Run `aieff status`. Under `codex_trust`, every entry should show `"trust_entry": true`.
3. Start a new Codex session: sessions opened before the approval may not have the hooks.

`trust_entry: true` only means an approval record exists; it does not prove the record matches the current hook definition. If Codex shows "Hooks need review" again, approve again. Until the hooks are approved, Codex works as before, only without AIEFFICIENCY.

To confirm the hooks work, run a check of at least 15 s twice in a new Codex session without changing anything (for example `python -m unittest discover -s tests -v` with a `yield_time_ms` of at least 60000). The second run should carry an `[AIEFFICIENCY]` message about the first run (when, how long, outcome). In a project with `[gate] hold = true` the second run is held instead, and asking for it a third time runs it. `aieff report` then shows the advice or the held repeat.

## Codex sandbox

Codex hooks run outside the sandbox and can always write to `<AIEFF_HOME>\state`. The agent's own `aieff run`, `wait`, `result` and `plan` commands run inside it. With `sandbox_mode = "workspace-write"` they may write only to the session's working folder, temporary folders and `writable_roots`, so without permission `aieff run` cannot open the database: it prints `error: state database in ...: unable to open database file. Nothing was run.` and exits with code 2.

Allow the state folder in `~/.codex/config.toml`:

```toml
[sandbox_workspace_write]
writable_roots = ['C:\Tools\AIEFFICIENCY\state']
```

For a single session you can use `codex --add-dir "C:\Tools\AIEFFICIENCY\state" -C <folder>` instead (not verified live). `danger-full-access` has no restriction. AIEFFICIENCY does not change Codex settings itself.

From inside the sandbox a Codex agent cannot open a runner process started outside it (by Claude Code or your terminal): Windows answers "access denied". AIEFFICIENCY treats that as "unknown", not as "ended": a process counts as ended only when its PID is gone from the process list, and a cancel that could not reach the runner leaves the receipt untouched and says where it can be stopped.

## Hook failures and cost

- A hook never stands in the agent's way because of its own problem. Any error is written to `<AIEFF_HOME>\state\errors.log` (error type and place in the code, never the command text), and the hook exits silently with code 0.
- A hard deadline of 6 s ends any hook call, whatever it is doing. The database runs in WAL mode with autocommit, so an interrupted write leaves no partial commit.
- If the launcher itself cannot start a release, the hook also exits silently and leaves at most one line a minute in `state\launcher-errors.log`; `aieff status` shows the last lines.
- Command text and output are masked for common secret forms (tokens, keys, passwords, credentials in URLs) before they are stored.
- Cost: one launch before and one after each shell command. Since 1.8.9 a two-stage text screen lets an ordinary command leave the hook without opening the database, Git or heavy modules; its cost is sampled, one call in 50. Since 1.9.9 that path also loads neither `json` nor `re`. In a bench of whole hook processes on the author's idle machine (11 Dec 2026, n = 60 interleaved calls, medians) a call around an ordinary command took about 28 ms in 1.9.9 against 38–39 ms in 1.9.8, for Claude Code and Codex alike; most of what remains is the start of Python. A command with a folder move (`cd X && ls`) still parses the move: 41 ms. A check command still takes the full path, including the project snapshot: about 270 ms before and 360 ms after it on the idle machine in the 1.8.9 bench; 1.9.8 cut its in-process part by 22 to 37% by compiling patterns on first use, and added a private Git index copy and a cache of parsed receipts for fresh worktrees and large project runners. `aieff report` and `aieff report --value` show the measured cost on your machine.

## Diagnostics

| Command | What it shows |
|---|---|
| `aieff status` | installed hook groups per client, whether the rules block is current, Codex approvals, the active and previous release, the hook interpreter, recent launcher errors |
| `python -I -B bin\aieff.py doctor` | a self-test of the hook process on simulated events in a temporary folder; your data is not touched |
| `aieff report` | the last 7 days: checks, held repeats, accepted and repeated holds, estimated time saved, hook cost |
| `aieff report --project <folder> --days 30 --json` | the same for one project and period, as JSON |
| `aieff report --value [--days 14]` | hook cost by layer, estimated savings, checks with an unknown outcome, machine-slot runs, error rates, size of the rules block and the card |

Set `AIEFF_DEBUG_PAYLOAD=1` in a client's environment to append the shape of each hook payload (keys and types, no values) to `state\payload-shapes.jsonl`, up to 1 MB. This helps when a client update changes its event format.

## Pausing and switching off

| Scope | How |
|---|---|
| Everything, for all sessions, without editing settings | `aieff disable` (creates `state\DISABLED`); `aieff enable` to resume |
| One client launch | `AIEFF_DISABLE=1` in that client's environment |
| Let the hook hold a repeated check (off by default since 1.8.9) | `[gate] hold = true` in a project |
| No reuse at all: advice only, and `aieff run` always runs | `AIEFF_MODE=advise`, or `[gate] rerun = false` in a project |
| Automatic update checks | `aieff update disable`, or `AIEFF_UPDATE_DISABLE=1` |
| Everything, through the environment | `AIEFF_MODE=off` |
| One project | `enabled = false` in its `.aiefficiency.toml` (also hides lessons) |
| Only the session-start card | `[startup] state_card = false` |

## Removing AIEFFICIENCY

```powershell
python -I -B bin\aieff.py uninstall --client all              # hooks and rules blocks
python -I -B bin\aieff.py uninstall --client all --keep-rules # hooks only
python -I -B bin\aieff.py uninstall --client all --dry-run    # preview
```

`uninstall` removes only AIEFFICIENCY's entries; settings you added after installation stay. Each changed file is backed up to `state\backups\<time>-uninstall\` first.

In Codex, foreign hook groups that stood after AIEFFICIENCY's move up by one position, and Codex asks you to approve them again (`/hooks`). The command result lists such groups under `positions_shifted`.

To restore a whole client file as it was before installation (only if nobody changed it since), copy it back from `state\backups\<time>\.claude\` or `state\backups\<time>\.codex\`.

For a complete removal, run `uninstall --client all`, then delete `<AIEFF_HOME>\runtime` and `<AIEFF_HOME>\state`, and finally the folder itself. Remove `<AIEFF_HOME>\runtime` from `PATH` and the `writable_roots` entry from `~/.codex/config.toml` if you added them.

## Known gaps in the client hook APIs

- Codex passes no exit code to hooks: for `exec_command`, the tool response is output text only. An outcome there is proven only by the runner's final summary line; a line `Process exited with code N` is used when the client sends it.
- Codex sends no post-call event for a command that is still running (it went to the background), and `write_stdin` and the code-mode `wait` call no hooks at all. Only the rules block helps there.
- If you put an AIEFFICIENCY handler by hand inside one of your own hook groups, `install` does not recognise it as its own group and adds a separate one.
- `aieff rules check` follows Claude Code's default "project instructions" setting. If you enabled loading both `CLAUDE.md` and `AGENTS.md` in Claude Code, the check does not see that.
