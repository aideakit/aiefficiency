# Example 06: a long check fails. AIEFFICIENCY asks the lead agent for a read-only advisor review and writes the
# advisor's task file; the lead records the advisor's answer and the speed report shows it.
# No model is called: the answer recorded here is a hand-written demo file (advisor-answer-demo.md).
# Usage: .\run.ps1 [-WorkDir <folder>] [-Python <python 3.11+>]    Takes about 40 seconds.
param(
    [string]$WorkDir = (Join-Path ([IO.Path]::GetTempPath()) 'aieff-examples'),
    [string]$Python = 'python'
)
$Example = '06-advisor-finds-a-loss'
. (Join-Path $PSScriptRoot '..\demo-common.ps1')
try {
    Write-Step 'A demo repository whose full check takes about 20 seconds'
    New-DemoRepo -Config "[checks]`nfull = '$Python run_tests.py'`n`n[speed]`nminutes = 0.25"
    Get-Content .aiefficiency.toml | Select-Object -First 5 | Write-Host
    # After a red check the job waits 300 s for an `aieff mark expected-red` before it asks for a review (an
    # intended red, such as a test written before its code, gets none). The demo shortens that wait to 5 s.
    $env:AIEFF_SPEED_RED_GRACE_S = '5'
    Write-Host 'AIEFF_SPEED_RED_GRACE_S = 5'

    Write-Step 'A commit breaks calc.add(), and the lead runs the full check'
    (Get-Content calc.py) -replace 'return a \+ b', 'return a - b' | Set-Content calc.py
    Invoke-Git commit -q -am 'refactor calc'
    Use-Agent 'lead-A'
    $command = "aieff run -- $Python run_tests.py"
    $out = aieff run '--' $Python run_tests.py
    $out | Select-String -Pattern '^\[AIEFFICIENCY\] check #\d+: |^ran |^FAILED' | ForEach-Object { Write-Host $_.Line }
    $id = [regex]::Match(($out -join "`n"), 'check #(\d+): ').Groups[1].Value

    Write-Step 'Claude Code runs the PostToolUseFailure hook for that command: it starts the speed job'
    $transcript = Join-Path $DemoRoot 'transcript.jsonl'
    $payload = [ordered]@{ session_id = 'lead-A'; transcript_path = $transcript; cwd = $Project
                           hook_event_name = 'PostToolUseFailure'; tool_name = 'Bash'; tool_use_id = 'call-1'
                           tool_input = @{ command = $command }; error = 'Exit code 1' }
    Show-HookContext (Invoke-Hook 'postfail' $payload)

    Write-Step 'The speed job runs in the background (it waits 5 s for an expected-red mark first)'
    $notices = Join-Path $env:AIEFF_STATE_DIR 'speed\notices'
    $deadline = (Get-Date).AddSeconds(90)
    while (-not (Test-Path (Join-Path $notices '*.json')) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 1 }
    if (-not (Test-Path (Join-Path $notices '*.json'))) { throw 'the speed job wrote no request within 90 s' }
    Write-Host 'the job wrote the advisor task file and a request notice for session lead-A'

    Write-Step 'The lead''s next shell command: its PostToolUse hook shows the request line'
    $payload = [ordered]@{ session_id = 'lead-A'; transcript_path = $transcript; cwd = $Project
                           hook_event_name = 'PostToolUse'; tool_name = 'Bash'; tool_use_id = 'call-2'
                           tool_input = @{ command = 'cat calc.py' }
                           tool_response = [ordered]@{ stdout = ((Get-Content calc.py -TotalCount 5) -join "`n"); stderr = ''; interrupted = $false } }
    $reply = Invoke-Hook 'post' $payload
    Show-HookContext $reply
    $request = Get-HookContext $reply
    if (-not $request) { throw 'the hook showed no advisor request' }
    $case = [regex]::Match($request, '--case ([0-9a-f]{16})').Groups[1].Value
    $task = [regex]::Match($request, 'the task in (.+?\.request\.md)').Groups[1].Value

    Write-Step 'The advisor''s task file (the lead gives it to a new read-only subagent as it is), first lines'
    Get-Content -Encoding UTF8 $task | Select-Object -First 12 | Write-Host
    Write-Host '...'

    Write-Step 'The lead records the advisor''s final message (here: a hand-written DEMO answer, no model call)'
    $answer = Join-Path $PSScriptRoot 'advisor-answer-demo.md'
    aieff advisor-record --case $case --file $answer --model hand-written-demo --effort none --tokens '0,0,0,0' --duration 0 | Write-Host

    Write-Step 'The speed report now carries the answer (Advisor section)'
    $lines = ((aieff report --speed --run 1) -join "`n") -split "`r?`n"
    $end = [Array]::IndexOf($lines, '## Check series')
    $lines[0..($end - 1)] | Write-Host
}
finally {
    Stop-Demo
}
