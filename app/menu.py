#!/usr/bin/env python3
"""
menu.py  -  pick a job and run it
---------------------------------------------------------------------------
The front door. Everything you normally do lives here, so you don't have to
remember flags. Launched by menu.bat (double-click), or run directly:

    python app/menu.py

Each choice shells out to the same script you'd type by hand, printing the
exact command first - so the menu teaches you the command rather than hiding
it, and anything you see here you can also run yourself or schedule.
---------------------------------------------------------------------------
"""
import os
import sqlite3
import subprocess
import sys

from lib import common as C



# --------------------------------------------------------------------------
# status header - where the data currently stands
# --------------------------------------------------------------------------
def status(cfg):
    try:
        conn = sqlite3.connect(C.db_path(cfg))
        have = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "sales_daily" not in have:
            conn.close()
            return ["Database exists but has no tables yet - run a scrape."]
        out = []
        r = conn.execute("SELECT MIN(biz_date), MAX(biz_date), COUNT(*) "
                         "FROM sales_daily").fetchone()
        if r and r[0]:
            days = conn.execute("SELECT COUNT(DISTINCT biz_date) "
                                "FROM sales_daily").fetchone()[0]
            out.append(f"Sales     {r[0]} .. {r[1]}   ({days} days, {r[2]} store-days)")
        else:
            out.append("Sales     (empty)")
        t = conn.execute("SELECT MIN(biz_date), MAX(biz_date), COUNT(*) "
                         "FROM time_card").fetchone()
        out.append(f"Time card {t[0]} .. {t[1]}   ({t[2]} employee-days)"
                   if t and t[0] else "Time card (empty)")
        e = conn.execute("SELECT COUNT(*) FROM employees").fetchone()[0]
        linked = conn.execute("SELECT COUNT(*) FROM time_card "
                              "WHERE employee_id IS NOT NULL").fetchone()[0]
        out.append(f"Roster    {e} employees" +
                   ("" if e else "   <- run 'Refresh roster' first"))
        if e and t and t[2] and linked < t[2]:
            out.append(f"          {t[2]-linked} time card row(s) have no ID "
                       f"- run 'Refresh roster'")
        # only what still matters: recent days the next run will retry.
        # Counting all history kept old, long-resolved noise on screen forever.
        bad = conn.execute("SELECT COUNT(*) FROM scrape_runs "
                           "WHERE status IN ('error','empty') "
                           "AND biz_date >= date('now','-14 days')").fetchone()[0]
        if bad:
            out.append(f"Warnings  {bad} report(s) in the last 14 days logged "
                       f"error/empty - the next scrape retries them")
        from lib import backup as B
        snaps = B.snapshots()
        out.append(f"Backup    {os.path.basename(snaps[0])[9:26].replace('_', ' ')}"
                   f"  ({len(snaps)} kept)" if snaps
                   else "Backup    NONE yet - one is taken on the next scrape")
        conn.close()
        return out
    except Exception as e:                                            # noqa
        return [f"(could not read the database: {str(e).splitlines()[0]})"]


# --------------------------------------------------------------------------
# little input helpers
# --------------------------------------------------------------------------
def ask(prompt, default=""):
    try:
        v = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    return v or default


def ask_yes(prompt):
    try:
        return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        return False


def opt(flag, value):
    """Add a flag only if the user gave a value."""
    return [flag, value] if value else []


def run(cmd, pause=True):
    """Run one of our scripts, showing the command first.

    The script is found in app/, but runs FROM the project folder, so any
    file name you type (a workbook to correct, a flags file) is looked for
    where you would expect. The command shown is the one you would type in a
    window opened on the project folder."""
    full = [sys.executable, C.script(cmd[0])] + cmd[1:]
    rel = os.path.relpath(C.script(cmd[0]), C.ROOT)
    shown = [f"python {rel}"] + [x if " " not in x else f'"{x}"' for x in cmd[1:]]
    print("\n" + "-" * 70)
    print("  " + " ".join(shown))
    print("-" * 70 + "\n")
    try:
        rc = subprocess.run(full, cwd=C.ROOT).returncode
    except KeyboardInterrupt:
        print("\n\nStopped.")
        rc = 130
    print("\n" + "-" * 70)
    print("  finished" if rc == 0 else f"  finished with exit code {rc}")
    print("-" * 70)
    if pause:
        try:
            input("\nPress Enter to return to the menu ...")
        except (EOFError, KeyboardInterrupt):
            pass


