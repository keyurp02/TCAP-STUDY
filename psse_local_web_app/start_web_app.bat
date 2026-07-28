@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (
    set PYTHON_CMD=py -3.9
) else (
    set PYTHON_CMD=python
)

echo Installing/checking Flask...
%PYTHON_CMD% -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo Failed to install Flask. Check the Python command in start_web_app.bat.
    pause
    exit /b 1
)

echo.
echo Starting local PSS/E web application...
echo Open http://127.0.0.1:5000 in your browser.
%PYTHON_CMD% web_app.py
pause
