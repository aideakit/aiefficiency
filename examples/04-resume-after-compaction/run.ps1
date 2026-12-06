# Example 04: an agent's context is compacted. The SessionStart hook (source "compact") gives it back the checks
# that still hold, and `aieff context --continuation` prints the pointers for a handoff.
# Usage: .\run.ps1 [-WorkDir <folder>] [-Python <python 3.11+>]    Takes about 30 seconds.
param(
    [string]$WorkDir = (Join-Path ([IO.Path]::GetTempPath()) 'aieff-examples'),
    [string]$Python = 'python'
)
$Example = '04-resume-after-compaction'
. (Join-Path $PSScriptRoot '..\demo-common.ps1')
try {
    Write-Step 'A demo repository whose test suite takes about 20 seconds, plus a 40-second load test'
    # The card lists a running check only when its inputs are known, so the load test is declared like the suite.
    New-DemoRepo -Config "[[checks.inputs]]`nargv = ['$Python', 'load_test.py', 'nightly', '40']`nfiles = []`nenv = []"

    Write-Step 'The agent starts the load test in the background, then runs the test suite'
    Use-Agent 'agent-A'
    $bg = aieff run --background '--' $Python load_test.py nightly 40
    $bg | Select-Object -First 1 | Write-Host
    $idLoad = [regex]::Match(($bg -join "`n"), 'check #(\d+) started').Groups[1].Value
    aieff run '--' $Python run_tests.py | Select-Object -First 7 | Write-Host

    Write-Step 'The context fills up and Claude Code compacts it: first the PreCompact hook ...'
    $payload = [ordered]@{ session_id = 'agent-A'; transcript_path = (Join-Path $DemoRoot 'transcript.jsonl'); cwd = $Project
                           hook_event_name = 'PreCompact'; trigger = 'auto'; custom_instructions = '' }
    Show-HookContext (Invoke-Hook 'compact' $payload)

    Write-Step '... then the SessionStart hook with source "compact": its text goes into the new context'
    $payload = [ordered]@{ session_id = 'agent-A'; transcript_path = (Join-Path $DemoRoot 'transcript.jsonl'); cwd = $Project
                           hook_event_name = 'SessionStart'; source = 'compact' }
    Show-HookContext (Invoke-Hook 'sessionstart' $payload)

    Write-Step 'For a handoff to another session: the revision and receipt pointers'
    aieff context --continuation | Write-Host

    Write-Step 'Let the background load test finish'
    aieff wait $idLoad --timeout 120 --lines 1 | Select-Object -First 1 | Write-Host
}
finally {
    Stop-Demo
}