# --------------------------------------------------------------------------
# the jobs
# --------------------------------------------------------------------------
def job_daily(cfg):
    store = ask("Limit to one store (blank = all)")
    if store is None:
        return
    run(["run.py"] + opt("--store", store))


def job_backfill(cfg):
    r = cfg["run"]
    s = r.get("start_date", "").split(";")[0].strip()
    e = r.get("end_date", "").split(";")[0].strip()
    print(f"\n  Backfill uses config.ini: {s} .. {e}")
    print("  This can take hours for a full history.")
    if not ask_yes("  Start the backfill?"):
        return
    run(["run.py", "--backfill"])


def job_verify(cfg):
    print("""
   1  Everything in the database   (fast, no browser)
   2  Payroll hours vs the Payroll report   (one pull per store)
   3  Sales figures vs the POS     (last week, about 2 minutes)
   0  Back""")
    c = ask("   Which check")
    if c == "1":
        run(["verify.py", "db"])
    elif c == "2":
        store = ask("   One store (blank = all)")
        s = ask("   Start date (blank = config start_date)")
        e = ask("   End date   (blank = yesterday)")
        run(["verify.py", "payroll"] + opt("--store", store)
            + opt("--start", s) + opt("--end", e))
    elif c == "3":
        store = ask("   One store (blank = all)")
        run(["verify.py", "sales"] + opt("--store", store))


def job_fix(cfg):
    d = C.flags_dir()
    files = sorted(f for f in os.listdir(d)) if os.path.isdir(d) else []
    if not files:
        print("\n  No flags files yet - run a verification first.")
        input("\nPress Enter ...")
        return
    print("\n  Flags files:")
    for i, f in enumerate(files, 1):
        n = len(C.read_flags(os.path.join(d, f)))
        print(f"   {i}  {f}  ({n} flag(s))")
    c = ask("   Which file (number)")
    if not (c or "").isdigit() or not 1 <= int(c) <= len(files):
        return
    chosen = files[int(c) - 1]
    if ask_yes("   Preview only (change nothing)?"):
        run(["fix.py", "--flags", chosen, "--dry-run"])
    else:
        run(["fix.py", "--flags", chosen])


def job_payroll(cfg):
    print("""
   1  Close a pay period   (verify -> repair -> workbook + time import)
   2  Check only           (verify + repair, no files)
   3  Workbook only        (no verification - not recommended)
   0  Back""")
    c = ask("   Which")
    if c not in ("1", "2", "3"):
        return
    end = ask("   Period END date YYYY-MM-DD (blank = most recent complete)")
    store = ask("   One store (blank = all)")
    args = opt("--period-end", end) + opt("--store", store)
    if c == "1":
        run(["payroll.py"] + args)
    elif c == "2":
        run(["payroll.py", "--check"] + args)
    else:
        run(["payroll_report.py"] + args)


def job_roster(cfg):
    print("\n  Refreshes the employee list, stamps IDs onto the time card, and")
    print("  reads everyone's pay rate (about a minute) for the Paylocity check.")
    store = ask("   One store (blank = all 18)")
    run(["roster.py"] + opt("--store", store))


def job_sales_export(cfg):
    print("""
   1  Latest day, all stores
   2  A date range
   3  Everything in the database
   4  Correct an existing workbook
   0  Back""")
    c = ask("   Which")
    if c == "1":
        run(["sales_export.py"])
    elif c == "2":
        a = ask("   Start YYYY-MM-DD"); b = ask("   End YYYY-MM-DD")
        if a and b:
            run(["sales_export.py", "--start", a, "--end", b])
    elif c == "3":
        run(["sales_export.py", "--all"])
    elif c == "4":
        p = ask("   Path to the .xlsx")
        if p:
            run(["sales_export.py", "--update", p])


def job_weekly(cfg):
    print("\n  Weekly net sales / labor hours / labor cost, pulled live.")
    print("  This does NOT touch the database.")
    first = ask("   First week ending (Sunday)", "2026-06-07")
    run(["weekly_sales_labor.py"] + opt("--first-week-end", first))


