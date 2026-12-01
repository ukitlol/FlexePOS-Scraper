# Running the scraper automatically (Windows, even when locked)

The scraper runs the browser **headless**, so it works fine when your screen
is locked or you're signed out — as long as the computer is powered on and
awake. Use Windows **Task Scheduler**.

## 1. Test the batch file first
Double-click `run_flexepos.bat` once. It should run and append output to
`data\scraper_log.txt`. Confirm that works before scheduling.

## 2. Create the scheduled task
1. Press Start, type **Task Scheduler**, open it.
2. Right side → **Create Task…** (not "Basic Task").
3. **General tab**
   - Name: `Flexepos Scraper`
   - Select **Run whether user is logged on or not**  ← this is what makes it
     run while locked / signed out.
   - Check **Run with highest privileges**.
4. **Triggers tab** → **New…**
   - To finish the backfill soon: set a one-time trigger, or
   - For ongoing daily pulls: **Daily**, set a time (e.g. 3:00 AM).
   - (Optional) Under "Advanced", you can repeat until done, but the daily
     trigger is usually enough since each run resumes where it left off.
5. **Actions tab** → **New…**
   - Action: **Start a program**
   - Program/script: browse to `run_flexepos.bat` in the project folder, OR paste its
     full path:
     `C:\Users\gsrta\Documents\Claude\Projects\Flexepos scraper\run_flexepos.bat`
   - "Start in": `C:\Users\gsrta\Documents\Claude\Projects\Flexepos scraper`
6. **Conditions tab**
   - Uncheck **Start the task only if the computer is on AC power** if this is
     a laptop you want it to run on battery.
   - Check **Wake the computer to run this task** if you want it to wake from
     sleep (see note below).
7. Click **OK**. Windows will ask for your **Windows account password** — this
   is required for "run whether logged on or not." (It's your PC login, not
   your Flexepos password.)

## 3. Important notes
- **Sleep/hibernate:** a locked screen is fine, but if the PC goes to *sleep*
  the task won't run unless "Wake the computer to run this task" is checked
  (and Windows allows wake timers). Simplest is to set the machine's power plan
  so it doesn't sleep, or run the task at a time you know it's awake.
- **Resumes automatically:** if a run doesn't finish, the next scheduled run
  continues where it left off. Nothing restarts from scratch, nothing
  duplicates.
- **Check results:** open `data\scraper_log.txt` to see each run's `Done. ok=...
  skipped=... errors=...` summary. The `scrape_runs` table in `flexepos.db`
  has per-report status.
- Once the backfill is complete, a daily trigger keeps the database current by
  pulling each new day (config `end_date = today`).
