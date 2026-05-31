[CmdletBinding()]
param(
    [int]$Port = 8787,
    [string]$GatewayRoot = "",
    [string]$Profile = "",
    [string]$AssistantFile = "",
    [string]$UserFile = "",
    [string]$EnvFile = "",
    [string]$RuntimeDir = "",
    [switch]$NoPortFallback
)

$ErrorActionPreference = "Stop"

$ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$ScriptDir = (Resolve-Path $ScriptDir).Path
$ProjectRoot = (Resolve-Path (Join-Path $ScriptDir "..\..")).Path
$WorktreesRoot = Split-Path -Parent $ProjectRoot
if (-not $GatewayRoot) {
    $GatewayRoot = Join-Path $WorktreesRoot "pixel-soul-pi-agent-gateway"
}
$GatewayRoot = (Resolve-Path $GatewayRoot).Path
if (-not $Profile) {
    $Profile = Join-Path $ProjectRoot "cloud_new\scripts\pi_agent_profiles\liangzi"
}
$Profile = (Resolve-Path $Profile).Path
if (-not $RuntimeDir) {
    $RuntimeDir = Join-Path $ProjectRoot "deploy\local\logs"
}
$RuntimeDir = (New-Item -ItemType Directory -Force -Path $RuntimeDir).FullName
if (-not $EnvFile) {
    $EnvFile = Join-Path $ProjectRoot "deploy\local\config\pi_agent_gateway.env"
}
if ($EnvFile -and (Test-Path $EnvFile)) {
    $EnvFile = (Resolve-Path $EnvFile).Path
}
if (-not $AssistantFile) {
    $localAssistantFile = Join-Path $ProjectRoot "deploy\local\config\pi_agent_assistant.md"
    if (Test-Path $localAssistantFile) {
        $AssistantFile = $localAssistantFile
    }
}
if ($AssistantFile) {
    $AssistantFile = (Resolve-Path $AssistantFile).Path
}
if ($UserFile) {
    $UserFile = (Resolve-Path $UserFile).Path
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
        if (-not $name -or [Environment]::GetEnvironmentVariable($name, "Process")) {
            continue
        }
        $value = $value.Trim()
        if (($value.StartsWith('"') -and $value.EndsWith('"')) -or ($value.StartsWith("'") -and $value.EndsWith("'"))) {
            $value = $value.Substring(1, $value.Length - 2)
        }
        [Environment]::SetEnvironmentVariable($name, $value, "Process")
    }
}

