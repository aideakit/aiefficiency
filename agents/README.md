# Specialised agents

AIEFFICIENCY ships two agent roles. Hooks never start them: the lead agent of a session starts them as subagents of its own client, and only when it needs them.

| Role | What it does | Writes files? | Who starts it |
|---|---|---|---|
| `aiefficiency-advisor` | Reads the receipts and speed reports of a series of long checks and returns up to five ranked, measured proposals to shorten them at the same coverage, each with a remedy id; its `PRIORITY` block names the top one, which becomes the repository's [priority task](../docs/usage.md#priority-tasks) | No, read-only | The lead, after an `[AIEFFICIENCY]` line asks for a speed review, or when you ask how to make checks faster |
| `aiefficiency-maintainer` | Takes one confirmed AIEFFICIENCY defect (expected behavior, observed behavior, evidence), reproduces it, fixes the class of the defect on a branch with a test and runs the suite | Yes, in your AIEFFICIENCY clone only | The lead, when it has a confirmed defect of AIEFFICIENCY itself |

The role text lives in [AIEFFICIENCY_ADVISOR.md](AIEFFICIENCY_ADVISOR.md) and [AIEFFICIENCY_MAINTAINER.md](AIEFFICIENCY_MAINTAINER.md). The client profiles in `claude/` and `codex/` only point to those files.

## Install the profiles

`aieff install` does not copy the profiles. Copy them once, replacing `{AIEFF_HOME}` with your AIEFFICIENCY folder written with forward slashes (Codex reads the path inside a TOML string, where a backslash starts an escape). From the AIEFFICIENCY folder in PowerShell:

```powershell
$aieffHome = (Get-Location).Path -replace '\\', '/'
foreach ($pair in @(@('claude', '*.md'), @('codex', '*.toml'))) {
  $dest = Join-Path $HOME ".$($pair[0])\agents"
  New-Item -ItemType Directory -Force $dest | Out-Null
  foreach ($f in Get-ChildItem "agents\$($pair[0])\$($pair[1])") {
    $text = [IO.File]::ReadAllText($f.FullName).Replace('{AIEFF_HOME}', $aieffHome)
    [IO.File]::WriteAllText((Join-Path $dest $f.Name), $text)   # UTF-8 without a byte order mark
  }
}
```

If you use a custom client home (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`), copy into its `agents` folder instead. Start a new session afterwards so the client loads the profiles. Repeat the copy after you move the AIEFFICIENCY folder.

Without the profiles everything else works. When AIEFFICIENCY asks for a speed review, the lead can start any read-only subagent of its client and give it the task file together with `agents/AIEFFICIENCY_ADVISOR.md`.

## Rules both roles follow

- One request or case, one fresh agent; earlier answers are read from the speed report, not from a continued conversation.
- Proposals that change a merge gate or the set of required checks are marked **owner decision**.
- Token use is reported by kind (input, cache read, cache write, output), never summed and never converted to money: `aieff advisor-record --tokens input,cache_read,cache_write,output`, or `--tokens unknown` when the client does not show them.
