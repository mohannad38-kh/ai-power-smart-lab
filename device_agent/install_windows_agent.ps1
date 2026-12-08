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

$sourceDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
$installDirectory = Join-Path $env:ProgramData "AiPower"
New-Item -ItemType Directory -Path $installDirectory -Force | Out-Null

Copy-Item -LiteralPath (Join-Path $sourceDirectory "automation_common.py") `
    -Destination $installDirectory -Force
Copy-Item -LiteralPath (Join-Path $sourceDirectory "windows_agent.py") `
    -Destination $installDirectory -Force
$installedConfig = Join-Path $installDirectory "windows-agent.json"
Copy-Item -LiteralPath $ConfigPath -Destination $installedConfig -Force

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
