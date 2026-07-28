@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (
    set PYTHON_CMD=py -3.9
) else (
    set PYTHON_CMD=python
)

%PYTHON_CMD% -m pip install -q -r requirements.txt
if errorlevel 1 (
    echo Failed to install/check Flask.
    pause
    exit /b 1
)

%PYTHON_CMD% web_app.py
