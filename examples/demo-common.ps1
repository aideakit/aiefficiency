# Shared setup of the AIEFFICIENCY examples. Each run.ps1 dot-sources this file after setting $Example,
# $WorkDir and $Python, and calls Stop-Demo in its `finally` block.
#
# Isolation: the demo Git repository, AIEFFICIENCY's state database and logs, its home folder and the machine-slot
# lock all live in one demo folder. Client folders (CLAUDE_CONFIG_DIR, CODEX_HOME) point there as well, and the
# variables a coding agent sets for its commands are cleared, so nothing reaches your real AIEFFICIENCY state,
# ~/.claude or ~/.codex. The environment and the current folder are restored when the script ends.
# Nothing is installed: the CLI runs straight from this checkout (python -I -B bin\aieff.py).

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2

$AieffRepo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path  # this file is <repository>\examples\demo-common.ps1
$AieffPy = Join-Path $AieffRepo 'bin\aieff.py'
$DemoTemplate = Join-Path $AieffRepo 'examples\demo-project'
$DemoMarker = '.aieff-demo'

$SavedEnv = @{}
Get-ChildItem env: | ForEach-Object { $SavedEnv[$_.Name] = $_.Value }
$SavedLocation = Get-Location

$DemoRoot = Join-Path $WorkDir $Example
if (Test-Path $DemoRoot) {
    if (-not (Test-Path (Join-Path $DemoRoot $DemoMarker))) {
        throw "$DemoRoot exists and was not made by these examples; choose another -WorkDir."
    }
    Remove-Item -Recurse -Force $DemoRoot  # a demo folder of an earlier run of this example
}
New-Item -ItemType Directory -Force $DemoRoot | Out-Null
Set-Content -Path (Join-Path $DemoRoot $DemoMarker) -Value 'AIEFFICIENCY example demo folder; safe to delete.'

# Agent variables of the shell you run this from (Claude Code, Codex) and earlier AIEFFICIENCY settings.
$names = @(Get-ChildItem env: | Where-Object { $_.Name -match '^(CLAUDECODE|CLAUDE_CODE_|CLAUDE_PROJECT_DIR|CODEX_|AIEFF_)' } |
            ForEach-Object { $_.Name })
foreach ($name in $names) { Remove-Item "env:$name" -ErrorAction SilentlyContinue }
$env:AIEFF_HOME = Join-Path $DemoRoot 'aieff-home'
$env:AIEFF_STATE_DIR = Join-Path $DemoRoot 'aieff-state'
$env:AIEFF_MACHINE_LOCK = Join-Path $DemoRoot 'machine-slot.lock'
$env:CLAUDE_CONFIG_DIR = Join-Path $DemoRoot 'client-claude'
$env:CODEX_HOME = Join-Path $DemoRoot 'client-codex'
New-Item -ItemType Directory -Force $env:AIEFF_HOME, $env:AIEFF_STATE_DIR | Out-Null
$SavedEncodings = [Console]::InputEncoding, [Console]::OutputEncoding
# UTF-8 without a byte order mark both ways. With its output redirected, Windows PowerShell 5.1 sets the input
# encoding to UTF-8 with a mark and writes that mark before the JSON a program reads on standard input.
try {
    [Console]::InputEncoding = New-Object Text.UTF8Encoding($false)
    [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
} catch {
    Write-Warning "could not set the console encoding to UTF-8: $_"
}

$Project = Join-Path $DemoRoot 'demo-repo'

function Stop-Demo {
    Set-Location $SavedLocation
    $added = @(Get-ChildItem env: | Where-Object { -not $SavedEnv.ContainsKey($_.Name) } | ForEach-Object { $_.Name })
    foreach ($name in $added) { Remove-Item "env:$name" -ErrorAction SilentlyContinue }
    foreach ($name in $SavedEnv.Keys) { Set-Item "env:$name" $SavedEnv[$name] }
    try { [Console]::InputEncoding, [Console]::OutputEncoding = $SavedEncodings } catch { }
}

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host "=== $Text"
}

function Use-Agent([string]$Session) {
    # Claude Code sets CLAUDE_CODE_SESSION_ID for every command an agent runs; AIEFFICIENCY records it as the author.
    $env:CLAUDE_CODE_SESSION_ID = $Session
    Write-Host "--- now acting as agent session '$Session'"
}

