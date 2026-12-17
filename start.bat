@echo off
cd /d "%~dp0"

if not exist "venv\Scripts\python.exe" (
    echo Creating Python virtual environment...
    python -m venv venv
)

venv\Scripts\python.exe -c "import flask, boto3" >nul 2>&1
if errorlevel 1 (
    echo Installing required packages from requirements.txt...
    venv\Scripts\pip.exe install -r requirements.txt
)

if not exist ".env" (
    copy .env.example .env >nul
)

echo.
echo Starting Blissful Abodes at http://127.0.0.1:5000
echo Nearby Hotel Finder: http://127.0.0.1:5000/nearby
echo.
venv\Scripts\python.exe app.py
