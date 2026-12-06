param(
    [string]$Python = "",
    [string]$DataRoot = "",
    [switch]$Headless,
    [switch]$SmokeTest,
    [switch]$Check,
    [switch]$IsolatedServices
)

$ErrorActionPreference = "Stop"
$simRepository = Split-Path -Parent $PSScriptRoot
$simWorkspace = Split-Path -Parent $simRepository
if (-not $Python) { $Python = Join-Path $simWorkspace ".venv/Scripts/python.exe" }
if (-not $DataRoot) { $DataRoot = Join-Path $simWorkspace "simulation-data" }
if (-not (Test-Path -LiteralPath $Python)) { throw "Python environment not found: $Python" }
$previousPythonPath = $env:PYTHONPATH
try {
    $simPaths = @(
        (Join-Path $simRepository "src"),
        (Join-Path $simRepository "sample-stage-ctl/src"),
        (Join-Path $simWorkspace "ecs/src"),
        (Join-Path $simWorkspace "pitaya/src"),
        (Join-Path $simWorkspace "mt_events/src"),
        (Join-Path $simWorkspace "segment_bytes/src")
    )
    $env:PYTHONPATH = $simPaths -join [IO.Path]::PathSeparator
    $simArguments = @("-m", "chamber_ctl.simulation", "--data-root", $DataRoot)
    if ($Headless) { $simArguments += "--headless" }
    if ($SmokeTest) { $simArguments += "--smoke-test" }
    if ($Check) { $simArguments += "--check" }
    if ($IsolatedServices) { $simArguments += "--isolated-services" }
    & $Python @simArguments
    if ($LASTEXITCODE -ne 0) { throw "Simulation exited with code $LASTEXITCODE. Inspect $DataRoot/logs." }
} finally {
    $env:PYTHONPATH = $previousPythonPath
}
