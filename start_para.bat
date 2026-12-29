@echo off
cd /d "%~dp0"
if not exist "%~dp0.venv\Scripts\pythonw.exe" (
    echo [Para] .venv not found. Please run: uv sync
    echo [Para] Or run check_env.bat to diagnose your environment.
    pause
    exit /b 1
)
echo [Para] Starting Para local service (default URL: http://127.0.0.1:8788)
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0run_para.pyw" --open-if-running
