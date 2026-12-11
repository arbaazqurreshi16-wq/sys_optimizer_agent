#Requires -Version 5.1
<#
.SYNOPSIS
    Registers (or removes) the SysOptimizer 6-hour Scheduled Task.

.DESCRIPTION
    Install mode (default):
      Detects .venv\Scripts\python.exe and optimizer.py relative to the
      repository root (the parent of this script's folder) and registers a
      Windows Scheduled Task named LowEndLaptopOptimizer6Hr that runs the
      optimizer every 6 hours with --allow-restart, a 30-minute execution
      limit, and -MultipleInstances IgnoreNew (overlapping instances are
      ignored; the optimizer's own PID lock is a second safeguard).

    Uninstall mode:
      .\scripts\install_scheduler.ps1 -Uninstall
      Removes the task cleanly. If the task is not registered this is a
      no-op. The venv, logs and project files are left untouched.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\install_scheduler.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\install_scheduler.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [switch]$Uninstall,
    [string]$TaskName = 'LowEndLaptopOptimizer6Hr'
)

$ErrorActionPreference = 'Stop'

# --- Uninstall (checked first so removal works even if the venv is gone) ---
if ($Uninstall) {
    $existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -eq $existingTask) {
        Write-Host "Scheduled task '$TaskName' is not registered; nothing to remove."
        return
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed scheduled task '$TaskName'."
    return
}

# --- Detect project layout --------------------------------------------------
$ProjectRoot = $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($ProjectRoot)) {
    $ProjectRoot = (Get-Location).Path
}
else {
    # This script lives in <project>\scripts, so go up one level.
    $ProjectRoot = Split-Path -Parent $ProjectRoot
}
$ProjectRoot = [System.IO.Path]::GetFullPath($ProjectRoot)

$PythonExe   = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$OptimizerPy = Join-Path $ProjectRoot 'optimizer.py'
$ConfigPath  = Join-Path $ProjectRoot 'config.json'

if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    throw "Python executable not found: $PythonExe`nCreate the virtual environment first:`n  py -m venv .venv`n  .\.venv\Scripts\python.exe -m pip install -r requirements.txt"
}
if (-not (Test-Path -LiteralPath $OptimizerPy -PathType Leaf)) {
    throw "Optimizer entry point not found: $OptimizerPy"
}
if (-not (Test-Path -LiteralPath $ConfigPath -PathType Leaf)) {
    Write-Warning "Config not found at $ConfigPath; the optimizer will fall back to its built-in defaults."
}

# --- Scheduled task definition ----------------------------------------------
# WorkingDirectory is the project root so the relative logs\ directory and
# config.json resolve consistently no matter where Task Scheduler starts it.
$Argument = "--allow-restart --config `"$ConfigPath`""
$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument $Argument -WorkingDirectory $ProjectRoot

# Every 6 hours, starting shortly after registration, for ~10 years
# (longer durations such as [TimeSpan]::MaxValue are rejected by Task
# Scheduler XML validation; re-run this installer to renew).
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Hours 6) `
    -RepetitionDuration (New-TimeSpan -Days 3650)

# 30-minute hard limit; IgnoreNew so a still-running instance is not doubled.
$Settings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
    -MultipleInstances IgnoreNew `
    -StartWhenAvailable

# Run as the current interactive user (least privilege); the optimizer's
# reboot gate still requires --allow-restart plus the uptime/RAM thresholds.
$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$Principal = New-ScheduledTaskPrincipal -UserId $CurrentUser -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Principal $Principal `
    -Description 'SysOptimizer: deterministic 6-hour low-end laptop optimizer (stdlib + psutil only; --allow-restart still gated by uptime >= 72h and free RAM < 15%).' `
    -Force -ErrorAction Stop | Out-Null

$registered = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
if ($null -eq $registered) {
    throw "Scheduled task '$TaskName' registration did not take effect."
}
$info = $registered | Get-ScheduledTaskInfo

Write-Host "Registered scheduled task '$TaskName':"
Write-Host "  Command     : `"$PythonExe`" $Argument"
Write-Host "  Working dir : $ProjectRoot"
Write-Host "  Trigger     : every 6 hours (first run $($info.NextRunTime))"
Write-Host "  Limits      : ExecutionTimeLimit 30 minutes, MultipleInstances IgnoreNew"
Write-Host "Run it now with : Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "Remove it with  : .\scripts\install_scheduler.ps1 -Uninstall"
