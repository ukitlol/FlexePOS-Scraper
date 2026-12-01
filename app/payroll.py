#!/usr/bin/env python3
"""
payroll.py  -  close a pay period: verify, repair, then build the workbook
---------------------------------------------------------------------------
The bridge between the daily scrape and the payroll sheet. Running the report
straight off the database is how bad hours reach a paycheck, so this makes the
check part of producing it:

    1. VERIFY   the pay period's hours against the live Payroll screen
                (that period only - not the whole database)
    2. REPAIR   whatever was flagged (asks first; a backup is taken first)
    3. RE-VERIFY to confirm it is actually clean
    4. BUILD    the workbook, stamped with the verification result
    5. EXPORT   the Universal Time Import CSV from the same verified hours

    python app/payroll.py                      # most recent completed period
    python app/payroll.py --period-end 2026-08-02
    python app/payroll.py --store 5084
    python app/payroll.py --check              # steps 1-3 only, no workbook
    python app/payroll.py --force              # build even if issues remain
    python app/payroll.py --yes                # repair without prompting

By default it REFUSES to build either file while the period still has
unresolved differences - that is the point of the gate. --force overrides; the
sheet is stamped UNVERIFIED and both file names carry _UNVERIFIED, so the
override is visible on the documents themselves.
---------------------------------------------------------------------------
"""
import argparse
import os
import subprocess
import sqlite3
import sys
from datetime import date

from lib import common as C
from lib import employees as E

import payroll_report as PR


def run_verify(p_start, p_end, store):
    """Verify exactly the pay period. Returns (returncode, actionable, path).

    Always the exact period: without --start/--end, verify.py would check
    everything from config start_date to yesterday."""
    out = os.path.join(C.flags_dir(), "flags_payroll.csv")
    cmd = [sys.executable, C.script("verify.py"), "payroll",
           "--start", p_start.isoformat(), "--end", p_end.isoformat(),
           "--no-repull", "--out", out]
    if store:
        cmd += ["--store", store]
    print(f"$ {' '.join(cmd[1:])}\n")
    rc = subprocess.run(cmd, cwd=C.ROOT).returncode
    flags = C.read_flags(out)
    # informational rows explain a difference but have no day to repair, so
    # they must not hold the gate shut forever
    actionable = [f for f in flags if f.get("report_key") not in C.INFORMATIONAL]
    return rc, actionable, out


def absentee_check(conn, stores, p_start, p_end, lookback=28):
    """Who worked recently but logged NO hours this pay period - and have they
    been terminated?

    Only people who actually worked in the `lookback` days before the period
    are considered. Checking every name on the roster would drown you in staff
    who left months ago; someone who was working right up to the period and
    then stopped is the case worth a second look."""
    out = []
    for store in stores:
        rows = conn.execute(
            """SELECT DISTINCT employee_name FROM time_card
                WHERE store=? AND biz_date >= date(?, ?) AND biz_date < ?""",
            (str(store), p_start.isoformat(), f"-{lookback} days",
             p_start.isoformat())).fetchall()
        for (name,) in rows:
            hours = conn.execute(
                "SELECT COALESCE(SUM(hours),0) FROM time_card WHERE store=? "
                "AND employee_name=? AND biz_date BETWEEN ? AND ?",
                (str(store), name, p_start.isoformat(),
                 p_end.isoformat())).fetchone()[0]
            if hours:
                continue                      # they worked; nothing to explain
            info = E.status_of(conn, store, name)
            prev = E.worked_previously(conn, store, name,
                                       p_start.isoformat(), lookback)
            out.append({
                "store": str(store), "name": name,
                "prev_hours": round(prev, 2),
                "status": (info or {}).get("status"),
                "employee_id": (info or {}).get("employee_id"),
                "employee_number": (info or {}).get("employee_number"),
                "detail_href": (info or {}).get("detail_href"),
                "captured_on": (info or {}).get("captured_on"),
                "ended": E.termination_date(conn, (info or {}).get("employee_id"),
                                            store) if info else None,
            })
    return out


