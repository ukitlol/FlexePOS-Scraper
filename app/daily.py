#!/usr/bin/env python3
"""
daily.py  -  the whole morning routine, one step after another
---------------------------------------------------------------------------
    1. SCRAPE    run.py              - the usual daily scrape
    2. VERIFY    verify.py payroll   - hours vs the Payroll report, from the
                                       start of the last completed pay period
                                       through yesterday
    3. FIX       fix.py              - repairs what step 2 flagged (only if it
                                       flagged anything that can be repaired;
                                       a backup is taken first, as always)
    4. ROSTER    roster.py           - employees, IDs and pay rates

Run by daily_routine.bat (double-click) or menu option 12. Every step runs
even if an earlier one had trouble; the summary at the end says which did.
Everything printed is also appended to data/daily_log.txt.

    python app/daily.py
    python app/daily.py --skip roster          # leave a step out
---------------------------------------------------------------------------
"""
import argparse
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta

from lib import common as C
import payroll_report as PR

LOG = os.path.join(C.data_dir(), "daily_log.txt")


def say(log, text=""):
    print(text)
    log.write(text + "\n")
    log.flush()


def step(log, title, args):
    """Run one of our scripts, showing and logging its output as it comes."""
    cmd = [sys.executable, "-u", C.script(args[0])] + args[1:]
    say(log, "\n" + "=" * 70)
    say(log, f"  {title}")
    say(log, f"  python app\\{args[0]} " + " ".join(args[1:]))
    say(log, "=" * 70)
    t0 = time.time()
    try:
        p = subprocess.Popen(cmd, cwd=C.ROOT, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             text=True, encoding="utf-8", errors="replace")
        for line in p.stdout:
            say(log, line.rstrip("\n"))
        rc = p.wait()
    except KeyboardInterrupt:
        say(log, "\n  Stopped.")
        raise
    mins = (time.time() - t0) / 60
    say(log, f"--- {title}: {'done' if rc == 0 else f'finished with exit code {rc}'}"
             f" ({mins:.1f} min)")
    return rc


def main():
    ap = argparse.ArgumentParser(description="Daily routine: scrape, verify "
                                 "payroll, fix, refresh roster")
    ap.add_argument("--skip", action="append", default=[],
                    choices=["scrape", "verify", "fix", "roster"])
    args = ap.parse_args()

    cfg = C.load_cfg()
    ps = C.payroll_settings(cfg)
    yesterday = date.today() - timedelta(days=1)
    p_start, _p_end = PR.most_recent_completed_period(
        ps["anchor"], ps["days"], date.today())
    flags = os.path.join(C.flags_dir(), "flags_payroll.csv")

    results = []
    with open(LOG, "a", encoding="utf-8") as log:
        say(log, "\n" + "#" * 70)
        say(log, f"# DAILY ROUTINE  {datetime.now():%a %m/%d/%Y %I:%M %p}")
        say(log, "#" * 70)

        if "scrape" not in args.skip:
            results.append(("Scrape", step(log, "1. DAILY SCRAPE", ["run.py"])))

        if "verify" not in args.skip:
            # read-only; --no-repull so it never stops to ask
            rc = step(log, f"2. VERIFY PAYROLL  {p_start} .. {yesterday}",
                      ["verify.py", "payroll", "--start", p_start.isoformat(),
                       "--end", yesterday.isoformat(), "--no-repull",
                       "--out", flags])
            results.append(("Verify payroll", rc))

        if "fix" not in args.skip:
            todo = [f for f in C.read_flags(flags)
                    if f.get("report_key") not in C.INFORMATIONAL]
            if "verify" in args.skip:
                say(log, "\n3. FIX: skipped - payroll was not verified this run")
            elif not todo:
                say(log, "\n3. FIX: nothing to repair - payroll matches")
                results.append(("Fix flagged data", 0))
            else:
                rc = step(log, f"3. FIX {len(todo)} FLAGGED ITEM(S)",
                          ["fix.py", "--flags", flags])
                results.append(("Fix flagged data", rc))

        if "roster" not in args.skip:
            results.append(("Refresh roster",
                            step(log, "4. REFRESH ROSTER", ["roster.py"])))

        say(log, "\n" + "#" * 70)
        say(log, "# SUMMARY")
        for name, rc in results:
            say(log, f"#   {name:18} {'OK' if rc == 0 else f'PROBLEM (exit code {rc}) - see above'}")
        say(log, "# Full output saved in data\\daily_log.txt")
        say(log, "#" * 70)
    sys.exit(0 if all(rc == 0 for _, rc in results) else 1)


if __name__ == "__main__":
    main()
