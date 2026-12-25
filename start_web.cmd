@echo off
setlocal
title Telegram Music Downloader
cd /d "%~dp0"

set "URL=http://127.0.0.1:8766"
set "PYTHON=venv\Scripts\python.exe"

if not exist "%PYTHON%" (
    echo Python environment not found: %CD%\%PYTHON%
    echo See the installation steps in README.md.
    pause
    exit /b 1
)

rem Already running: only open the page.
curl.exe -fs -o nul --noproxy "*" --max-time 3 "%URL%/api/health"
if not errorlevel 1 (
    start "" "%URL%"
    exit /b 0
)

echo Starting the web UI. Keep this window open; closing it stops the server.

rem Open the browser once the server answers.
start "" /b cmd /c "curl.exe -fs -o nul --noproxy * --retry 30 --retry-delay 1 --retry-connrefused %URL%/api/health && start %URL%"

rem src\local_config.yaml is merged over src\config.yaml automatically.
"%PYTHON%" src\main.py --web
if errorlevel 1 pause
