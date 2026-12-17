param([switch]$Register)

$ErrorActionPreference = 'Stop'
$paperRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
$taskName = 'DCXR Paper Library Automatic Index'
$uvPath = Join-Path $env:USERPROFILE '.local\bin\uv.exe'
$python = & $uvPath python find --no-project 3.12
if ($LASTEXITCODE -ne 0 -or -not $python) { throw 'The Python 3.12 runtime could not be found.' }
$pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonw -PathType Leaf)) { throw "Windowless Python was not found at $pythonw." }
$launcher = Join-Path $PSScriptRoot 'auto-index.pyw'
$arguments = '"{0}"' -f $launcher

if ($Register) {
    $windowsPowerShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $legacyArguments = '-NoProfile -NonInteractive -WindowStyle Hidden -File "{0}"' -f $PSCommandPath
    $action = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $paperRoot
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddHours(12) -RepetitionInterval (New-TimeSpan -Hours 12)
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 2) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    if ($existing) {
        $previous = @($existing.Actions)
        $owned = $previous.Count -eq 1 -and (
            ($previous[0].Execute -eq $windowsPowerShell -and $previous[0].Arguments -eq $legacyArguments) -or
            ($previous[0].Execute -eq $pythonw -and $previous[0].Arguments -eq $arguments)
        )
        if (-not $owned) { throw "A different scheduled task already uses the name $taskName." }
    }
    $definition = @{
        TaskName = $taskName; Action = $action; Trigger = $trigger; Principal = $principal; Settings = $settings
        Description = 'Index stable new or changed DCXR paper PDFs every 12 hours in the background while signed in.'
        Force = $true
    }
    Register-ScheduledTask @definition | Out-Null
    Start-ScheduledTask -TaskName $taskName
    Write-Output "Enabled $taskName."
    return
}

$process = Start-Process -FilePath $pythonw -ArgumentList $arguments -WorkingDirectory $paperRoot -WindowStyle Hidden -Wait -PassThru
exit $process.ExitCode
