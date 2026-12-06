# Example 05: the full check suddenly takes much longer than usual. The speed report names the slowdown against
# the median of the earlier passing runs.
# Usage: .\run.ps1 [-WorkDir <folder>] [-Python <python 3.11+>]    Takes about 1 minute.
param(
    [string]$WorkDir = (Join-Path ([IO.Path]::GetTempPath()) 'aieff-examples'),
    [string]$Python = 'python'
)
$Example = '05-check-got-slower'
. (Join-Path $PSScriptRoot '..\demo-common.ps1')

function Invoke-FullCheck([string]$Title) {
    Write-Step $Title
    $out = aieff run '--' $Python run_tests.py
    $out | Select-String -Pattern '^\[AIEFFICIENCY\] check #\d+: |^ran |^Ran ' | ForEach-Object { Write-Host $_.Line }
    return [regex]::Match(($out -join "`n"), 'check #(\d+): ').Groups[1].Value
}

try {
    Write-Step 'A demo repository: three 1-second unit tests and a 4-second integration test'
    # [checks] full declares the project's full check: its runs form the series a slowdown is measured against.
    # [speed] minutes: the speed report covers checks of at least this length (default 7 minutes); the demo uses
    # 15 seconds so it finishes in about a minute.
    New-DemoRepo -StepSeconds 1 -SlowSeconds 4 -Config "[checks]`nfull = '$Python run_tests.py'`n`n[speed]`nminutes = 0.25"
    Get-Content .aiefficiency.toml | Select-Object -First 5 | Write-Host
    Use-Agent 'lead-A'

    $null = Invoke-FullCheck 'Full check 1'
    Add-Content -Path calc.py -Value "`n`ndef square(x):`n    return x * x"
    Invoke-Git commit -q -am 'add square()'
    $null = Invoke-FullCheck 'Full check 2, after a commit'
    Add-Content -Path calc.py -Value "`n`ndef cube(x):`n    return x * x * x"
    Invoke-Git commit -q -am 'add cube()'
    $null = Invoke-FullCheck 'Full check 3, after a commit'

    Write-Step 'A commit makes the integration test sleep 16 seconds instead of 4'
    Set-DemoTiming 1 16
    Invoke-Git commit -q -am 'integration test: realistic data set'
    $slow = Invoke-FullCheck 'Full check 4'

    Write-Step "The speed report up to check #$slow"
    aieff report --speed --run $slow | Write-Host
}
finally {
    Stop-Demo
}
