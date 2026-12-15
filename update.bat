@echo off
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" goto NO_VENV

echo Updating TicketBot from GitHub (latest release) ...
echo (chrome_profiles / profiles / config.py / config_local.py are kept)
echo.
rem update.py replaces this file while it runs, so the last line must finish everything in ONE line:
rem cmd reads a batch file incrementally and would read garbage after the file changes.
".venv\Scripts\python.exe" update.py %* & echo. & pause & exit /b 0

:NO_VENV
echo [ERROR] Not installed yet. Please double-click setup.bat first.
pause
exit /b 1
