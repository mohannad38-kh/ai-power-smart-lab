[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$PythonPath,

    [Parameter(Mandatory = $true)]
    [string]$ConfigPath
)

$ErrorActionPreference = "Stop"

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principalCheck = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principalCheck.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this installer from an elevated PowerShell session."
}
if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
    throw "Python executable not found: $PythonPath"
}
if (-not (Test-Path -LiteralPath $ConfigPath -PathType Leaf)) {
    throw "Agent configuration not found: $ConfigPath"
}

$config = Get-Content -LiteralPath $ConfigPath -Raw | ConvertFrom-Json
if (-not $config.schedule_url.StartsWith("https://")) {
    throw "schedule_url must use HTTPS."
}
if (-not $config.lab_id) {
    throw "lab_id is required."
}
if ($config.api_base_url) {
    if (-not $config.api_base_url.StartsWith("https://")) {
        throw "api_base_url must use HTTPS."
    }
    if (-not $config.api_token -or -not $config.device_id) {
        throw "api_token and device_id are required when api_base_url is configured."
    }
    if ($config.api_token -cnotmatch '^[0-9a-f]{64}$') {
        throw "api_token must be a device-scoped 64-character hexadecimal token."
    }
}

$sourceDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
$installDirectory = Join-Path $env:ProgramData "AiPower"
New-Item -ItemType Directory -Path $installDirectory -Force | Out-Null

Copy-Item -LiteralPath (Join-Path $sourceDirectory "automation_common.py") `
    -Destination $installDirectory -Force
Copy-Item -LiteralPath (Join-Path $sourceDirectory "windows_agent.py") `
    -Destination $installDirectory -Force
$installedConfig = Join-Path $installDirectory "windows-agent.json"
Copy-Item -LiteralPath $ConfigPath -Destination $installedConfig -Force
$aclResult = & icacls.exe $installedConfig /inheritance:r /grant:r `
    "*S-1-5-18:(F)" "*S-1-5-32-544:(F)"
if ($LASTEXITCODE -ne 0) {
    throw "Could not restrict access to the installed agent configuration."
}

$python = (Resolve-Path -LiteralPath $PythonPath).Path
$agent = Join-Path $installDirectory "windows_agent.py"
$arguments = "`"$agent`" --config `"$installedConfig`""
$action = New-ScheduledTaskAction `
    -Execute $python `
    -Argument $arguments `
    -WorkingDirectory $installDirectory
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal `
    -UserId "SYSTEM" `
    -LogonType ServiceAccount `
    -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

Register-ScheduledTask `
    -TaskName "AiPower Windows Agent" `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Force | Out-Null
Start-ScheduledTask -TaskName "AiPower Windows Agent"

Write-Output "Installed AiPower Windows Agent as a SYSTEM scheduled task."
Write-Output "Review logs under $installDirectory before enabling power or update actions."
