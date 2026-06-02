[CmdletBinding()]
param(
    [int]$Port = 8769,
    [string]$HostName = "0.0.0.0",
    [string]$AgentConfig = "",
    [string]$RuntimeDir = ""
)

$ErrorActionPreference = "Stop"

$ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$ScriptDir = (Resolve-Path $ScriptDir).Path
$ProjectRoot = (Resolve-Path (Join-Path $ScriptDir "..\..")).Path
if (-not $RuntimeDir) {
    $RuntimeDir = Join-Path $ProjectRoot "deploy\local\logs"
}

$ConfigDir = Join-Path $ProjectRoot "deploy\local\config"
$EnvFile = Join-Path $ProjectRoot ".env"
$AsrConfig = Join-Path $ConfigDir "asr_client.config.json"
$DefaultAgentConfig = Join-Path $ConfigDir "agent_client.config.json"
if (-not $AgentConfig) {
    $AgentConfig = $DefaultAgentConfig
}
$TtsConfig = Join-Path $ConfigDir "tts_client.config.json"
$LlmConfig = Join-Path $ConfigDir "llm_client.config.json"
$PidFile = Join-Path $RuntimeDir "gateway_windows.pid"
$OutLog = Join-Path $RuntimeDir "gateway_windows.out.log"
$ErrLog = Join-Path $RuntimeDir "gateway_windows.err.log"

function Require-File([string]$Path, [string]$Name) {
    if (-not (Test-Path $Path)) {
        throw "$Name not found: $Path"
    }
}

function Get-PythonCommand {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }
    $cmd = Get-Command py -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }
    throw "Python was not found on Windows PATH."
}

function Stop-ProcessFromPidFile([string]$Path) {
    if (-not (Test-Path $Path)) {
        return
    }
    $pidText = Get-Content $Path -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pidText) {
        $process = Get-Process -Id ([int]$pidText) -ErrorAction SilentlyContinue
        if ($process) {
            Write-Host "Stopping stale Windows gateway pid=$pidText"
            Stop-Process -Id ([int]$pidText) -Force
        }
    }
    Remove-Item $Path -Force -ErrorAction SilentlyContinue
}

function Stop-KnownPortOwner([int]$PortNumber) {
    $owners = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
        Where-Object { $_.LocalPort -eq $PortNumber } |
        Select-Object -ExpandProperty OwningProcess -Unique)
    foreach ($owner in $owners) {
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $owner" -ErrorAction SilentlyContinue
        if ($null -eq $proc) {
            continue
        }
        $cmdline = [string]$proc.CommandLine
        if ($cmdline -match "cloud_new\.app\.server" -or $cmdline -match "pixel_soul_lan_relay_.*$PortNumber") {
            Write-Host "Stopping port owner pid=$owner port=$PortNumber"
            Stop-Process -Id $owner -Force
        } else {
            throw "Port $PortNumber is occupied by pid=$owner and does not look like gateway/relay: $cmdline"
        }
    }
}

function Test-TcpPort([string]$TargetHost, [int]$PortNumber, [int]$TimeoutMs = 1000) {
    $client = [System.Net.Sockets.TcpClient]::new()
    try {
        $async = $client.BeginConnect($TargetHost, $PortNumber, $null, $null)
        if (-not $async.AsyncWaitHandle.WaitOne($TimeoutMs)) {
            return $false
        }
        $client.EndConnect($async)
        return $true
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Import-DotEnvDefaults([string]$Path) {
    if (-not (Test-Path $Path)) {
        return
    }
    foreach ($line in Get-Content $Path) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#") -or -not $trimmed.Contains("=")) {
            continue
        }
        $name, $value = $trimmed.Split("=", 2)
        $name = $name.Trim()
        if (-not $name) {
            continue
        }
        if ([Environment]::GetEnvironmentVariable($name, "Process")) {
            continue
        }
        $value = $value.Trim()
        if (($value.StartsWith('"') -and $value.EndsWith('"')) -or ($value.StartsWith("'") -and $value.EndsWith("'"))) {
            $value = $value.Substring(1, $value.Length - 2)
        }
        [Environment]::SetEnvironmentVariable($name, $value, "Process")
    }
}

Import-DotEnvDefaults $EnvFile
Require-File $AsrConfig "ASR config"
Require-File $AgentConfig "Agent config"
Require-File $TtsConfig "TTS config"
New-Item -ItemType Directory -Force -Path $RuntimeDir | Out-Null

Stop-ProcessFromPidFile $PidFile
Stop-KnownPortOwner $Port

$env:PYTHONPATH = $ProjectRoot
$env:PIXEL_SOUL_ASR_CONFIG = $AsrConfig
$env:PIXEL_SOUL_AGENT_CONFIG = $AgentConfig
$env:PIXEL_SOUL_TTS_CONFIG = $TtsConfig
if (Test-Path $LlmConfig) {
    $env:PIXEL_SOUL_LLM_CONFIG = $LlmConfig
} elseif (Test-Path (Join-Path $ProjectRoot "cloud_new\clients\llm_client\llm_client.config.example.json")) {
    $env:PIXEL_SOUL_LLM_CONFIG = Join-Path $ProjectRoot "cloud_new\clients\llm_client\llm_client.config.example.json"
} else {
    Remove-Item Env:PIXEL_SOUL_LLM_CONFIG -ErrorAction SilentlyContinue
}
$env:CLOUD_NEW_HOST = $HostName
$env:CLOUD_NEW_PORT = [string]$Port

$python = Get-PythonCommand
$proc = Start-Process `
    -FilePath $python `
    -ArgumentList @("-m", "cloud_new.app.server") `
    -WorkingDirectory $ProjectRoot `
    -WindowStyle Hidden `
    -RedirectStandardOutput $OutLog `
    -RedirectStandardError $ErrLog `
    -PassThru

Set-Content -Encoding ASCII -Path $PidFile -Value $proc.Id

$deadline = (Get-Date).AddSeconds(60)
while ((Get-Date) -lt $deadline) {
    if ($proc.HasExited) {
        Get-Content $OutLog, $ErrLog -ErrorAction SilentlyContinue
        throw "Windows gateway exited during startup."
    }
    if (Test-TcpPort "127.0.0.1" $Port 1000) {
        Write-Host "Windows gateway ready: ws://$HostName`:$Port pid=$($proc.Id)"
        Write-Host "Logs: $OutLog ; $ErrLog"
        exit 0
    }
    Start-Sleep -Milliseconds 500
}

Get-Content $OutLog, $ErrLog -ErrorAction SilentlyContinue
throw "Windows gateway did not become ready on port $Port."
