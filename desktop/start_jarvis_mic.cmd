@echo off
chcp 65001 >nul
setlocal
set "VENV_PY=%~dp0.venv\Scripts\python.exe"
set "VENV_PYW=%~dp0.venv\Scripts\pythonw.exe"
if "%~1"=="" (
    if not exist "%VENV_PYW%" (
        echo [ERROR] venv pythonw not found: "%VENV_PYW%"
        pause
        exit /b 1
    )
    start "" "%VENV_PYW%" "%~dp0jarvis_mic.py"
    exit /b 0
)
if not exist "%VENV_PY%" (
    echo [ERROR] venv python not found: "%VENV_PY%"
    pause
    exit /b 1
)
"%VENV_PY%" "%~dp0jarvis_mic.py" %*
set "RC=%ERRORLEVEL%"
if %RC% neq 0 (
    echo.
    echo [EXIT] jarvis_mic exited with code %RC%.
    pause
    exit /b %RC%
)
