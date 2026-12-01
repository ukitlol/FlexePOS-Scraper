@echo off
REM ------------------------------------------------------------------
REM  The whole daily routine in one click:
REM    scrape -> verify payroll -> fix flagged data -> refresh roster
REM  Output is also saved in data\daily_log.txt.
REM  Task Scheduler can run this too: add  /auto  so it does not pause.
REM ------------------------------------------------------------------
title Flexepos Daily Routine
cd /d "%~dp0"

where py >nul 2>&1
if %errorlevel%==0 (
    py -3 app\daily.py
) else (
    python app\daily.py
)

if /i not "%~1"=="/auto" (
    echo.
    pause
)
