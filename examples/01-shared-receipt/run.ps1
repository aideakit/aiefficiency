# Example 01: two agents want the same check. The second one gets the first one's receipt instead of a second run.
# Usage: .\run.ps1 [-WorkDir <folder>] [-Python <python 3.11+>]    Takes about 40 seconds.
param(
    [string]$WorkDir = (Join-Path ([IO.Path]::GetTempPath()) 'aieff-examples'),
    [string]$Python = 'python'
)
$Example = '01-shared-receipt'
. (Join-Path $PSScriptRoot '..\demo-common.ps1')
try {
    Write-Step 'A demo repository whose test suite takes about 20 seconds'
    New-DemoRepo -StepSeconds 5 -SlowSeconds 5

    Write-Step 'Agent A starts the suite in the background'
    Use-Agent 'agent-A'
    $started = aieff run --background '--' $Python run_tests.py
    $started | Write-Host
    $id = [regex]::Match(($started -join "`n"), 'check #(\d+) started').Groups[1].Value
    Start-Sleep -Seconds 3

    Write-Step 'Agent B asks for the same check while A''s run is still going'
    Use-Agent 'agent-B'
    aieff run '--' $Python run_tests.py | Write-Host

    Write-Step 'Agent C asks for the same check after it passed, on the same files'
    Use-Agent 'agent-C'
    aieff run '--' $Python run_tests.py | Write-Host

    Write-Step 'The receipt: outcome, author, and whether it still holds for the current files'
    aieff result $id --lines 3 | Write-Host

    Write-Step 'Receipts of the project: one run served three agents'
    aieff result --list | Write-Host
}
finally {
    Stop-Demo
}
