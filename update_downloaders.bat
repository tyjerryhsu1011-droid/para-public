@echo off
cd /d "%~dp0"
where uv >nul 2>nul
if errorlevel 1 (
    echo [Para] uv not found. Install uv first: https://docs.astral.sh/uv/
    pause
    exit /b 1
)
echo [Para] Upgrading yt-dlp and gallery-dl...
uv sync --upgrade-package yt-dlp --upgrade-package gallery-dl
if errorlevel 1 (
    echo [Para] Upgrade failed.
    pause
    exit /b 1
)
echo [Para] Downloaders upgraded successfully.
pause
