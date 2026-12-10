param([string]$PythonPath, [switch]$Start, [switch]$Remove)
# Scheduled task of the request gateway: per-user logon, restart after a crash.
# Register it from the production checkout (devtools/release.py init does this);
# a task of the same name that runs another file is never overwritten.
$ErrorActionPreference = 'Stop'
$taskName = 'Earnings Request Gateway'
$headless = Split-Path -Parent $PSScriptRoot
$launchPath = Join-Path $PSScriptRoot 'launch.py'
$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
$expectedArguments = '-X utf8 -B "' + $launchPath + '"'
if ($existing -and @($existing.Actions | Where-Object { $_.Arguments -ne $expectedArguments -or $_.WorkingDirectory -ne $headless }).Count) {
    throw 'A different task already uses this name; refusing to overwrite it.'
}
if ($Remove) {
    if ($existing) { Unregister-ScheduledTask -TaskName $taskName -Confirm:$false }
    Write-Output 'Autostart removed; a running gateway is not stopped.'
    exit
}
$pythonResolved = (Resolve-Path -LiteralPath $PythonPath).Path
$pythonWindowless = Join-Path (Split-Path -Parent $pythonResolved) 'pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonWindowless)) { throw 'pythonw.exe not found beside PythonPath' }
$account = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $pythonWindowless -Argument $expectedArguments -WorkingDirectory $headless
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $account
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$settings.Priority = 6
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description 'Request gateway 127.0.0.1:18890: per-user logon, restart after crash. Deployed by devtools/release.py.' -Force | Out-Null
if ($Start) { Start-ScheduledTask -TaskName $taskName }
Get-ScheduledTask -TaskName $taskName | Select-Object TaskName,State
