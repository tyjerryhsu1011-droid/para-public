@echo off
cd /d "%~dp0"
if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" "%~dp0doctor.py" %*
) else (
    python "%~dp0doctor.py" %*
)
set EXIT_CODE=%ERRORLEVEL%
if "%~1"=="" pause
exit /b %EXIT_CODE%
