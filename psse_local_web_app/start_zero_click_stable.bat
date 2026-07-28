@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "LOG_FILE=%~dp0web_app_startup.log"
set "PYTHON_EXE="

echo ================================================== > "%LOG_FILE%"
echo PSS/E Web App Startup Log >> "%LOG_FILE%"
echo Date: %DATE% %TIME% >> "%LOG_FILE%"
echo Folder: %CD% >> "%LOG_FILE%"
echo ================================================== >> "%LOG_FILE%"

REM Prefer the exact Python 3.9 installation typically used by PSS/E 35.6.
if exist "C:\Python39\python.exe" (
    set "PYTHON_EXE=C:\Python39\python.exe"
)

if not defined PYTHON_EXE if exist "%LOCALAPPDATA%\Programs\Python\Python39\python.exe" (
    set "PYTHON_EXE=%LOCALAPPDATA%\Programs\Python\Python39\python.exe"
)

if not defined PYTHON_EXE (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        if not defined PYTHON_EXE set "PYTHON_EXE=%%P"
    )
)

if not defined PYTHON_EXE (
    echo ERROR: Python executable was not found. >> "%LOG_FILE%"
    echo.
    echo Python 3.9 was not found.
    echo See: %LOG_FILE%
    pause
    exit /b 1
)

echo Python: %PYTHON_EXE% >> "%LOG_FILE%"
"%PYTHON_EXE%" --version >> "%LOG_FILE%" 2>&1

echo.
echo Using Python:
echo %PYTHON_EXE%
echo.
echo Startup log:
echo %LOG_FILE%
echo.

REM Check Flask before trying installation.
"%PYTHON_EXE%" -c "import flask; print(flask.__version__)" >> "%LOG_FILE%" 2>&1
if errorlevel 1 (
    echo Flask is not installed. Installing it now...
    "%PYTHON_EXE%" -m pip install -r requirements.txt >> "%LOG_FILE%" 2>&1
    if errorlevel 1 (
        echo.
        echo ERROR: Flask installation failed.
        echo Review:
        echo %LOG_FILE%
        pause
        exit /b 1
    )
)

REM Verify that the application files compile before starting the server.
"%PYTHON_EXE%" -m py_compile web_app.py web_worker.py psse_study.py >> "%LOG_FILE%" 2>&1
if errorlevel 1 (
    echo.
    echo ERROR: One or more Python files failed syntax validation.
    echo Review:
    echo %LOG_FILE%
    pause
    exit /b 1
)

echo Starting local server...
echo Do not close this window while the study is running.
echo.

"%PYTHON_EXE%" -u web_app.py >> "%LOG_FILE%" 2>&1
set "APP_EXIT=%ERRORLEVEL%"

echo.
echo The web application stopped with exit code %APP_EXIT%.
echo Review the startup log:
echo %LOG_FILE%
echo.
type "%LOG_FILE%"
pause
exit /b %APP_EXIT%
