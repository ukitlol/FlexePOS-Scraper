#!/usr/bin/env python3
"""
fix.py  -  repair whatever verify.py flagged
---------------------------------------------------------------------------
One fixer for everything. Reads a flags CSV and picks the right strategy per
flag, so there is no wrong tool to choose:

  time card flags   -> one WIDE capture per store, covering that store's
                       flagged days. Never a per-day pull: a narrow time card
                       pull omits transfer employees and would delete real
                       hours.
  other flags       -> re-pull that single store-day. If Flexepos renders the
                       day empty (its single-day bug), automatically widen the
                       range and split the rows back out by date.
  week-level rows   -> summaries, nothing to repair directly.

    python app/fix.py                                  # data/flags/flags_payroll.csv
    python app/fix.py --flags flags_sales.csv
    python app/fix.py --dry-run                        # show the plan, change nothing
    python app/fix.py --store 5084                     # only this store

You can also repair without a flags file:

    python app/fix.py --timecard --store 5084 --start 2026-07-27 --end 2026-08-02
    python app/fix.py --day 2026-07-14 --store 5075 --report store_sales

Writes are delete-then-insert per (store, day), so running twice is safe.
Replaces the old repull.py / capture_hours.py / fix_missing_days.py.
---------------------------------------------------------------------------
"""
import argparse
import os
import sqlite3
import sys
import time
from collections import defaultdict

from lib import backup as B
from lib import common as C
from lib import db as dbmod
from lib import recover
from lib import timecards


_snapped = False


def _snapshot_once(cfg, dry_run):
    """Take a restore point the first time this run is about to change data."""
    global _snapped
    if dry_run or _snapped:
        return
    _snapped = True
    p = B.before(cfg, "before-fix")
    if p:
        print(f"Backup : {os.path.relpath(p, C.ROOT)}")


def resolve_flags_path(given):
    for c in (given, os.path.join(C.flags_dir(), given),
              os.path.join(C.flags_dir(), os.path.basename(given)),
              os.path.join(C.ROOT, given)):
        if os.path.isfile(c):
            return c
    return None


def plan_from_flags(flags, only_store=None):
    """Split flags into (timecard spans per store, per-day report jobs)."""
    spans, days = {}, set()
    for f in flags:
        store = str(f.get("store") or "").strip()
        iso = (f.get("biz_date") or "").strip()
        key = (f.get("report_key") or "").strip()
        if not store or not iso or only_store and store != only_store:
            continue
        if key == recover.PAYROLL_DAY:
            continue            # applied directly, not scraped - see main()
        if key == recover.TIMECARD:
            lo, hi = spans.get(store, (iso, iso))
            spans[store] = (min(lo, iso), max(hi, iso))
        elif key and key not in C.INFORMATIONAL:
            days.add((key, store, iso))
    return spans, sorted(days)


