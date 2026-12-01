@echo off
REM ------------------------------------------------------------------
REM  Runs the Flexepos scraper unattended and appends output to a log.
REM  Safe to run on a schedule: it resumes and never duplicates rows.
REM
REM  Task Scheduler points at THIS file - keep its name and location.
REM  The log is data\scraper_log.txt.
REM ------------------------------------------------------------------
cd /d "%~dp0"
if not exist data mkdir data
echo ==== run started %DATE% %TIME% ==== >> data\scraper_log.txt
python app\run.py >> data\scraper_log.txt 2>&1
echo ==== run finished %DATE% %TIME% ==== >> data\scraper_log.txt
