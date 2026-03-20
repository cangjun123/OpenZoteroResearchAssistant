param(
    [ValidateSet("run", "start", "stop", "status", "tail-log")]
    [string]$Command = "status"
)

$ErrorActionPreference = "Stop"

$RepoRoot = $PSScriptRoot
$MainScript = Join-Path $RepoRoot "main.py"
$RuntimeStatusPath = Join-Path $RepoRoot "state\runtime_status.json"
$StateDbPath = Join-Path $RepoRoot "state\processing_state.json"
$LogPath = Join-Path $RepoRoot "logs\assistant.log"
$StartupOutPath = Join-Path $RepoRoot "logs\startup.out.log"
$StartupErrPath = Join-Path $RepoRoot "logs\startup.err.log"
$PreferredPythonPathFile = Join-Path $RepoRoot "state\preferred_python.txt"

function Get-JsonFile {
    param([string]$Path)

    if (-not (Test-Path $Path)) {
        return $null
    }

    $raw = Get-Content -Path $Path -Raw -Encoding UTF8
    if ([string]::IsNullOrWhiteSpace($raw)) {
        return $null
    }

    return $raw | ConvertFrom-Json
}

function Resolve-PythonCommand {
    if (Test-Path $PreferredPythonPathFile) {
        $savedPython = (Get-Content -Path $PreferredPythonPathFile -Raw -ErrorAction SilentlyContinue).Trim()
        if ($savedPython -and (Test-Path $savedPython)) {
            $pythonDir = Split-Path $savedPython -Parent
            $pythonw = Join-Path $pythonDir "pythonw.exe"
            $background = $savedPython
            if (Test-Path $pythonw) {
                $background = $pythonw
            }
            return [pscustomobject]@{
                Foreground = $savedPython
                Background = $background
                Prefix     = @()
            }
        }
    }

    foreach ($candidate in @(
        (Join-Path $RepoRoot ".venv\Scripts\python.exe"),
        (Join-Path $RepoRoot "venv\Scripts\python.exe")
    )) {
        if (Test-Path $candidate) {
            $pythonDir = Split-Path $candidate -Parent
            $pythonw = Join-Path $pythonDir "pythonw.exe"
            $background = $candidate
            if (Test-Path $pythonw) {
                $background = $pythonw
            }
            return [pscustomobject]@{
                Foreground = $candidate
                Background = $background
                Prefix     = @()
            }
        }
    }

    $python = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($python) {
        $pythonDir = Split-Path $python.Source -Parent
        $pythonw = Join-Path $pythonDir "pythonw.exe"
        $background = $python.Source
        if (Test-Path $pythonw) {
            $background = $pythonw
        }
        return [pscustomobject]@{
            Foreground = $python.Source
            Background = $background
            Prefix     = @()
        }
    }

    $launcher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($launcher) {
        return [pscustomobject]@{
            Foreground = $launcher.Source
            Background = $launcher.Source
            Prefix     = @("-3")
        }
    }

    throw "Python launcher not found. Install Python 3.10+ first."
}

function Save-PreferredPythonCommand {
    param([object]$PythonCommand)

    if ($null -eq $PythonCommand -or -not $PythonCommand.Foreground) {
        return
    }

    $parent = Split-Path $PreferredPythonPathFile -Parent
    New-Item -ItemType Directory -Path $parent -Force | Out-Null
    Set-Content -Path $PreferredPythonPathFile -Value $PythonCommand.Foreground -Encoding UTF8
}

function Get-RuntimeStatus {
    return Get-JsonFile -Path $RuntimeStatusPath
}

function Get-StateCounts {
    $counts = [ordered]@{
        analyzed   = 0
        processing = 0
        failed     = 0
        other      = 0
    }

    $state = Get-JsonFile -Path $StateDbPath
    if ($null -eq $state -or $null -eq $state.items) {
        return $counts
    }

    foreach ($entry in $state.items.PSObject.Properties) {
        $status = [string]$entry.Value.status
        if ($counts.Contains($status)) {
            $counts[$status] += 1
        }
        else {
            $counts["other"] += 1
        }
    }

    return $counts
}

function Test-AssistantProcess {
    param([object]$Status)

    if ($null -eq $Status -or $null -eq $Status.pid) {
        return $false
    }

    try {
        Get-Process -Id ([int]$Status.pid) -ErrorAction Stop | Out-Null
        return $true
    }
    catch {
        return $false
    }
}

