#requires -Version 5.1
<#
.SYNOPSIS
Install or update the IPI chamber client from Git for the current Windows user.
.DESCRIPTION
Git and Python 3.11 or newer with Tk must already be installed. The application
and Jupyter live in a private virtual environment. Setup can be rerun to update
all IPI repositories; additional user packages and notebooks are preserved.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'IPI\ChamberClient'),
    [string]$DataPath,
    [string]$EcsHost,
    [string]$ConfigPath = $env:CHAMBER_CTL_CONFIG,
    [string]$PythonExe,
    [string]$UvPath,
    [string]$RequirementsPath,
    [switch]$NoShortcuts,
    [switch]$NoLaunch,
    [switch]$CheckPrerequisites
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Invoke-Checked {
    param([string]$Executable, [string[]]$Arguments)
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed (exit $LASTEXITCODE): $Executable $($Arguments -join ' ')"
    }
}

function Get-Setting {
    param($Settings, [string]$Name, $Default = $null)
    if ($null -ne $Settings -and $Settings.PSObject.Properties[$Name]) { return $Settings.$Name }
    return $Default
}

function Test-EnvironmentName {
    param([string]$Name)
    return $Name -match '^(client(?:-retry-[a-f0-9]{8})?|python-3\.13\.\d+-[a-f0-9]{16}(?:-retry-[a-f0-9]{8})?)$'
}

function Find-ClientPython {
    param([string]$Requested, [string]$Existing)
    $candidates = @()
    if ($Requested) {
        $command = Get-Command $Requested -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $command) { throw "Python was not found: $Requested" }
        $candidates += @{ Executable = $command.Source; Prefix = @() }
    } else {
        if ($Existing -and (Test-Path -LiteralPath $Existing -PathType Leaf)) {
            $candidates += @{ Executable = $Existing; Prefix = @() }
        }
        $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($launcher) {
            foreach ($version in @('-3', '-3.13', '-3.12', '-3.11')) {
                $candidates += @{ Executable = $launcher.Source; Prefix = @($version) }
            }
        }
        $command = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($command) { $candidates += @{ Executable = $command.Source; Prefix = @() } }
    }
    $probe = "import sys; assert sys.version_info >= (3, 11), 'Python 3.11 or newer is required'; import tkinter as tk; root=tk.Tk(); root.withdraw(); root.destroy(); print(sys.executable)"
    foreach ($candidate in $candidates) {
        $arguments = @($candidate.Prefix) + @('-I', '-c', $probe)
        $oldPreference = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            $output = & $candidate.Executable @arguments 2>$null
            if ($LASTEXITCODE -eq 0) {
                $path = ($output | Out-String).Trim()
                if ($path -and (Test-Path -LiteralPath $path -PathType Leaf)) { return [IO.Path]::GetFullPath($path) }
            }
        } finally { $ErrorActionPreference = $oldPreference }
    }
    throw 'No usable Python was found. Install Python 3.11 or newer with Tcl/Tk, or supply -PythonExe with the path to that Python executable.'
}

function Write-ClientLauncher {
    param([string]$Path, [string]$Mode)
    $content = "@echo off`r`nsetlocal DisableDelayedExpansion`r`n" +
        'powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch-client.ps1" -Mode ' + $Mode + "`r`n" +
        'set "launch_result=%ERRORLEVEL%"' + "`r`n" +
        'if not "%launch_result%"=="0" pause' + "`r`n" +
        'exit /b %launch_result%' + "`r`n"
    [IO.File]::WriteAllText($Path, $content, [Text.Encoding]::ASCII)
}

function Copy-IfDifferentPath {
    param([string]$Source, [string]$Destination)
    if ([IO.Path]::GetFullPath($Source) -ne [IO.Path]::GetFullPath($Destination)) {
        Copy-Item -LiteralPath $Source -Destination $Destination -Force
    }
}

