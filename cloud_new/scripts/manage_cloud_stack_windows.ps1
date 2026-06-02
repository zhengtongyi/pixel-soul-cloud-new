[CmdletBinding()]
param(
    [ValidateSet("start", "stop", "restart", "status", "verify")]
    [string]$Action = "status",
    [string]$WslDistro = "Ubuntu-24.04-PIXEL",
    [int]$GatewayPort = 8769,
    [string]$GatewayHost = "0.0.0.0",
    [int]$PiAgentPort = 8787,
    [string]$PiAgentProfile = "",
    [string]$PiAgentAssistantFile = "",
    [string]$PiAgentUserFile = "",
    [string]$PiAgentEnvFile = "",
    [string]$AgentConfig = "",
    [string]$RuntimeDir = "",
    [switch]$StartHermes,
    [switch]$SkipPiAgent,
    [switch]$SkipHermes,
    [switch]$SkipGateway,
    [switch]$Full
)

$ErrorActionPreference = "Stop"

$ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$ScriptDir = (Resolve-Path $ScriptDir).Path
$ProjectRoot = (Resolve-Path (Join-Path $ScriptDir "..\..")).Path
if (-not $RuntimeDir) {
    $RuntimeDir = Join-Path $ProjectRoot "deploy\local\logs"
}

function Convert-ToWslPath([string]$Path) {
    $drive = $Path.Substring(0, 1).ToLowerInvariant()
    $rest = $Path.Substring(2).Replace("\", "/")
    return "/mnt/$drive$rest"
}

function Get-WslState([string]$Distro) {
    $text = (& wsl.exe -l -v 2>$null) -join "`n"
    $text = $text -replace "`0", ""
    foreach ($line in ($text -split "`n")) {
        $clean = $line.Trim().TrimStart("*").Trim()
        if ($clean -match "^$([regex]::Escape($Distro))\s+(\S+)") {
            return $Matches[1]
        }
    }
    return "Unknown"
}

function Invoke-WslServiceScript([string]$ScriptName) {
    $wslProjectRoot = Convert-ToWslPath $ProjectRoot
    $wslScript = "$wslProjectRoot/cloud_new/scripts/$ScriptName"
    Write-Host "WSL[$WslDistro] $ScriptName"
    & wsl.exe -d $WslDistro -- bash -lc "cd '$wslProjectRoot' && bash '$wslScript'"
    if ($LASTEXITCODE -ne 0) {
        throw "WSL script failed: $ScriptName"
    }
}

function Start-Stack {
    Write-Host "Starting WSL distro: $WslDistro"
    & wsl.exe -d $WslDistro -- bash -lc "echo WSL_READY >/dev/null"
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to start WSL distro: $WslDistro"
    }

    Invoke-WslServiceScript "stop_funasr_api.sh"
    Invoke-WslServiceScript "start_qwen3_asr_api.sh"
    if ($StartHermes -and -not $SkipHermes) {
        Invoke-WslServiceScript "start_hermes_gateway.sh"
    }
    Invoke-WslServiceScript "start_gpt_sovits_api.sh"

    if (-not $SkipPiAgent) {
        Write-Host "pi-agent gateway start: port=$PiAgentPort"
        $piArgs = @("-ExecutionPolicy", "Bypass", "-File", (Join-Path $ScriptDir "start_pi_agent_gateway.ps1"), "-Port", "$PiAgentPort", "-RuntimeDir", $RuntimeDir)
        if ($PiAgentProfile) {
            $piArgs += @("-Profile", $PiAgentProfile)
        }
        if ($PiAgentAssistantFile) {
            $piArgs += @("-AssistantFile", $PiAgentAssistantFile)
        }
        if ($PiAgentUserFile) {
            $piArgs += @("-UserFile", $PiAgentUserFile)
        }
        if ($PiAgentEnvFile) {
            $piArgs += @("-EnvFile", $PiAgentEnvFile)
        }
        & powershell.exe @piArgs
        if ($LASTEXITCODE -ne 0) {
            throw "pi-agent gateway start failed."
        }
    }

    if (-not $SkipGateway) {
        $gatewayScript = Join-Path $ScriptDir "start_gateway_windows.ps1"
        $args = @("-ExecutionPolicy", "Bypass", "-File", $gatewayScript, "-Port", "$GatewayPort", "-HostName", $GatewayHost, "-RuntimeDir", $RuntimeDir)
        if ($AgentConfig) {
            $args += @("-AgentConfig", $AgentConfig)
        }
        Write-Host "Windows gateway start: port=$GatewayPort host=$GatewayHost"
        & powershell.exe @args
        if ($LASTEXITCODE -ne 0) {
            throw "Windows gateway start failed."
        }
    }
}

