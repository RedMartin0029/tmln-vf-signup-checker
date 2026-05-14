@echo off
REM Run a single check and exit (good for Windows Task Scheduler cron-style)
cd /d "%~dp0"
python main.py
