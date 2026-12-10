@echo off
setlocal DisableDelayedExpansion
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0install-client.ps1" %*
set "setup_result=%ERRORLEVEL%"
if not "%setup_result%"=="0" (
    echo.
    echo Setup did not finish. The error above includes the log location when available.
    pause
)
exit /b %setup_result%