def main():
    ap = argparse.ArgumentParser(
        description="Close a pay period: verify, repair, build the workbook",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--config", default=None)
    ap.add_argument("--store")
    ap.add_argument("--period-end")
    ap.add_argument("--start"); ap.add_argument("--end")
    ap.add_argument("--check", action="store_true",
                    help="verify (and offer to repair) but do not build")
    ap.add_argument("--force", action="store_true",
                    help="build even with unresolved issues (stamps UNVERIFIED)")
    ap.add_argument("--yes", action="store_true", help="repair without asking")
    ap.add_argument("--no-lookup", action="store_true",
                    help="don't open detail pages to fetch termination dates")
    args = ap.parse_args()

    cfg = C.load_cfg(args.config)
    conn = sqlite3.connect(C.db_path(cfg))
    ps = C.payroll_settings(cfg)

    if args.start and args.end:
        p_start, p_end = C.parse_iso(args.start), C.parse_iso(args.end)
    elif args.period_end:
        p_start, p_end = PR.period_for_end(ps["anchor"], ps["days"],
                                           C.parse_iso(args.period_end))
    else:
        p_start, p_end = PR.most_recent_completed_period(
            ps["anchor"], ps["days"], date.today())

    stores_key = args.store or "ALL"
    print("=" * 70)
    print(f"PAY PERIOD CLOSE   {p_start} .. {p_end}   ({stores_key})")
    print("=" * 70)

    issues, out = [], os.path.join(C.flags_dir(), "flags_payroll.csv")

    # ---------------- 1. verify ----------------
    print("\n--- 1. VERIFY the period against the live Payroll screen ---")
    rc, issues, out = run_verify(p_start, p_end, args.store)

    # ---------------- 2. repair ----------------
    if issues:
        print(f"\n--- 2. REPAIR {len(issues)} flagged item(s) ---")
        do = args.yes
        if not do:
            if not sys.stdin.isatty():
                print("Not interactive; not repairing. Use --yes.")
            else:
                try:
                    do = input("Repair them now? [y/N] ").strip().lower() in ("y", "yes")
                except (EOFError, KeyboardInterrupt):
                    print(); do = False
        if do:
            cmd = [sys.executable, C.script("fix.py"), "--flags", out]
            if args.store:
                cmd += ["--store", args.store]
            print(f"\n$ {' '.join(cmd[1:])}\n")
            subprocess.run(cmd, cwd=C.ROOT)

            # ---------------- 3. re-verify ----------------
            print("\n--- 3. RE-VERIFY ---")
            rc, issues, out = run_verify(p_start, p_end, args.store)
        else:
            print("Not repaired.")
    else:
        print("\n--- 2. REPAIR: nothing to repair ---")


    clean = not issues
    print("\n" + "-" * 70)
    print(f"VERIFICATION: {'CLEAN' if clean else str(len(issues)) + ' UNRESOLVED ISSUE(S)'}")
    print("-" * 70)
    if not clean:
        for f in issues[:12]:
            print(f"  {f.get('store')} {f.get('biz_date')} {f.get('field')} "
                  f"- {f.get('note')}")
        if len(issues) > 12:
            print(f"  ... and {len(issues) - 12} more (see {out})")

    # ---------------- 3b. who stopped working, and why? ----------------
    stores = [args.store] if args.store else C.store_list(cfg)
    E.init(conn)
    absent = absentee_check(conn, stores, p_start, p_end)
    if absent:
        need_date = [a for a in absent
                     if a["status"] == "Terminated" and not a["ended"]
                     and a["detail_href"]]
        if need_date and not args.no_lookup:
            print(f"\nLooking up termination dates for {len(need_date)} "
                  f"person(s) ...")
            try:
                from lib.scraper import Flexepos
                fx = cfg["flexepos"]
                b = Flexepos(fx.get("base_url"), fx.get("username"),
                             fx.get("password"), headless=True)
                b.start(); b.login()
                try:
                    for a in need_date:
                        E.fetch_jobs(b, conn, a["employee_id"], a["name"],
                                     a["detail_href"])
                        a["ended"] = E.termination_date(conn, a["employee_id"],
                                                        a["store"])
                finally:
                    b.close()
            except Exception as e:                                   # noqa
                print(f"  (could not fetch dates: {str(e).splitlines()[0]})")

        print("\n--- WORKED RECENTLY BUT NO HOURS THIS PERIOD ---")
        unknown = [a for a in absent if not a["status"]]
        term = [a for a in absent if a["status"] == "Terminated"]
        active = [a for a in absent if a["status"] == "Active"]
        for a in term:
            print(f"  {a['store']}  {a['name']:24} terminated"
                  + (f" {a['ended']}" if a["ended"] else " (date not fetched)")
                  + f"   [{a['prev_hours']}h in the prior 4 weeks]  expected")
        for a in active:
            print(f"  {a['store']}  {a['name']:24} still ACTIVE on the roster"
                  f"   [{a['prev_hours']}h in the prior 4 weeks]  <-- CHECK")
        for a in unknown:
            print(f"  {a['store']}  {a['name']:24} not on the roster - run "
                  f"'python app/roster.py' first")
        print(f"\n  {len(term)} terminated (expected), {len(active)} still "
              f"active (worth checking), {len(unknown)} unknown")
    else:
        print("\n--- WORKED RECENTLY BUT NO HOURS THIS PERIOD: none ---")

    if args.check:
        conn.close()
        print("\n--check given; workbook not built.")
        sys.exit(0 if clean else 1)

    # ---------------- 4. build ----------------
    if not clean and not args.force:
        conn.close()
        print("\nREFUSING to build the payroll workbook: the period still has "
              "unresolved differences.\nFix them, or re-run with --force to "
              "build anyway (the sheet will be stamped UNVERIFIED).")
        sys.exit(1)

    print("\n--- 4. BUILD workbook ---")
    stores = [args.store] if args.store else C.store_list(cfg)
    names = dict(cfg["store_names"]) if cfg.has_section("store_names") else {}
    data = PR.collect(conn, stores, p_start, p_end)
    if not data:
        conn.close()
        sys.exit("No hours in the database for that period.")

    # same allocation as payroll_report.py - salaried GMs take no tips and are
    # out of the denominator (one implementation, in payroll_report.build_rows)
    salaried = PR.salaried_names(cfg)
    rows = PR.build_rows(conn, data, names, p_start, salaried,
                         tip_deduction_pct=ps["tip_deduction_pct"],
                         minimums=PR.salaried_minimums(cfg, ps["gm_min_weekly_hours"]),
                         flag_margin=ps["gm_flag_margin"], p_end=p_end,
                         stores=[args.store] if args.store else None)
    n_sal = sum(1 for r in rows if r["salaried"])
    no_hours = PR.active_without_hours(conn, stores, p_start, p_end,
                                       names, salaried)
    gm_tips = PR.store_gm_summary(conn, rows, names, p_start, p_end,
                                  ps["tip_deduction_pct"], PR.gm_names(cfg))

    path = C.payroll_path(ps, "workbook", p_end, unverified=not clean)
    written = PR.write_workbook(rows, path, p_start, p_end,
                                verified=clean, issues=len(issues),
                                tip_deduction_pct=ps["tip_deduction_pct"],
                                no_hours=no_hours, gm_tips=gm_tips)
    print(f"\nWrote {len(rows)} employee-row(s) -> {written}")
    if n_sal:
        print(f"{n_sal} salaried row(s) marked 'Salary' and excluded from tips.")
    PR.print_gm_flags(rows, ps["gm_flag_margin"])
    C.report_saved(written, path)

    # ---------------- 5. time import CSV ----------------
    # Built here, from the same verified hours and under the same gate as the
    # workbook. This file goes straight into the payroll system, so it must
    # never be produced from data the close has not checked.
    import time_import as TI
    ti_rows, missing = TI.build_rows(conn, cfg, stores, p_start, p_end)
    conn.close()
    ti_path = C.payroll_path(ps, "time_import", p_end, unverified=not clean)
    ti_written = TI.write_csv(ti_path, ti_rows)
    print(f"\nWrote the time import: {len(ti_rows)} line(s) -> {ti_written}")
    if missing:
        print(f"   {len(missing)} line(s) have no employee number and will not "
              f"import - run 'python app/roster.py':")
        for st, nm in missing[:10]:
            print(f"      {st}  {nm}")

    if not clean:
        print("\n*** This workbook and time import were built with --force over "
              f"{len(issues)} unresolved issue(s). Both are marked UNVERIFIED. ***")


if __name__ == "__main__":
    main()
