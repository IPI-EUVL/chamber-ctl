#requires -Version 5.1
[CmdletBinding()]
param([Parameter(Mandatory = $true)][ValidateSet('notebooks', 'browser', 'control', 'setup', 'update')][string]$Mode)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
try {
    $configuration = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'client-launch.json') -Raw | ConvertFrom-Json
    if ($configuration.schema_version -ne 1 -or $configuration.environment -notmatch '^(client(?:-retry-[a-f0-9]{8})?|python-3\.13\.\d+-[a-f0-9]{16}(?:-retry-[a-f0-9]{8})?)$') {
        throw 'The client launcher configuration is invalid. Rerun Setup.cmd from your installer download.'
    }
    $pythonExecutable = Join-Path $PSScriptRoot ('environments\' + $configuration.environment + '\Scripts\python.exe')
    if (-not (Test-Path -LiteralPath $pythonExecutable -PathType Leaf)) {
        throw 'The client environment is missing. Rerun Setup.cmd from your installer download.'
    }
    if ($configuration.config_path) { $env:CHAMBER_CTL_CONFIG = $configuration.config_path }
    if ($Mode -eq 'update') {
        $installer = Join-Path $PSScriptRoot 'installer\install-client.ps1'
        $updateOptions = @{ InstallDir = $PSScriptRoot; NoLaunch = $true }
        if ($configuration.config_path) { $updateOptions.ConfigPath = $configuration.config_path }
        if ($configuration.PSObject.Properties['uv_path'] -and (Test-Path -LiteralPath $configuration.uv_path -PathType Leaf)) {
            $updateOptions.UvPath = $configuration.uv_path
        }
        if ($configuration.PSObject.Properties['shortcuts'] -and -not $configuration.shortcuts) { $updateOptions.NoShortcuts = $true }
        & $installer @updateOptions
        exit $LASTEXITCODE
    }
    Set-Location -LiteralPath (Join-Path $PSScriptRoot 'Notebooks')
    $moduleArguments = switch ($Mode) {
        'notebooks' { @('-I', '-m', 'jupyterlab', '--MappingKernelManager.default_kernel_name=ipi-lp') }
        'browser' { @('-I', '-m', 'chamber_ctl.cli.browser', 'browse', '--type', 'langmuir') }
        'control' { @('-I', '-m', 'chamber_ctl.cli.client') }
        'setup' { @('-I', '-m', 'chamber_ctl.cli.setup') }
    }
    & $pythonExecutable @moduleArguments
    exit $LASTEXITCODE
} catch {
    Write-Host "Cannot launch IPI client: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