function ConvertTo-DotEnvLine([string]$Name, [string]$Value) {
    if ($Value -match "[`r`n]") {
        throw "Environment value for $Name must be single-line."
    }
    if ($Value.Contains('"')) {
        throw "Environment value for $Name must not contain double quotes."
    }
    return "$Name=`"$Value`""
}

function Get-DotEnvPairs([string]$Path) {
    $pairs = [ordered]@{}
    if (-not $Path -or -not (Test-Path $Path)) {
        return $pairs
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
        $value = $value.Trim()
        if (($value.StartsWith('"') -and $value.EndsWith('"')) -or ($value.StartsWith("'") -and $value.EndsWith("'"))) {
            $value = $value.Substring(1, $value.Length - 2)
        }
        $pairs[$name] = $value
    }
    return $pairs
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

function Get-PortOwners([int]$PortNumber) {
    @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
        Where-Object { $_.LocalPort -eq $PortNumber } |
        Select-Object -ExpandProperty OwningProcess -Unique)
}

function Is-PiGatewayProcess([int]$ProcessId) {
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
    if ($null -eq $proc) {
        return $false
    }
    $cmdline = [string]$proc.CommandLine
    return $cmdline -match "pi_agent_gateway\.server"
}

function Stop-ManagedPiGateway([string]$PidFile) {
    if (-not (Test-Path $PidFile)) {
        return
    }
    $pidText = Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pidText) {
        $proc = Get-Process -Id ([int]$pidText) -ErrorAction SilentlyContinue
        if ($proc) {
            Write-Host "Stopping stale pi-agent gateway pid=$pidText"
            Stop-Process -Id ([int]$pidText) -Force
        }
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}

function Find-FreePort([int]$StartPort) {
    for ($candidate = $StartPort; $candidate -le 65535; $candidate++) {
        if ((Get-PortOwners $candidate).Count -eq 0) {
            return $candidate
        }
    }
    throw "No free TCP port found from $StartPort."
}

function Copy-ProfileDirectoryIfPresent([string]$SourceProfile, [string]$TargetProfile, [string]$Name) {
    $sourcePath = Join-Path $SourceProfile $Name
    if (-not (Test-Path $sourcePath)) {
        return
    }
    Copy-Item -Recurse -Force -LiteralPath $sourcePath -Destination $TargetProfile
}

function New-RuntimeProfile([string]$SourceProfile, [int]$PortNumber, [string]$PiBinaryPath, [string]$AssistantOverrideFile, [string]$UserOverrideFile, [string]$PiAgentEnvFile) {
    $target = Join-Path $RuntimeDir "pi_agent_profile_$PortNumber"
    New-Item -ItemType Directory -Force -Path $target | Out-Null
    $sourceAssistant = if ($AssistantOverrideFile) { $AssistantOverrideFile } else { Join-Path $SourceProfile "assistant.md" }
    Copy-Item -Force -LiteralPath $sourceAssistant -Destination (Join-Path $target "assistant.md")
    $sourceUser = if ($UserOverrideFile) { $UserOverrideFile } else { Join-Path $SourceProfile "user.md" }
    if (Test-Path $sourceUser) {
        Copy-Item -Force -LiteralPath $sourceUser -Destination (Join-Path $target "user.md")
    }
    Copy-ProfileDirectoryIfPresent $SourceProfile $target "skills"
    Copy-ProfileDirectoryIfPresent $SourceProfile $target "extensions"
    $payload = Get-Content (Join-Path $SourceProfile "profile.json") -Encoding utf8 | ConvertFrom-Json
    $payload.port = $PortNumber
    if ($payload.pi -and $PiBinaryPath) {
        $payload.pi.binary = $PiBinaryPath
    }
    if ($payload.logs) {
        $payload.logs.path = (Join-Path $RuntimeDir "pi_agent_profile_$PortNumber`_logs")
    }
    $profileJsonPath = Join-Path $target "profile.json"
    $utf8NoBom = [System.Text.UTF8Encoding]::new($false)
    [System.IO.File]::WriteAllText($profileJsonPath, ($payload | ConvertTo-Json -Depth 16), $utf8NoBom)
    $envPairs = Get-DotEnvPairs $PiAgentEnvFile
    if ($envPairs.Contains("PI_AGENT_DEEPSEEK_API_KEY")) {
        $envPairs["DEEPSEEK_API_KEY"] = [string]$envPairs["PI_AGENT_DEEPSEEK_API_KEY"]
    }
    if ($env:DEEPSEEK_API_KEY) {
        $envPairs["DEEPSEEK_API_KEY"] = $env:DEEPSEEK_API_KEY
    }
    if ($envPairs.Count -gt 0) {
        $envLines = @()
        foreach ($key in $envPairs.Keys) {
            if ($key -eq "PI_AGENT_DEEPSEEK_API_KEY") {
                continue
            }
            $envLines += ConvertTo-DotEnvLine $key ([string]$envPairs[$key])
        }
        [System.IO.File]::WriteAllLines((Join-Path $target ".env"), $envLines, $utf8NoBom)
    }
    return $target
}

Import-DotEnvDefaults $EnvFile
if ($env:PI_AGENT_DEEPSEEK_API_KEY) {
    $env:DEEPSEEK_API_KEY = $env:PI_AGENT_DEEPSEEK_API_KEY
}
if (-not $env:DEEPSEEK_API_KEY) {
    throw "PI_AGENT_DEEPSEEK_API_KEY or DEEPSEEK_API_KEY is required for pi-agent gateway. Set it in the process environment or a local .env that is not committed."
}

