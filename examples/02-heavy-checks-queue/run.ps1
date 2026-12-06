# Example 02: several agents start heavy checks at once. One holds the machine slot, the others queue for it,
# and a short check runs on the side lane beside the long holder.
# Usage: .\run.ps1 [-WorkDir <folder>] [-Python <python 3.11+>]    Takes about 1.5 minutes.
param(
    [string]$WorkDir = (Join-Path ([IO.Path]::GetTempPath()) 'aieff-examples'),
    [string]$Python = 'python'
)
$Example = '02-heavy-checks-queue'
. (Join-Path $PSScriptRoot '..\demo-common.ps1')
try {
    Write-Step 'A demo repository with a stand-in load test (load_test.py <name> <seconds>)'
    # The side lane opens beside a holder that declares at least side_holder_min minutes (default 30).
    # The demo lowers it to 1 minute so the example stays short.
    New-DemoRepo -Config "[slot]`nside_holder_min = 1"
    Get-Content .aiefficiency.toml | Select-Object -First 2 | Write-Host

    Write-Step 'Agent A starts a 60-second load test and declares it expects about 1 minute'
    Use-Agent 'agent-A'
    $a = aieff run --background --heavy --expect 1 '--' $Python load_test.py checkout 60
    $a | Select-Object -First 1 | Write-Host
    $idA = [regex]::Match(($a -join "`n"), 'check #(\d+) started').Groups[1].Value
    Start-Sleep -Seconds 3

    Write-Step 'Agents B and C start their own heavy checks at the same time'
    Use-Agent 'agent-B'
    $b = aieff run --background --heavy '--' $Python load_test.py search 10
    $b | Select-Object -First 1 | Write-Host
    $idB = [regex]::Match(($b -join "`n"), 'check #(\d+) started').Groups[1].Value
    Use-Agent 'agent-C'
    $c = aieff run --background --heavy '--' $Python load_test.py reports 10
    $c | Select-Object -First 1 | Write-Host
    $idC = [regex]::Match(($c -join "`n"), 'check #(\d+) started').Groups[1].Value
    Start-Sleep -Seconds 4

    Write-Step 'Who holds the machine slot and who waits'
    aieff slot | Write-Host

    Write-Step 'B''s receipt reads QUEUED while it waits'
    aieff result $idB --lines 0 | Write-Host

    Write-Step 'Agent D runs a short heavy check it expects to take 30 seconds: it does not wait behind A, B and C'
    Use-Agent 'agent-D'
    aieff run --heavy --expect 0.5 '--' $Python load_test.py smoke 10 | Write-Host

    Write-Step 'Wait for A, B and C, then list the receipts'
    aieff wait $idA $idB $idC --timeout 240 --lines 1 | Write-Host
    aieff result --list | Write-Host
}
finally {
    Stop-Demo
}
