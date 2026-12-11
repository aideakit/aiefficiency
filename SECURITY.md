# Security

## Reporting a vulnerability

Please report security problems privately, through GitHub's **Report a vulnerability** button on the repository's Security tab, rather than in a public issue. Include the AIEFFICIENCY version (`aieff --version`), the client and its version, and the smallest steps that show the problem. Remove secrets, private paths and transcript content from anything you send.

Supported version: the latest release only.

## What AIEFFICIENCY can access

AIEFFICIENCY runs on your computer with your user's rights, inside hook processes that Claude Code and Codex start, and as the `aieff` command.

| It reads | Why |
|---|---|
| The command text, working folder and output of shell commands your agents run (from the hook payload) | To recognise checks, judge their outcome and record receipts |
| File metadata and Git state of the project a check runs in (sizes, times, Git blob IDs), `.env*` files in the project root, and files you declare as inputs | To tell whether an earlier result still applies |
| Per-test results (JUnit XML, a project runner's JSON receipt) | Speed reports and failure signals |
| The clients' own transcript files under their home folders, only when you run `aieff report --losses` | Measuring waits and time losses on request |
| The Windows process list, for `aieff watchdog` and receipt liveness | Observe-only; it never stops or signals a process |
| CPU time of the whole machine and of the check's own processes, during `aieff run` | The receipt's machine-load line, so a run slowed by other work is not read as a slower check |

| It writes | Where |
|---|---|
| Hook entries, six read-only `aieff` allow rules (Claude Code) and one managed rules block | `~/.claude/settings.json`, `~/.claude/CLAUDE.md`, `~/.codex/hooks.json`, `~/.codex/AGENTS.md`, each backed up first; `uninstall` removes exactly these |
| Receipts, signals, test results, timings | `state/aieff.sqlite3` inside the installation folder |
| Check logs | `state/out/`, masked for common secret forms, kept 30 days |
| Speed reports and the repository's priority tasks (`OPEN_TASKS.md`) | `Artifacts/AIEFFICIENCY/` in the project when Git ignores it, otherwise under `state/` |
| Private copies of Git indexes, hashes of files read for snapshots, parsed project receipts | `state/cache/`, outside the project folder; the project's own Git index is only read |
| Project lessons | `state/projects/<id>/`, outside the project folder |

It never writes Codex trust state, never edits a project's own rule files unless you run `aieff rules connect`, and never rewrites or wraps the commands your agents run.

## Network and models

AIEFFICIENCY sends no telemetry and calls no AI model by itself.

Starting in 1.9.1, Update Manager makes at most one optional HTTPS `GET` request every 24 hours to the official public GitHub Releases API (`https://api.github.com/repos/aideakit/aiefficiency/releases/latest`) from a detached background process spawned on session start. The request carries no project paths, commands, check results, session IDs, user data, or API keys. Release downloads occur only when you explicitly confirm `aieff update` and are restricted to official GitHub HTTPS hosts with redirect validation, SHA-256 verification when published or requested, archive safety checks, and automatic rollback on failure. External release notes are treated strictly as untrusted data and sanitized before display. Disable automatic update checks at any time with `aieff update disable` or `AIEFF_UPDATE_DISABLE=1`.

The read-only Advisor is the only part that involves a model: when a long check fails or slows down, AIEFFICIENCY asks your session's lead agent to start a subagent of its own client. That subagent reads the speed report and source files like any other subagent, so this content goes to the model provider of the client you already use. Set `[speed] agent = false` to turn these requests off. With `[speed] advisor = "background"` (off by default), AIEFFICIENCY starts a headless Claude Code process itself.

## Secrets

Before command text or output is stored, common secret forms (tokens, keys, passwords in URLs and assignments) are masked. The masking is pattern-based and cannot recognise every secret, so do not print secrets in check output. Declared input variables whose names look like secrets are refused, and the receipt stores a hash of declared values, not the values.
