[CmdletBinding()]
param(
    [int]$Port = 8787,
    [string]$RuntimeDir = ""
)

$ErrorActionPreference = "Stop"

$ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$ScriptDir = (Resolve-Path $ScriptDir).Path
$ProjectRoot = (Resolve-Path (Join-Path $ScriptDir "..\..")).Path
if (-not $RuntimeDir) {
    $RuntimeDir = Join-Path $ProjectRoot "deploy\local\logs"
}
if (Test-Path $RuntimeDir) {
    $RuntimeDir = (Resolve-Path $RuntimeDir).Path
}

function Stop-Pid([int]$ProcessId, [string]$Reason) {
    $proc = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $proc) {
        return
    }
    Write-Host "Stopping $Reason pid=$ProcessId"
    Stop-Process -Id $ProcessId -Force
}

function Is-PiGatewayProcess([int]$ProcessId) {
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
    if ($null -eq $proc) {
        return $false
    }
    $cmdline = [string]$proc.CommandLine
    return $cmdline -match "pi_agent_gateway\.server"
}

$pidFiles = @()
$specific = Join-Path $RuntimeDir "pi_agent_gateway_$Port.pid"
if (Test-Path $specific) {
    $pidFiles += $specific
}
$pidFiles = @($pidFiles | Select-Object -Unique)

foreach ($pidFile in $pidFiles) {
    $pidText = Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pidText) {
        Stop-Pid ([int]$pidText) "pi-agent gateway"
    }
    Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
}

$owners = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalPort -eq $Port } |
    Select-Object -ExpandProperty OwningProcess -Unique)
foreach ($owner in $owners) {
    if (Is-PiGatewayProcess ([int]$owner)) {
        Stop-Pid ([int]$owner) "port $Port pi-agent owner"
    }
}

Write-Host "pi-agent gateway stopped for port $Port"
