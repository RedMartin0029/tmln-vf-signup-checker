@echo off
REM Run the presale checker in watch mode (polls every 30 minutes by default)
REM Double-click this file or add it to Windows Task Scheduler
cd /d "%~dp0"
python main.py --watch
pause