function Stop-Stack {
    Write-Host "Stopping Windows gateway on port $GatewayPort"
    & powershell.exe -ExecutionPolicy Bypass -File (Join-Path $ScriptDir "stop_gateway_windows.ps1") -Port $GatewayPort -RuntimeDir $RuntimeDir
    if ($LASTEXITCODE -ne 0) {
        throw "Windows gateway stop failed."
    }

    $state = Get-WslState $WslDistro
    if ($state -eq "Running") {
        Invoke-WslServiceScript "stop_gpt_sovits_api.sh"
        Invoke-WslServiceScript "stop_hermes_gateway.sh"
        Invoke-WslServiceScript "stop_funasr_api.sh"
        Invoke-WslServiceScript "stop_qwen3_asr_api.sh"
    } else {
        Write-Host "WSL distro is not running; skip WSL service stop. distro=$WslDistro state=$state"
    }
    if (-not $SkipPiAgent) {
        Write-Host "Stopping pi-agent gateway on port $PiAgentPort"
        & powershell.exe -ExecutionPolicy Bypass -File (Join-Path $ScriptDir "stop_pi_agent_gateway.ps1") -Port $PiAgentPort -RuntimeDir $RuntimeDir
        if ($LASTEXITCODE -ne 0) {
            throw "pi-agent gateway stop failed."
        }
    }
    Write-Host "Stopped services only. WSL distro is not shut down by this script."
}

function Show-WindowsPorts {
    $ports = @(8001, 8645, $PiAgentPort, 9880, $GatewayPort) | Select-Object -Unique
    $listeners = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
        Where-Object { $_.LocalPort -in $ports } |
        Select-Object LocalAddress, LocalPort, OwningProcess |
        Sort-Object LocalPort, LocalAddress)
    if ($listeners.Count -eq 0) {
        Write-Host "Windows visible listeners: none on ports $($ports -join ',')"
    } else {
        Write-Host "Windows visible listeners:"
        $listeners | Format-Table -AutoSize
    }
}

function Show-WslPorts {
    $state = Get-WslState $WslDistro
    Write-Host "WSL distro: $WslDistro state=$state"
    if ($state -ne "Running") {
        return
    }
    & wsl.exe -d $WslDistro -- bash -lc "ss -lntp | grep -E ':(8001|8645|9880)\b' || true"
}

function Show-Status {
    Show-WindowsPorts
    Show-WslPorts
    $pidFile = Join-Path $RuntimeDir "gateway_windows.pid"
    if (Test-Path $pidFile) {
        $pidText = Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1
        Write-Host "Windows gateway pid file: $pidFile pid=$pidText"
    } else {
        Write-Host "Windows gateway pid file: missing ($pidFile)"
    }
    $piPidFiles = @(Get-ChildItem -Path $RuntimeDir -Filter "pi_agent_gateway_*.pid" -ErrorAction SilentlyContinue)
    if ($piPidFiles.Count -gt 0) {
        foreach ($file in $piPidFiles) {
            $pidText = Get-Content $file.FullName -ErrorAction SilentlyContinue | Select-Object -First 1
            Write-Host "pi-agent gateway pid file: $($file.FullName) pid=$pidText"
        }
    } else {
        Write-Host "pi-agent gateway pid file: missing ($RuntimeDir\pi_agent_gateway_*.pid)"
    }
}

function Invoke-Verify {
    $timestamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $baseOut = Join-Path $ProjectRoot "cloud_new\tests\_artifacts\manual_stack_verify_$timestamp"
    $noise = Join-Path $ProjectRoot "cloud_new\tests\wav\audio_brownian_noise.wav"
    $uri = "ws://127.0.0.1:$GatewayPort"

    Write-Host "Verify handshake: $uri"
    & python -m cloud_new.tools.ai_session_auto_wav_suite --uri $uri --cases s1_handshake --out-dir $baseOut --tail-noise-wav $noise --recv-timeout-s 30
    if ($LASTEXITCODE -ne 0) {
        throw "Handshake verify failed."
    }

    if ($Full) {
        $fullOut = Join-Path $ProjectRoot "cloud_new\tests\_artifacts\manual_stack_verify_full_$timestamp"
        Write-Host "Verify full single turn: $uri"
        & python -m cloud_new.tools.ai_session_auto_wav_suite --uri $uri --cases s4_p0_single_turn --out-dir $fullOut --tail-noise-wav $noise --tail-noise-ms 3000 --recv-timeout-s 240
        if ($LASTEXITCODE -ne 0) {
            throw "Full single-turn verify failed."
        }
    }
}

Set-Location $ProjectRoot

switch ($Action) {
    "start" {
        Start-Stack
        Show-Status
    }
    "stop" {
        Stop-Stack
        Show-Status
    }
    "restart" {
        Stop-Stack
        Start-Stack
        Show-Status
    }
    "status" {
        Show-Status
    }
    "verify" {
        Show-Status
        Invoke-Verify
    }
}