$nodeBin = Join-Path $GatewayRoot "node_modules\.bin"
if (Test-Path $nodeBin) {
    $env:PI_AGENT_BIN_DIR = $nodeBin
    $env:PATH = "$nodeBin;$env:PATH"
}
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$env:LANG = "C.UTF-8"
$env:LC_ALL = "C.UTF-8"
$piBinary = Join-Path $nodeBin "pi.cmd"
if (-not (Test-Path $piBinary)) {
    throw "pi.cmd was not found. Run npm install in $GatewayRoot first."
}

$PidFile = Join-Path $RuntimeDir "pi_agent_gateway_$Port.pid"
Stop-ManagedPiGateway $PidFile

$actualPort = $Port
$owners = @(Get-PortOwners $actualPort)
if ($owners.Count -gt 0) {
    $allManaged = $true
    foreach ($owner in $owners) {
        if (-not (Is-PiGatewayProcess ([int]$owner))) {
            $allManaged = $false
            break
        }
    }
    if ($allManaged) {
        foreach ($owner in $owners) {
            Write-Host "Stopping pi-agent gateway port owner pid=$owner port=$actualPort"
            Stop-Process -Id ([int]$owner) -Force
        }
        Start-Sleep -Milliseconds 300
    } elseif ($NoPortFallback) {
        throw "Port $actualPort is occupied by a non pi-agent process."
    } else {
        $actualPort = Find-FreePort ($Port + 1)
        Write-Host "Port $Port is occupied; using fallback port $actualPort"
    }
}

$effectiveProfile = New-RuntimeProfile $Profile $actualPort $piBinary $AssistantFile $UserFile $EnvFile
$runtimeUserFile = Join-Path $effectiveProfile "user.md"
$serverArgs = @("-m", "pi_agent_gateway.server", "--profile", $effectiveProfile)
if (Test-Path $runtimeUserFile) {
    $serverArgs += @("--user-file", $runtimeUserFile)
}

$OutLog = Join-Path $RuntimeDir "pi_agent_gateway_$actualPort.out.log"
$ErrLog = Join-Path $RuntimeDir "pi_agent_gateway_$actualPort.err.log"
$ActualPidFile = Join-Path $RuntimeDir "pi_agent_gateway_$actualPort.pid"
$InfoFile = Join-Path $RuntimeDir "pi_agent_gateway_$actualPort.json"
$env:PYTHONPATH = $GatewayRoot
$python = Get-PythonCommand
$proc = Start-Process `
    -FilePath $python `
    -ArgumentList $serverArgs `
    -WorkingDirectory $GatewayRoot `
    -WindowStyle Hidden `
    -RedirectStandardOutput $OutLog `
    -RedirectStandardError $ErrLog `
    -PassThru

Set-Content -Encoding ASCII -Path $ActualPidFile -Value $proc.Id

$deadline = (Get-Date).AddSeconds(30)
while ((Get-Date) -lt $deadline) {
    if ($proc.HasExited) {
        Get-Content $OutLog, $ErrLog -ErrorAction SilentlyContinue
        throw "pi-agent gateway exited during startup."
    }
    if (Test-TcpPort "127.0.0.1" $actualPort 1000) {
        $info = @{
            pid = $proc.Id
            host = "127.0.0.1"
            port = $actualPort
            base_url = "http://127.0.0.1:$actualPort"
            chat_completions_url = "http://127.0.0.1:$actualPort/v1/chat/completions"
            gateway_root = $GatewayRoot
            profile = $effectiveProfile
            stdout_log = $OutLog
            stderr_log = $ErrLog
        }
        $info | ConvertTo-Json -Depth 4 | Set-Content -Encoding UTF8 -Path $InfoFile
        Write-Host "pi-agent gateway ready: http://127.0.0.1:$actualPort pid=$($proc.Id)"
        Write-Host "Logs: $OutLog ; $ErrLog"
        Write-Host "Info: $InfoFile"
        exit 0
    }
    Start-Sleep -Milliseconds 500
}

Get-Content $OutLog, $ErrLog -ErrorAction SilentlyContinue
throw "pi-agent gateway did not become ready on port $actualPort."
