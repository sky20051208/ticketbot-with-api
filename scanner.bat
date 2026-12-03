@echo off
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Not installed yet.
    echo Please double-click setup.bat first.
    pause
    exit /b 1
)

echo Starting concert on-sale scanner ...
echo Browser will open at http://127.0.0.1:7870
echo Press Ctrl+C or close this window to stop.
echo.

".venv\Scripts\python.exe" -m scanner.web

pause