def job_maintain(cfg):
    print("""
   1  Back up the database now      (also automatic: daily + before fixes)
   2  Restore a backup              (current database is saved first)
   3  Delete specific days so they re-scrape
   4  Clear the employee roster   (roster.py rebuilds it)
   0  Back""")
    c = ask("   Which")
    if c == "1":
        run(["maintain.py", "backup"])
    elif c == "2":
        run(["maintain.py", "backups"], pause=False)
        name = ask("   Snapshot to restore (blank = newest)")
        if name is None:
            return
        if ask_yes("   This REPLACES the current database (it is saved first). Sure?"):
            run(["maintain.py", "restore"] + ([name] if name else []))
    elif c == "3":
        d = ask("   Dates (space separated, YYYY-MM-DD)")
        if d:
            run(["maintain.py", "cleanup"] + d.split())
    elif c == "4":
        unlink = ask_yes("   Also blank the IDs already on time_card rows?")
        run(["maintain.py", "clear-roster"] + (["--unlink"] if unlink else []))


def job_time_import(cfg):
    print("""
   Payroll > Close a pay period already writes this file, verified.
   These build it straight from the database, unchecked.

   1  Last completed pay period   (unverified)
   2  Period ending on a date I'll give   (unverified)
   3  Compare against an existing export (checks, writes nothing)
   0  Back""")
    c = ask("   Which")
    if c == "1":
        run(["time_import.py"])
    elif c == "2":
        pe = ask("   Period end date (YYYY-MM-DD)")
        run(["time_import.py"] + opt("--period-end", pe))
    elif c == "3":
        f = ask("   Reference CSV (name or path)")
        pe = ask("   Period end date (blank = last completed)")
        run(["time_import.py", "--compare", f] + opt("--period-end", pe))


def job_paylocity(cfg):
    print("""
   Checks Flexepos pay rates against a Paylocity export.
   1. Export 'Employee Pay Rate History' from Paylocity (CSV or Excel)
   2. Save it into the Paylocity folder in this project
   3. Run 'Refresh roster' first if rates have changed in Flexepos
   The newest export in that folder is used; the report is saved beside it.""")
    if ask_yes("\n   Run the check now?"):
        run(["paylocity_check.py"])


def job_daily_routine(cfg):
    print("""
   Runs, one after another (about the same as doing each by hand):
     1. Daily scrape
     2. Verify payroll - last completed pay period through yesterday
     3. Fix flagged data - only if step 2 found something
     4. Refresh roster
   Same as double-clicking daily_routine.bat.""")
    if ask_yes("\n   Start?"):
        run(["daily.py"])


MENU = [
    ("1", "Daily scrape",            "the routine run - last few days",   job_daily),
    ("2", "Backfill",                "full history from config.ini",      job_backfill),
    ("3", "Verify data",             "check the database against the POS", job_verify),
    ("4", "Fix flagged data",        "repair whatever verification found", job_fix),
    ("5", "Payroll",                 "close a period / build the workbook", job_payroll),
    ("6", "Refresh roster",          "employees, IDs and pay rates", job_roster),
    ("7", "Sales export",            "rows for the JM sales sheet",       job_sales_export),
    ("8", "Weekly sales & labor",    "one-off report, live from the POS", job_weekly),
    ("9", "Database maintenance",    "backup / restore / clear days",     job_maintain),
    ("10", "Time import CSV",        "unverified rebuild / compare", job_time_import),
    ("11", "Paylocity rate check",   "Flexepos pay rates vs a Paylocity export", job_paylocity),
    ("12", "Daily routine",          "scrape, verify payroll, fix, roster - all in one", job_daily_routine),
]


def main():
    cfg = C.load_cfg(None)
    while True:
        os.system("cls" if os.name == "nt" else "clear")
        print("=" * 70)
        print("   FLEXEPOS TOOLS".center(70))
        print("=" * 70)
        for line in status(cfg):
            print("   " + line)
        print("-" * 70)
        for key, name, desc, _ in MENU:
            print(f"   {key}  {name:22} {desc}")
        print("   0  Quit")
        print("=" * 70)
        try:
            choice = input("\n   Choose: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if choice in ("0", "q", "quit", "exit"):
            return
        for key, _n, _d, fn in MENU:
            if choice == key:
                try:
                    fn(cfg)
                except KeyboardInterrupt:
                    print("\n   Cancelled.")
                break
        else:
            if choice:
                print(f"\n   '{choice}' isn't an option.")
                input("   Press Enter ...")


if __name__ == "__main__":
    main()
