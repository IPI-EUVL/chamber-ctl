param(
    [string]$Computer = "",
    [int]$Port = 11750,
    [string]$Python = ""
)

$ErrorActionPreference = "Stop"
$alarmRepository = Split-Path -Parent $PSScriptRoot
$alarmWorkspace = Split-Path -Parent $alarmRepository
if (-not $Python) { $Python = Join-Path $alarmWorkspace ".venv/Scripts/python.exe" }
if (-not (Test-Path -LiteralPath $Python)) { throw "Python environment not found: $Python" }
$previousPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = @((Join-Path $alarmRepository "src"), (Join-Path $alarmWorkspace "ecs/src"), $previousPythonPath) -join [IO.Path]::PathSeparator
    $alarmArguments = @("-m", "chamber_ctl.gui.vacuum_alarm", "--port", "$Port")
    if ($Computer) { $alarmArguments += @("--host", $Computer) }
    & $Python @alarmArguments
    if ($LASTEXITCODE -ne 0) { throw "Vacuum alarm exited with code $LASTEXITCODE" }
} finally {
    $env:PYTHONPATH = $previousPythonPath
}
