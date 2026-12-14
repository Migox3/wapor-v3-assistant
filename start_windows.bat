@echo off
setlocal
title WaPOR v3 Assistant - One-Click Installer and Launcher
echo ============================================================
echo   WaPOR v3 Assistant - One-Click Installer ^& Launcher
echo ============================================================
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_and_run.ps1" %*
if errorlevel 1 (
    echo.
    echo [ERROR] Startup encountered an issue. Review the message above.
    pause
)
endlocal
