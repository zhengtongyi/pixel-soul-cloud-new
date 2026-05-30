[CmdletBinding()]
param(
    [int]$Port = 8769,
    [string]$RuntimeDir = ""
)

$ErrorActionPreference = "Stop"

$ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$ScriptDir = (Resolve-Path $ScriptDir).Path
$ProjectRoot = (Resolve-Path (Join-Path $ScriptDir "..\..")).Path
if (-not $RuntimeDir) {
    $RuntimeDir = Join-Path $ProjectRoot "deploy\local\logs"
}
$PidFile = Join-Path $RuntimeDir "gateway_windows.pid"

function Stop-Pid([int]$ProcessId, [string]$Reason) {
    $proc = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $proc) {
        return
    }
    Write-Host "Stopping $Reason pid=$ProcessId"
    Stop-Process -Id $ProcessId -Force
}

if (Test-Path $PidFile) {
    $pidText = Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pidText) {
        Stop-Pid ([int]$pidText) "Windows gateway"
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}

$owners = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalPort -eq $Port } |
    Select-Object -ExpandProperty OwningProcess -Unique)
foreach ($owner in $owners) {
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $owner" -ErrorAction SilentlyContinue
    if ($null -eq $proc) {
        continue
    }
    $cmdline = [string]$proc.CommandLine
    if ($cmdline -match "cloud_new\.app\.server" -or $cmdline -match "pixel_soul_lan_relay_.*$Port") {
        Stop-Pid $owner "port $Port owner"
    }
}

Write-Host "Windows gateway stopped for port $Port"
