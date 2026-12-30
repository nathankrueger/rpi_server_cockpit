# Make a program the dashboard can start and stop: a Windows scheduled task with
# no trigger, so it never starts by itself. (A program started from an SSH session
# dies with the session; the task scheduler owns this one.)
#
#   powershell -ExecutionPolicy Bypass -File new-task.ps1 -Name comfyui `
#     -Program E:\ComfyUI_windows_portable\python_embeded\python.exe `
#     -Arguments "-s ComfyUI\main.py --listen 0.0.0.0" -Folder E:\ComfyUI_windows_portable
#
# Then name it in config/remote_machine_config.local.json: {"kind": "windows-task", "name": "comfyui", ...}
# Undo: Unregister-ScheduledTask comfyui
param([Parameter(Mandatory)][string]$Name, [Parameter(Mandatory)][string]$Program, [string]$Arguments = "",
      [Parameter(Mandatory)][string]$Folder, [switch]$Replace)
$ErrorActionPreference = "Stop"
foreach ($p in $Program, $Folder) { if (-not (Test-Path -LiteralPath $p)) { throw "missing: $p" } }
if (-not $Replace -and (Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue)) { throw "There already is a task named $Name (-Replace to replace it)" }

$action = @{ Execute = $Program; WorkingDirectory = $Folder }
if ($Arguments) { $action.Argument = $Arguments }
# S4U: no window, whether or not anyone is logged in, and no password stored.
# (The account from the token: over SSH $env:USERDOMAIN can be something else.)
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType S4U
# Without a zero time limit Windows ends it after three days.
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $Name -Action (New-ScheduledTaskAction @action) -Principal $principal -Settings $settings -Force:$Replace |
    Select-Object TaskName, State | Format-Table -AutoSize