function aieff {
    # The CLI straight from this checkout. Prints the command first, like a terminal transcript.
    Write-Host "> aieff $($args -join ' ')"
    & $Python -I -B $AieffPy @args
}

function Invoke-Git {
    # Fixed author and dates: the demo commits get the same hashes on every run.
    $env:GIT_AUTHOR_DATE = '2026-01-01T12:00:00Z'
    $env:GIT_COMMITTER_DATE = '2026-01-01T12:00:00Z'
    & git -C $Project -c user.name=demo -c user.email=demo@example.invalid -c core.autocrlf=false @args | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "git $($args -join ' ') failed" }
}

function New-DemoRepo([string]$Config = '', [int]$StepSeconds = 5, [int]$SlowSeconds = 5) {
    # A fresh Git repository with the demo project and its .aiefficiency.toml, committed once.
    Copy-Item -Recurse $DemoTemplate $Project
    Set-DemoTiming $StepSeconds $SlowSeconds
    Set-Content -Path (Join-Path $Project '.gitignore') -Value "reports/`n__pycache__/" -NoNewline
    # The demo's own test runner is not a runner AIEFFICIENCY knows (pytest, unittest, cargo, npm ...), so the
    # project declares its inputs: the project files, no extra files, no environment variables.
    # Without this declaration its receipts are recorded but never reused ("result validity unknown").
    $declaration = "# The demo's own test runner: its inputs are the project files only (docs/configuration.md).`n" +
                   "[[checks.inputs]]`nargv = ['$Python', 'run_tests.py']`nfiles = []`nenv = []`n"
    [IO.File]::WriteAllText((Join-Path $Project '.aiefficiency.toml'), $(if ($Config) { "$Config`n`n" } else { '' }) + $declaration)
    Invoke-Git init -q -b main
    Invoke-Git add -A
    Invoke-Git commit -q -m 'demo project'
    Set-Location $Project
    Write-Host "demo repository: $Project"
}

function Set-DemoTiming([int]$StepSeconds, [int]$SlowSeconds) {
    $text = "`"`"`"DEMO DATA. How long the demo tests sleep, so a run takes a predictable time. The examples edit these values.`"`"`"`n`n" +
            "STEP_SECONDS = $StepSeconds  # each of the three unit tests`nSLOW_SECONDS = $SlowSeconds  # the one `"integration`" test`n"
    [IO.File]::WriteAllText((Join-Path $Project 'tests\timing.py'), $text)
}

function Invoke-Hook([string]$EventName, [Collections.IDictionary]$Payload) {
    # Runs the hook the way Claude Code does: the JSON payload on standard input, the hook's JSON reply on standard
    # output (nothing when it has nothing to say). Installed hooks run runtime\aieff_hook.py; this is the same code.
    $json = $Payload | ConvertTo-Json -Compress -Depth 5
    Write-Host "> hook --client claude --event $EventName  (stdin: $json)"
    # The JSON goes to standard input as UTF-8 bytes without a byte order mark: the hook rejects a mark as invalid
    # JSON and, like any hook that cannot read its input, stays silent.
    $utf8 = New-Object Text.UTF8Encoding($false)
    $psi = New-Object Diagnostics.ProcessStartInfo
    $psi.FileName = (Get-Command $Python -CommandType Application | Select-Object -First 1).Source
    $psi.Arguments = "-I -B `"$AieffPy`" hook --client claude --event $EventName"
    $psi.UseShellExecute = $false
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.StandardOutputEncoding = $utf8
    $process = [Diagnostics.Process]::Start($psi)
    $bytes = $utf8.GetBytes($json)
    $process.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
    $process.StandardInput.Close()
    $out = $process.StandardOutput.ReadToEnd()
    $process.WaitForExit()
    return $out.Trim()
}

function Get-HookContext([string]$Reply) {
    # The text the client adds to the agent's context: hookSpecificOutput.additionalContext ('' when there is none).
    if (-not $Reply) { return '' }
    $out = ($Reply | ConvertFrom-Json).PSObject.Properties['hookSpecificOutput']
    if (-not $out) { return '' }
    $context = $out.Value.PSObject.Properties['additionalContext']
    if ($context) { return [string]$context.Value }
    return ''
}

function Show-HookContext([string]$Reply) {
    if (-not $Reply) { Write-Host '(the hook printed nothing: no message for the agent)'; return }
    $text = Get-HookContext $Reply
    if ($text) { Write-Host $text } else { Write-Host $Reply }
}
