@echo off
REM ------------------------------------------------------------------
REM  Flexepos tools menu.
REM  Double-click this file (or pin it to the taskbar) to get a menu of
REM  everything: daily scrape, payroll, verification, exports.
REM ------------------------------------------------------------------
title Flexepos Tools
cd /d "%~dp0"

REM Prefer the py launcher, fall back to python on PATH.
where py >nul 2>&1
if %errorlevel%==0 (
    py -3 app\menu.py
) else (
    python app\menu.py
)

REM If the menu itself failed to start, keep the window open so the
REM error is readable instead of the window vanishing.
if errorlevel 1 (
    echo.
    echo The menu exited with an error ^(code %errorlevel%^).
    echo If Python is not installed, install it and tick "Add to PATH".
    echo.
    pause
)
