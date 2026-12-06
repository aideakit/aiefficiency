# Example 03: a file is edited while the check runs. The receipt names the file, says it does not describe one
# state, and nobody gets it as a reusable result.
# Usage: .\run.ps1 [-WorkDir <folder>] [-Python <python 3.11+>]    Takes about 50 seconds.
param(
    [string]$WorkDir = (Join-Path ([IO.Path]::GetTempPath()) 'aieff-examples'),
    [string]$Python = 'python'
)
$Example = '03-code-changed-during-check'
. (Join-Path $PSScriptRoot '..\demo-common.ps1')
try {
    Write-Step 'A demo repository whose test suite takes about 20 seconds'
    # While a check runs, aieff run compares the project snapshot every [watch] interval_seconds (default 30).
    # The demo polls every 5 seconds so the change is named while the 20-second suite still runs.
    New-DemoRepo -Config "[watch]`ninterval_seconds = 5"
    Get-Content .aiefficiency.toml | Select-Object -First 2 | Write-Host

    Write-Step 'Agent A starts the suite in the background'
    Use-Agent 'agent-A'
    $started = aieff run --background '--' $Python run_tests.py
    $started | Select-Object -First 1 | Write-Host
    $id = [regex]::Match(($started -join "`n"), 'check #(\d+) started').Groups[1].Value
    Start-Sleep -Seconds 6

    Write-Step 'Meanwhile agent B edits calc.py'
    Use-Agent 'agent-B'
    Add-Content -Path calc.py -Value "`n`ndef median(values):`n    ordered = sorted(values)`n    return ordered[len(ordered) // 2]"
    Write-Host 'calc.py: added a median() function'
    Start-Sleep -Seconds 6

    Write-Step 'While it still runs, the receipt already names the change'
    aieff result $id --lines 0 | Write-Host

    Write-Step 'Agent A waits for its check'
    Use-Agent 'agent-A'
    aieff wait $id --timeout 120 --lines 2 | Write-Host

    Write-Step 'Agent C asks for the same check: the receipt above is not reused, the suite runs again'
    Use-Agent 'agent-C'
    aieff run '--' $Python run_tests.py | Write-Host
}
finally {
    Stop-Demo
}
