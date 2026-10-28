@echo off
setlocal EnableDelayedExpansion

echo ============================================================
echo   CDT-SketchUp: On-Demand Service Launcher (PC 171)
echo ============================================================

set "SCRIPT_DIR=%~dp0"
set "REPO_ROOT=%SCRIPT_DIR%.."
cd /d "%REPO_ROOT%"

:: Locate Python
set "PYTHON_EXE="
if exist "%REPO_ROOT%\.venv\Scripts\python.exe" (
    set "PYTHON_EXE=%REPO_ROOT%\.venv\Scripts\python.exe"
) else if exist "%REPO_ROOT%\venv\Scripts\python.exe" (
    set "PYTHON_EXE=%REPO_ROOT%\venv\Scripts\python.exe"
) else (
    where python >nul 2>nul
    if !errorlevel! equ 0 (
        set "PYTHON_EXE=python"
    ) else (
        echo [ERROR] Python not found. Please create a virtualenv in .venv or install Python 3.10+.
        exit /b 1
    )
)

:: Configuration
set "PORT=%~1"
if "%PORT%"=="" set "PORT=8814"

set "TRANSPORT=%~2"
if "%TRANSPORT%"=="" set "TRANSPORT=http"

echo [INFO] Python:     %PYTHON_EXE%
echo [INFO] Transport:  %TRANSPORT%
echo [INFO] Port:       %PORT%
echo [INFO] Note:       Ensure SketchUp 2024 is running with CDT Ruby bridge extension enabled (port 19876).
echo ------------------------------------------------------------
echo Starting CDT-SketchUp service...

if "%TRANSPORT%"=="stdio" (
    "%PYTHON_EXE%" -m cdt_sketchup.server --transport stdio
) else (
    "%PYTHON_EXE%" -m cdt_sketchup.server --transport http --host 127.0.0.1 --port %PORT%
)

exit /b %errorlevel%