function Start-Assistant {
    $status = Get-RuntimeStatus
    if (Test-AssistantProcess -Status $status) {
        Write-Output ("Assistant already running. PID: {0}" -f $status.pid)
        return
    }

    $python = Resolve-PythonCommand
    Save-PreferredPythonCommand -PythonCommand $python
    $args = @($python.Prefix + @($MainScript))
    $logsDir = Split-Path $LogPath -Parent
    New-Item -ItemType Directory -Path $logsDir -Force | Out-Null
    Remove-Item $StartupOutPath -ErrorAction SilentlyContinue
    Remove-Item $StartupErrPath -ErrorAction SilentlyContinue

    $process = Start-Process `
        -FilePath $python.Foreground `
        -ArgumentList $args `
        -WorkingDirectory $RepoRoot `
        -WindowStyle Hidden `
        -RedirectStandardOutput $StartupOutPath `
        -RedirectStandardError $StartupErrPath `
        -PassThru

    Start-Sleep -Seconds 2
    $process.Refresh()
    $status = Get-RuntimeStatus
    if ((-not $process.HasExited) -or (Test-AssistantProcess -Status $status)) {
        Write-Output "Assistant started in background."
        if ($null -ne $status -and $status.web.url) {
            Write-Output ("Dashboard: {0}" -f $status.web.url)
        }
        return
    }

    Write-Output ("Assistant failed to start. Exit code: {0}" -f $process.ExitCode)
    if (Test-Path $StartupErrPath) {
        $errLines = Get-Content -Path $StartupErrPath -Tail 20
        if ($errLines) {
            Write-Output "--- startup stderr ---"
            $errLines
        }
    }
    if (Test-Path $StartupOutPath) {
        $outLines = Get-Content -Path $StartupOutPath -Tail 20
        if ($outLines) {
            Write-Output "--- startup stdout ---"
            $outLines
        }
    }
    Write-Output 'Run "assistant.cmd run" to see the full foreground error.'
}

function Stop-Assistant {
    $status = Get-RuntimeStatus
    if (-not (Test-AssistantProcess -Status $status)) {
        Write-Output "Assistant is not running."
        return
    }

    Stop-Process -Id ([int]$status.pid)
    Write-Output ("Assistant stopped. PID: {0}" -f $status.pid)
}

function Show-Status {
    $status = Get-RuntimeStatus
    $counts = Get-StateCounts

    if ($null -eq $status) {
        Write-Output ("No runtime status file found: {0}" -f $RuntimeStatusPath)
        Write-Output ("Local state counts: analyzed={0}, processing={1}, failed={2}, other={3}" -f $counts.analyzed, $counts.processing, $counts.failed, $counts.other)
        return
    }

    $isRunning = Test-AssistantProcess -Status $status
    Write-Output ("Running: {0}" -f $(if ($isRunning) { "yes" } else { "no" }))
    Write-Output ("PID: {0}" -f $status.pid)
    Write-Output ("Status: {0}" -f $status.status)
    Write-Output ("Message: {0}" -f $status.message)
    Write-Output ("Started: {0}" -f $status.started_at)
    Write-Output ("Heartbeat: {0}" -f $status.last_heartbeat_at)
    Write-Output ("Current item: {0}" -f $(if ($status.current_item.item_key) { "$($status.current_item.item_key) | $($status.current_item.title)" } else { "-" }))
    Write-Output ("Last completed: {0}" -f $(if ($status.last_completed_item.item_key) { "$($status.last_completed_item.item_key) | $($status.last_completed_item.title)" } else { "-" }))
    Write-Output ("Last failed: {0}" -f $(if ($status.last_failed_item.item_key) { "$($status.last_failed_item.item_key) | $($status.last_failed_item.title)" } else { "-" }))
    Write-Output ("Local state: analyzed={0}, processing={1}, failed={2}, other={3}" -f $counts.analyzed, $counts.processing, $counts.failed, $counts.other)
    Write-Output ("Runtime status file: {0}" -f $RuntimeStatusPath)
    Write-Output ("Log file: {0}" -f $LogPath)
    if ($null -ne $status.web -and $status.web.url) {
        Write-Output ("Dashboard: {0}" -f $status.web.url)
    }
}

function Tail-Log {
    if (-not (Test-Path $LogPath)) {
        Write-Output ("Log file not found: {0}" -f $LogPath)
        return
    }

    Get-Content -Path $LogPath -Tail 50 -Wait
}

switch ($Command) {
    "run" {
        $python = Resolve-PythonCommand
        Save-PreferredPythonCommand -PythonCommand $python
        $args = @($python.Prefix + @($MainScript))
        & $python.Foreground @args
    }
    "start" {
        Start-Assistant
    }
    "stop" {
        Stop-Assistant
    }
    "status" {
        Show-Status
    }
    "tail-log" {
        Tail-Log
    }
}
