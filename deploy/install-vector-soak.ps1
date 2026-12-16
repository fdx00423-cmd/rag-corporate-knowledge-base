param([Parameter(Mandatory=$true)][string]$Config)
$ErrorActionPreference = 'Stop'
$taskRoot = Split-Path $PSScriptRoot -Parent
$taskPython = Join-Path $taskRoot '.venv/Scripts/python.exe'
$taskScript = Join-Path $taskRoot 'scripts/soak_service.py'
$taskConfig = (Resolve-Path -LiteralPath $Config).Path
$taskUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$taskArguments = '-X utf8 "' + $taskScript + '" --config "' + $taskConfig + '"'
$taskAction = New-ScheduledTaskAction -Execute $taskPython -Argument $taskArguments -WorkingDirectory $taskRoot
$taskTrigger = New-ScheduledTaskTrigger -AtLogOn -User $taskUser
$taskSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
$taskPrincipal = New-ScheduledTaskPrincipal -UserId $taskUser -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName 'KnowledgeVectorSoak' -Action $taskAction -Trigger $taskTrigger -Settings $taskSettings -Principal $taskPrincipal -Force | Out-Null
Start-ScheduledTask -TaskName 'KnowledgeVectorSoak'
Get-ScheduledTask -TaskName 'KnowledgeVectorSoak' | Select-Object TaskName,State