$transcribing = $false
$previousEnvironment = @{}
try {
    $InstallDir = [IO.Path]::GetFullPath($InstallDir)
    if (-not $RequirementsPath) { $RequirementsPath = Join-Path $PSScriptRoot 'client-requirements.txt' }
    $RequirementsPath = [IO.Path]::GetFullPath($RequirementsPath)
    foreach ($requiredPath in @($RequirementsPath, (Join-Path $PSScriptRoot 'launch-client.ps1'), (Join-Path $PSScriptRoot 'Setup.cmd'))) {
        if (-not (Test-Path -LiteralPath $requiredPath -PathType Leaf)) { throw "Installer file not found: $requiredPath. Extract the complete installer download." }
    }
    if ([string]::IsNullOrWhiteSpace((Get-Content -LiteralPath $RequirementsPath -Raw))) { throw 'The client requirements file is empty.' }
    $git = Get-Command git.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $git) { throw 'Git is required. Install Git for Windows, then rerun Setup.cmd.' }

    $markerPath = Join-Path $InstallDir '.chamber-client-install.json'
    $savedLaunchPath = Join-Path $InstallDir 'client-launch.json'
    $savedLaunch = $null
    if (Test-Path -LiteralPath $InstallDir) {
        if (Test-Path -LiteralPath $markerPath) {
            $marker = Get-Content -LiteralPath $markerPath -Raw | ConvertFrom-Json
            if ($marker.application -ne 'ipi-chamber-client') { throw "Installation marker is not recognized: $markerPath" }
            if (Test-Path -LiteralPath $savedLaunchPath) {
                $savedLaunch = Get-Content -LiteralPath $savedLaunchPath -Raw | ConvertFrom-Json
                if ($savedLaunch.schema_version -ne 1 -or -not (Test-EnvironmentName $savedLaunch.environment)) { throw 'The existing client launcher configuration is invalid.' }
            }
        } elseif (@(Get-ChildItem -LiteralPath $InstallDir -Force).Count -gt 0) {
            throw "Choose an empty installation folder. This folder is not an IPI client installation: $InstallDir"
        }
    }
    $environmentName = Get-Setting $savedLaunch 'environment' 'client'
    $environmentPath = Join-Path $InstallDir ('environments\' + $environmentName)
    $pythonExecutable = Join-Path $environmentPath 'Scripts\python.exe'
    $basePython = Find-ClientPython -Requested $PythonExe -Existing $pythonExecutable
    if (-not $ConfigPath) { $ConfigPath = Get-Setting $savedLaunch 'config_path' '' }
    if ($ConfigPath) { $ConfigPath = [IO.Path]::GetFullPath($ConfigPath) }
    if ($UvPath) {
        $uvCommand = Get-Command $UvPath -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $uvCommand) { throw "uv was not found: $UvPath" }
        $uvExecutable = $uvCommand.Source
    } else {
        $uvCommand = Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        $uvExecutable = if ($uvCommand) { $uvCommand.Source } else { Join-Path $InstallDir 'tools\Scripts\uv.exe' }
    }
    if ($CheckPrerequisites) {
        Write-Host "Prerequisites verified. Python: $basePython. Git: $($git.Source)."
        exit 0
    }

    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    if (-not (Test-Path -LiteralPath $markerPath)) {
        @{ application = 'ipi-chamber-client'; schema_version = 1 } | ConvertTo-Json | Set-Content -LiteralPath $markerPath -Encoding UTF8
    }
    foreach ($folder in @('logs', 'Notebooks', 'environments', 'cache', 'installer')) {
        New-Item -ItemType Directory -Path (Join-Path $InstallDir $folder) -Force | Out-Null
    }
    $logPath = Join-Path $InstallDir ('logs\setup-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.log')
    Start-Transcript -LiteralPath $logPath -Force | Out-Null
    $transcribing = $true
    Write-Host "Installing/updating IPI chamber client in $InstallDir"
    Write-Host "Setup log: $logPath"
    Write-Host 'Close any running IPI notebooks or browser windows before an update.'
    Invoke-Checked $git.Source @('--version')

    foreach ($name in @('UV_CACHE_DIR', 'UV_PYTHON_DOWNLOADS', 'CHAMBER_CTL_CONFIG')) {
        $previousEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
    }
    $env:UV_CACHE_DIR = Join-Path $InstallDir 'cache'
    $env:UV_PYTHON_DOWNLOADS = 'never'
    if ($ConfigPath) { $env:CHAMBER_CTL_CONFIG = $ConfigPath }
    if (-not (Test-Path -LiteralPath $uvExecutable -PathType Leaf)) {
        $toolEnvironment = Join-Path $InstallDir 'tools'
        Invoke-Checked $basePython @('-I', '-m', 'venv', $toolEnvironment)
        $toolPython = Join-Path $toolEnvironment 'Scripts\python.exe'
        Invoke-Checked $toolPython @('-I', '-m', 'pip', 'install', '--upgrade', 'uv')
    }
    Invoke-Checked $uvExecutable @('--version')
    if ((Test-Path -LiteralPath $environmentPath) -and -not ((Test-Path -LiteralPath $pythonExecutable) -and (Test-Path -LiteralPath (Join-Path $environmentPath 'pyvenv.cfg')))) {
        $environmentName = 'client-retry-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)
        $environmentPath = Join-Path $InstallDir ('environments\' + $environmentName)
        $pythonExecutable = Join-Path $environmentPath 'Scripts\python.exe'
    }
    if (-not (Test-Path -LiteralPath $pythonExecutable)) {
        Invoke-Checked $uvExecutable @('--no-config', '--color', 'never', 'venv', '--no-managed-python', '--python', $basePython, $environmentPath)
    }
    $installArguments = @('--no-config', '--color', 'never', 'pip', 'install', '--python', $pythonExecutable, '--upgrade', '--refresh')
    foreach ($package in @('ipi-chamber-ctl', 'ipi-ecs', 'ipi-euv-acquisition', 'segment-bytes', 'mt-events')) {
        $installArguments += @('--reinstall-package', $package)
    }
    $installArguments += @('-r', $RequirementsPath)
    Invoke-Checked $uvExecutable $installArguments

    $setupArguments = @('-I', '-m', 'chamber_ctl.cli.setup', '--reuse-existing')
    if ($DataPath) { $setupArguments += @('--data-path', [IO.Path]::GetFullPath($DataPath)) }
    if ($EcsHost) { $setupArguments += @('--host', $EcsHost) }
    Invoke-Checked $pythonExecutable $setupArguments
    $libraryProbe = "from chamber_ctl.config import load_user_config, resolve_library_path; settings=load_user_config(); print(resolve_library_path(settings['library_path']))"
    $selectedLibrary = (& $pythonExecutable -I -c $libraryProbe | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $selectedLibrary) { throw 'The selected experiment library could not be read from client settings.' }
    Invoke-Checked $pythonExecutable @('-I', '-m', 'ipykernel', 'install', '--sys-prefix', '--name', 'ipi-lp', '--display-name', 'IPI LP analysis')
    Invoke-Checked $pythonExecutable @('-I', '-m', 'chamber_ctl.cli.install_check', '--notebook', '--json', '--data-path', $selectedLibrary)
    Invoke-Checked $pythonExecutable @('-I', '-m', 'chamber_ctl.cli.examples', '--output', (Join-Path $InstallDir 'Notebooks'))

    $installerPath = Join-Path $InstallDir 'installer'
    foreach ($filename in @('Setup.cmd', 'install-client.ps1', 'launch-client.ps1')) {
        Copy-IfDifferentPath -Source (Join-Path $PSScriptRoot $filename) -Destination (Join-Path $installerPath $filename)
    }
    Copy-IfDifferentPath -Source $RequirementsPath -Destination (Join-Path $installerPath 'client-requirements.txt')
    Copy-IfDifferentPath -Source (Join-Path $PSScriptRoot 'launch-client.ps1') -Destination (Join-Path $InstallDir 'launch-client.ps1')
    $launcherDefinitions = @(
        @{ File = 'Open-LP-Notebooks.cmd'; Name = 'IPI LP Notebooks'; Mode = 'notebooks' },
        @{ File = 'Open-Experiment-Browser.cmd'; Name = 'IPI Experiment Browser'; Mode = 'browser' },
        @{ File = 'Open-Chamber-GUI.cmd'; Name = 'IPI Chamber Control'; Mode = 'control' },
        @{ File = 'Update-Client.cmd'; Name = 'Update IPI Client'; Mode = 'update' },
        @{ File = 'Configure-Library.cmd'; Name = 'IPI Library Settings'; Mode = 'setup' }
    )
    foreach ($launcher in $launcherDefinitions) { Write-ClientLauncher -Path (Join-Path $InstallDir $launcher.File) -Mode $launcher.Mode }
    @{ schema_version = 1; environment = $environmentName; config_path = $ConfigPath;
        uv_path = $uvExecutable; shortcuts = (-not $NoShortcuts.IsPresent) } | ConvertTo-Json |
        Set-Content -LiteralPath $savedLaunchPath -Encoding UTF8
    if (-not $NoShortcuts) {
        $desktopPath = [Environment]::GetFolderPath('DesktopDirectory')
        if (-not $desktopPath) { throw 'Windows did not provide a desktop location. Rerun with -NoShortcuts to keep the launchers in the installation folder.' }
        $shell = New-Object -ComObject WScript.Shell
        foreach ($launcher in $launcherDefinitions[0..3]) {
            $shortcut = $shell.CreateShortcut((Join-Path $desktopPath ($launcher.Name + '.lnk')))
            $shortcut.TargetPath = Join-Path $InstallDir $launcher.File
            $shortcut.WorkingDirectory = Join-Path $InstallDir 'Notebooks'
            $shortcut.Description = $launcher.Name
            $shortcut.Save()
        }
    }
    $freeze = & $uvExecutable --no-config pip freeze --python $pythonExecutable
    if ($LASTEXITCODE -ne 0) { throw 'Could not record the installed package versions and Git commits.' }
    $freeze | Set-Content -LiteralPath (Join-Path $InstallDir 'installed-requirements.txt') -Encoding UTF8
    Write-Host ''
    Write-Host 'Setup complete. Use the IPI launchers for notebooks, the browser, or remote control.'
    Write-Host "Notebooks: $(Join-Path $InstallDir 'Notebooks')"
    Write-Host 'Run Update IPI Client to fetch newer committed versions. Configure-Library.cmd changes library/server settings.'
    if (-not $NoLaunch) {
        Start-Process -FilePath (Join-Path $InstallDir 'Open-LP-Notebooks.cmd') -WorkingDirectory (Join-Path $InstallDir 'Notebooks') -WindowStyle Hidden
    }
    exit 0
} catch {
    Write-Host ''
    Write-Host "Setup failed: $($_.Exception.Message)" -ForegroundColor Red
    if ($transcribing) { Write-Host "Details: $logPath" }
    exit 1
} finally {
    foreach ($name in $previousEnvironment.Keys) { [Environment]::SetEnvironmentVariable($name, $previousEnvironment[$name], 'Process') }
    if ($transcribing) { Stop-Transcript | Out-Null }
}