def main():
    ap = argparse.ArgumentParser(
        description="Repair flagged data (replaces repull/capture_hours/fix_missing_days)",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--config", default=None)
    ap.add_argument("--flags", default="flags_payroll.csv")
    ap.add_argument("--store")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--widen", type=int, default=3, metavar="N",
                    help="days either side when widening a stuck day (default 3)")
    # direct modes (no flags file)
    ap.add_argument("--timecard", action="store_true",
                    help="re-capture the time card for --store over --start/--end")
    ap.add_argument("--deposits", action="store_true",
                    help="recompute bank deposits for every store-day, filling "
                         "days with no deposit rows from the Register Audit "
                         "(CID) line. No browser.")
    ap.add_argument("--day", help="repair one day directly (with --report)")
    ap.add_argument("--report", help="report key for --day")
    ap.add_argument("--start"); ap.add_argument("--end")
    args = ap.parse_args()

    cfg = C.load_cfg(args.config)
    tol = C.payroll_settings(cfg)["hours_tolerance"]
    conn = sqlite3.connect(C.db_path(cfg))
    dbmod.init_db(conn)

    # ---- deposits: no browser, recompute from tables we already hold ----
    if args.deposits:
        _snapshot_once(cfg, args.dry_run)
        from lib import sales_daily as SD
        n, changed = SD.rebuild_deposits(conn, args.store, dry_run=args.dry_run)
        verb = "would be" if args.dry_run else "were"
        moved = [c for c in changed if c[2] != c[3]]
        labelled = [c for c in changed if c[2] == c[3]]
        print(f"Bank deposits recomputed over {n} store-day(s).\n")
        print(f"  {len(moved):5} {verb} given a value they did not have")
        print(f"  {len(labelled):5} unchanged in value - only the source was "
              f"recorded")
        from collections import Counter
        src = Counter(c[4] for c in moved)
        for s, k in src.most_common():
            print(f"\n  new values by source: {k} from "
                  f"{s or 'nothing (still empty)'}")
        total = sum((c[3] or 0) - (c[2] or 0) for c in moved)
        print(f"  total value recovered: ${total:,.2f}")
        for st, day, old, new, s in moved[:10]:
            print(f"     {st} {day}  {old} -> {new}  ({s})")
        if len(moved) > 10:
            print(f"     ... and {len(moved)-10} more")
        conn.close()
        return

    # ---- build the work plan ----
    flags = []
    if args.timecard:
        stores = [args.store] if args.store else C.store_list(cfg)
        r = conn.execute("SELECT MIN(biz_date),MAX(biz_date) FROM time_card").fetchone()
        s = C.parse_iso(args.start) if args.start else C.parse_iso(r[0])
        e = C.parse_iso(args.end) if args.end else C.parse_iso(r[1])
        spans = {st: (s.isoformat(), e.isoformat()) for st in stores}
        days, source = [], f"--timecard {s}..{e}"
    elif args.day:
        if not (args.report and args.store):
            sys.exit("--day needs --report and --store")
        spans, days = {}, [(args.report, args.store, args.day)]
        source = f"--day {args.day}"
    else:
        path = resolve_flags_path(args.flags)
        if path is None:
            d = C.flags_dir()
            files = sorted(f for f in os.listdir(d)) if os.path.isdir(d) else []
            print(f"No flags file matching '{args.flags}' in {d}")
            if files:
                print("Available:")
                for f in files:
                    print("   ", f)
            else:
                print("Run 'python app/verify.py ...' first.")
            return
        flags = C.read_flags(path)
        if not flags:
            print(f"{path} has no rows. Nothing to fix.")
            return
        spans, days = plan_from_flags(flags, args.store)
        source = os.path.relpath(path, C.ROOT)

    # ---- payroll day corrections: no browser, no re-scrape ----------------
    # The right number came back with the verification, so it is written
    # straight in. Doing this first means a run that is ONLY payroll fixes
    # never has to log in at all.
    pay_flags = list(flags) if not (args.timecard or args.day) else []
    n_pay = sum(1 for f in pay_flags
                if (f.get("report_key") or "").strip() == recover.PAYROLL_DAY)
    if n_pay:
        print(f"Source : {source}")
        print(f"\nPayroll corrections applied directly ({n_pay}):")
        _snapshot_once(cfg, args.dry_run)
        applied, skipped, notes = recover.apply_payroll_days(
            conn, pay_flags, args.store, dry_run=args.dry_run)
        verb = "would apply" if args.dry_run else "applied"
        print(f"   {verb} {applied} employee-day(s) from the payroll detail"
              + (f"; {skipped} skipped" if skipped else ""))
        for n in notes[:10]:
            print(f"   ! {n}")

    if not spans and not days:
        if not n_pay:
            print(f"Nothing repairable in {source}.")
        elif not args.dry_run:
            print("\nNothing else needed a re-scrape.")
        conn.close()
        return

    print(f"Source : {source}")
    if spans:
        print(f"\nTime card - wide re-capture ({len(spans)} store(s)):")
        for st, (lo, hi) in sorted(spans.items()):
            print(f"   store {st}  {lo} .. {hi}")
    if days:
        by_rep = defaultdict(list)
        for k, st, iso in days:
            by_rep[k].append((st, iso))
        print(f"\nSingle store-days ({len(days)}):")
        for k, items in sorted(by_rep.items()):
            print(f"   {k}: {len(items)}  " +
                  ", ".join(f"{s}/{d}" for s, d in items[:4]) +
                  (" ..." if len(items) > 4 else ""))
    if args.dry_run:
        print("\nDry run - nothing changed.")
        conn.close()
        return

    _snapshot_once(cfg, args.dry_run)
    from lib.scraper import Flexepos
    fx = cfg["flexepos"]
    bot = Flexepos(fx.get("base_url"), fx.get("username"), fx.get("password"),
                   headless=not args.headed)
    delay = float(cfg["run"].get("delay_seconds", "1.0"))
    ok = failed = 0
    problems = []
    try:
        bot.start()
        print("\nLogging in ...")
        bot.login()

        # ---- time card first: it is the destructive-if-wrong one ----
        for st, (lo, hi) in sorted(spans.items()):
            try:
                n, fixed = recover.repair_timecard(
                    bot, conn, st, C.parse_iso(lo), C.parse_iso(hi), tolerance=tol)
                if n:
                    ok += 1
                    print(f"  ok    time_card {st} {lo}..{hi}  "
                          f"({n} employee-days, {fixed} corrected)")
                else:
                    failed += 1
                    problems.append((f"time_card {st}", "returned no rows"))
                    print(f"  FAIL  time_card {st}: returned no rows")
            except timecards.PartialTimecard as e:
                failed += 1
                problems.append((f"time_card {st}", "partial render - data protected"))
                print(f"  SKIP  {e}")
            except Exception as e:                                    # noqa
                failed += 1
                problems.append((f"time_card {st}", str(e).splitlines()[0]))
                print(f"  FAIL  time_card {st}: {str(e).splitlines()[0]}")
            time.sleep(delay)

        # ---- then the per-day reports ----
        for key, st, iso in days:
            try:
                n, how, why = recover.repair_report_day(
                    bot, conn, key, st, iso, widen_days=args.widen)
            except Exception as e:                                    # noqa
                n, how, why = 0, "", str(e).splitlines()[0]
            tag = f"{key} {st} {iso}"
            if n:
                ok += 1
                dbmod.log_run(conn, st, iso, key, "ok", n)
                note = "  (needed a widened range)" if how == "widened" else ""
                print(f"  ok    {tag}  ({n} rows){note}")
            else:
                failed += 1
                dbmod.log_run(conn, st, iso, key, "empty", 0, why)
                problems.append((tag, why))
                print(f"  FAIL  {tag}: {why}")
            time.sleep(delay)
    finally:
        bot.close()
        conn.close()

    print(f"\nDone. repaired={ok} failed={failed}")
    if problems:
        print("\nStill broken:")
        for what, why in problems:
            print(f"  {what}: {why}")
    if ok:
        print("\nRe-run the matching 'python app/verify.py ...' to confirm it is clean.")


if __name__ == "__main__":
    main()
