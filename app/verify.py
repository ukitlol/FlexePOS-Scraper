#!/usr/bin/env python3
"""
verify.py  -  data verification for flexepos.db
---------------------------------------------------------------------------
Three checks, one command:

  python app/verify.py sales     Pull each Mon-Sun week's Store Sales report
                             fresh from Flexepos and compare every day/field
                             against the DB.        -> data/flags/flags_sales.csv
  python app/verify.py payroll   ONE Payroll pull per store covering the whole
                             period (config start_date .. yesterday), compared
                             employee by employee. Any employee off by any
                             amount has their payroll detail page opened and
                             compared day by day; the days that disagree are
                             flagged.               -> data/flags/flags_payroll.csv
  python app/verify.py db        No browser: internal cross-table consistency
                             (aggregates vs detail rows already in the DB).
                             -> data/flags/flags_consistency.csv

The flags file is saved after EVERY store-week, so if a long run is
interrupted the results found so far are already on disk.

Common options:
  --store 5003          one store only          --start/--end YYYY-MM-DD
  --headed              watch the browser       --complete-weeks-only
  --out FILE            custom flags path

Feed any flags file to:  python app/fix.py --flags <file>
---------------------------------------------------------------------------
"""
import argparse
import os
import sqlite3
import sys
from datetime import date, timedelta

from lib import common as C
from lib import timecards
from lib.reports import report_by_key

# ==========================================================================
# shared plumbing
# ==========================================================================
def open_db(cfg):
    return sqlite3.connect(C.db_path(cfg))


def data_range(conn, table):
    r = conn.execute(f"SELECT MIN(biz_date), MAX(biz_date) FROM {table}").fetchone()
    if not r or not r[0]:
        sys.exit(f"No data in {table} to verify.")
    return C.parse_iso(r[0]), C.parse_iso(r[1])


def pick_weeks(args, dmin, dmax):
    start = C.parse_iso(args.start) if args.start else dmin
    end = C.parse_iso(args.end) if args.end else dmax
    weeks = list(C.mon_sun_weeks(start, end, only_complete=args.complete_weeks_only))
    if not weeks:
        sys.exit(f"No weeks to verify between {start} and {end}.")
    return start, end, weeks


def start_bot(cfg, headed):
    from lib.scraper import Flexepos
    fx = cfg["flexepos"]
    bot = Flexepos(fx.get("base_url"), fx.get("username"), fx.get("password"),
                   headless=not headed)
    bot.start()
    print("Logging in ...")
    bot.login()
    return bot


def offer_repull(flags, out, args):
    """Ask whether to repair what was flagged, then hand the flags file to
    fix.py. fix.py decides the strategy per flag (wide time card capture vs
    single-day re-pull with a widened fallback), so there is nothing to route
    here and no wrong tool to pick."""
    import subprocess

    # informational kinds explain a difference but have no day to re-pull
    actionable = [f for f in flags if f["report_key"] not in C.INFORMATIONAL]
    if not actionable:
        return
    tc = sum(1 for f in actionable if f["report_key"] == "time_card")
    pd = sum(1 for f in actionable if f["report_key"] == "payroll_day")
    cmd = [sys.executable, C.script("fix.py"), "--flags", out]

    print("\n" + "=" * 68)
    bits = []
    if pd:
        bits.append(f"{pd} from payroll")
    if tc:
        bits.append(f"{tc} time card employee-day(s)")
    print(f"{len(actionable)} flag(s) can be repaired"
          + (f" ({', '.join(bits)})" if bits else "") + ":")
    print("   " + " ".join(cmd[1:]))
    if pd:
        print("   payroll flags are applied straight from the figures already "
              "collected -\n   no re-scrape, and the time card is overwritten "
              "rather than re-trusted.")
    if tc:
        print("   time card flags are re-captured the wide way; other days are "
              "re-pulled\n   individually, widening the range automatically if "
              "a day won't render.")
    print("=" * 68)

    if getattr(args, "no_repull", False):
        print("--no-repull given; not running anything.")
        return
    if getattr(args, "yes", False):
        answer = "y"
    elif not sys.stdin.isatty():
        print("Not an interactive terminal - not running anything. "
              "Re-run with --yes to apply automatically.")
        return
    else:
        try:
            answer = input("\nRepair these now? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return
    if answer not in ("y", "yes"):
        print("Nothing was changed.")
        return

    print(f"\n$ {' '.join(cmd[1:])}")
    rc = subprocess.run(cmd, cwd=C.ROOT).returncode
    if rc != 0:
        print(f"  ^ exited with code {rc}")
    print("\nRe-run the same verify command to confirm the flags clear.")


def finish(flags, out, kind, errors=None):
    C.write_flags(out, flags)          # final save (also saved incrementally)
    days = sorted({(f["store"], f["biz_date"]) for f in flags})
    print(f"\n{len(flags)} {kind} flag(s) across {len(days)} store-day(s).")
    print(f"Flags written to: {out}")
    if days:
        print(f"Repair with:  python app/fix.py --flags {out}")
    if errors:
        print(f"\n{len(errors)} store-week(s) were SKIPPED (page timeout or "
              f"error) and NOT verified:")
        for store, span, msg in errors:
            print(f"  {store}  {span}: {msg}")
        print("Re-run verify.py (safe to re-run) to check them - optionally "
              "narrow with --start/--end or --store.")


# ==========================================================================
# verify sales
# ==========================================================================
WEEK_LIMIT_S = 120      # one pull normally takes 3-6s; give up after this


def cmd_sales(args, cfg):
    """Pull each Mon-Sun week's Store Sales report fresh, flatten it the same
    way the scraper does, and compare column by column against sales_daily.

    Using lib.sales_daily to flatten means the check and the write agree by
    construction - a mapping change can't make them drift apart."""
    from lib import sales_daily as SD
    conn = open_db(cfg)
    dmin, dmax = data_range(conn, "sales_daily")
    # Flexepos answers a WEEKLY Store Sales pull in ~6s for the most recent
    # complete week, but takes 30s+ - or never finishes - for any older week,
    # while a single day of any age takes ~3s (measured 10/21/2026). So:
    #   * default: the last `--weeks` (1) complete Mon-Sun week, one pull each
    #   * any week older than that is pulled ONE DAY AT A TIME
    last_sun = dmax - timedelta(days=(dmax.weekday() + 1) % 7)
    recent_from = last_sun - timedelta(days=6)        # Monday of last week
    if not args.start and args.weeks:
        end_ = C.parse_iso(args.end) if args.end else last_sun
        end_ = end_ - timedelta(days=(end_.weekday() + 1) % 7)
        args.end = args.end or end_.isoformat()
        args.start = (end_ - timedelta(days=7 * args.weeks - 1)).isoformat()
    start, end, weeks = pick_weeks(args, dmin, dmax)
    stores = [args.store] if args.store else C.store_list(cfg)
    rpt = report_by_key("store_sales")
    out = args.out or os.path.join(C.flags_dir(), "flags_sales.csv")
    C.write_flags(out, [])
    print(f"Verifying sales: {len(stores)} store(s), {len(weeks)} week(s) "
          f"({max(weeks[0][0], start)} .. {min(weeks[-1][1], end)})")
    print(f"Saving flags to: {out}")

    bot, flags, errors = start_bot(cfg, args.headed), [], []
    try:
        for store in stores:
            floor = C.store_floor(cfg, store)
            for wk in weeks:
                s0, s1 = max(wk[0], start, floor), min(wk[1], end)
                if s0 > s1:
                    continue                # before this store was ours
                try:
                    by_day = {}
                    if s1 < recent_from:
                        # older week: Flexepos chokes on the whole week, so
                        # one pull per day
                        for d in C.daterange(s0, s1):
                            with bot.time_limit(WEEK_LIMIT_S, f"{store} {d}"):
                                by_day[d.isoformat()] = bot.run_report(
                                    rpt, store, C.mdy(d), C.mdy(d))
                    else:
                        with bot.time_limit(WEEK_LIMIT_S, f"{store} {s0}..{s1}"):
                            data = bot.run_report(rpt, store, C.mdy(s0), C.mdy(s1))
                        by_day = {d.isoformat(): data for d in C.daterange(s0, s1)}
                    wf = []
                    for d in C.daterange(s0, s1):
                        iso = d.isoformat()
                        # the Register Audit scalar covers the whole requested
                        # range, so it is left out of the comparison
                        fresh = SD.from_store_sales(rpt, by_day[iso], iso,
                                                    include_scalars=False)
                        # description lives on the CURSOR, not the connection
                        cur = conn.execute(
                            "SELECT * FROM sales_daily WHERE store=? AND biz_date=?",
                            (store, iso))
                        row = cur.fetchone()
                        have = (dict(zip([c[0] for c in cur.description], row))
                                if row else None)
                        if not fresh and have is None:
                            continue
                        if fresh and have is None:
                            wf.append(C.make_flag("store_sales", store, iso,
                                      "sales_daily", "*", "", "present", "",
                                      "in Flexepos but MISSING from the DB"))
                            continue
                        if not fresh and have is not None:
                            wf.append(C.make_flag("store_sales", store, iso,
                                      "sales_daily", "*", "present", "", "",
                                      "in DB but NOT in the fresh pull"))
                            continue
                        for col, live in fresh.items():
                            dbv = have.get(col)
                            if not C.values_match(dbv, live):
                                a_, b_ = C.num(dbv), C.num(live)
                                diff = "" if (a_ is None or b_ is None) else round(b_ - a_, 2)
                                wf.append(C.make_flag("store_sales", store, iso,
                                          "sales_daily", col, dbv, live, diff,
                                          "value differs"))
                    flags += wf
                    print(f"  {store}  {s0}..{s1}: "
                          f"{'OK' if not wf else str(len(wf)) + ' MISMATCH(es)'}")
                except Exception as e:                                   # noqa
                    errors.append((store, f"{s0}..{s1}", str(e).splitlines()[0]))
                    print(f"  {store}  {s0}..{s1}: SKIPPED ({str(e).splitlines()[0]})")
                C.write_flags(out, flags)
    finally:
        bot.close()
        conn.close()
    finish(flags, out, "sales", errors)


# ==========================================================================
# verify payroll  -  against the PAYROLL REPORT, employee totals then days
# ==========================================================================
# Payroll is the authority. Nothing here writes data - it flags, and then
# OFFERS to run the fixer, which writes payroll's own figures.
def cmd_payroll(args, cfg):
    """Range-based payroll verification.

    One Payroll pull per store covering the WHOLE period, compared employee by
    employee. Any employee off by any amount gets their payroll detail page
    opened and compared day by day. Read-only - days that disagree are flagged
    for fix.py, never changed here."""
    from lib import payroll_check as PC
    conn = open_db(cfg)
    dmin, dmax = data_range(conn, "time_card")
    stores = [args.store] if args.store else C.store_list(cfg)
    ps = C.payroll_settings(cfg)
    day_tol = ps["hours_tolerance"]
    emp_tol = 0.0                      # "off by any amount" - exact match
    attempts = max(1, int(cfg["run"].get("max_attempts", "3")))

    # ---- the range: config start_date .. yesterday, unless overridden ----
    start = C.parse_iso(args.start) if args.start \
        else C.parse_iso(cfg["run"].get("start_date", "2026-06-25"))
    end = C.parse_iso(args.end) if args.end else (date.today() - timedelta(days=1))
    if start > end:
        sys.exit("Nothing to verify: the range is empty.")
    days = (end - start).days + 1
    # Deliberately NOT clipped to what the DB happens to hold. If the POS has
    # days the DB does not, that is a real gap and must surface as flags rather
    # than be quietly excluded from the comparison.
    if dmax and end > C.parse_iso(dmax):
        gap = (end - C.parse_iso(dmax)).days
        print(f"NOTE: the DB time card ends {dmax} but the range runs to {end}."
              f"\n      Those {gap} day(s) are still checked - any hours the POS"
              f" has there will\n      be flagged as missing. Use --end {dmax} "
              f"to check only what you hold.\n")
    if days < timecards.MIN_WEEKS * 7:
        print(f"note: anything touching payroll uses at least "
              f"{timecards.MIN_WEEKS} whole weeks; {days} day(s) requested.\n")

    out = args.out or os.path.join(C.flags_dir(), "flags_payroll.csv")
    C.write_flags(out, [])
    print(f"Payroll verification - {start} .. {end}  ({days} days)")
    print(f"Stores : {len(stores)}")
    print("Level 1: one Payroll pull per store for the whole range; each "
          "employee's\n         regular+overtime vs the DB time card "
          "(exact match)")
    print(f"Level 2: employees that differ - their payroll detail page, "
          f"day by day\n         (tolerance {day_tol}h)")
    print("Repair : payroll's own day figures are written to the time card "
          "and kept as\n         overrides, so the next scrape cannot put the "
          "old figure back")
    print(f"Flags  : {out}   (read-only: nothing is changed here)\n")

    bot, flags, errors = start_bot(cfg, args.headed), [], []
    n_emp_bad = n_checked = 0
    try:
        base_start = start
        for store in stores:
            # never check days before this store was ours
            start = max(base_start, C.store_floor(cfg, store))
            if start > end:
                continue
            try:
                fresh = PC.fresh_range_hours(bot, store, start, end,
                                             attempts=attempts)
            except Exception as e:                                   # noqa
                errors.append((store, f"{start}..{end}", str(e).splitlines()[0]))
                print(f"Store {store}  SKIPPED ({str(e).splitlines()[0]})")
                continue
            dbv = PC.db_range_hours(conn, store, start, end)
            people, tot = PC.compare_totals(fresh, dbv, emp_tol)
            n_checked += len(set(fresh) | set(dbv))
            head = (f"Store {store}  payroll {tot['payroll']:.2f}h vs db "
                    f"{tot['db']:.2f}h ({tot['payroll']-tot['db']:+.2f}h)  "
                    f"{len(fresh)} employee(s)")
            if not people:
                print(head + "   OK")
                continue
            print(head + f"   {len(people)} employee(s) differ")
            n_emp_bad += len(people)

            # ---- level 2: only the employees who disagree ----
            try:
                pos_days = PC.fresh_employee_days(bot, people)
            except Exception as e:                                   # noqa
                errors.append((store, f"{start}..{end}",
                               f"detail pages failed: {str(e).splitlines()[0]}"))
                print(f"     SKIPPED detail ({str(e).splitlines()[0]})")
                continue

            for p in people:
                tag = ""
                if p["only"] == "db":
                    tag = "  (not on the payroll report)"
                elif p["only"] == "payroll":
                    tag = "  (not in the DB time card)"
                print(f"  {p['name']:24} payroll {p['payroll']:8.2f} "
                      f"db {p['db']:8.2f}  {p['diff']:+7.2f}{tag}")
                pd = pos_days.get(p["key"])
                if pd is None:
                    errors.append((store, p["name"],
                                   "no payroll detail page - employee total "
                                   "differs but the days were NOT checked"))
                    print("       ! detail page unavailable - days NOT checked")
                    # still record the employee-level disagreement
                    flags.append(C.make_flag(
                        "payroll_employee", store, start.isoformat(),
                        "payroll_employee", p["name"], p["db"], p["payroll"],
                        p["diff"], "employee total differs; detail unavailable"))
                    continue
                dd = PC.db_employee_days(conn, store, p["name"], start, end)
                diffs = PC.compare_days(pd, dd, day_tol, start, end)
                if not diffs:
                    flags.append(C.make_flag(
                        "payroll_employee", store, start.isoformat(),
                        "payroll_employee", p["name"], p["db"], p["payroll"],
                        p["diff"],
                        "employee total differs but every day agrees - "
                        "check rounding or a duplicate payroll row"))
                    print("       every day agrees - totals differ anyway")
                    continue
                for d in diffs:
                    print(f"       {d['biz_date']}  db={d['db']:.2f} "
                          f"pos={d['pos']:.2f}  {d['diff']:+.2f}  {d['note']}")
                    # payroll_day, not time_card: the correct number is right
                    # here from the payroll detail, so fix.py writes it
                    # directly. Re-pulling the time card would be circular -
                    # the time card is what payroll just contradicted.
                    flags.append(C.make_flag(
                        "payroll_day", store, d["biz_date"], "payroll_day",
                        p["name"], d["db"], d["pos"], d["diff"], d["note"]))
            C.write_flags(out, flags)
    finally:
        bot.close()
        conn.close()

    finish(flags, out, "payroll", errors)
    day_flags = [f for f in flags if f["report_key"] == "payroll_day"]
    print(f"\n{n_checked} employee(s) checked; {n_emp_bad} differ; "
          f"{len(day_flags)} employee-day(s) need fixing.")
    if day_flags:
        print("These are repaired from the payroll figures already "
              "collected -\nno re-scrape, and the time card is "
              "overwritten rather than trusted.")
    offer_repull(flags, out, args)


# ==========================================================================
# verify db (internal consistency - no browser)
# ==========================================================================
def cmd_db(args, cfg):
    """Cross-checks that need no browser - internal agreement between tables."""
    conn = open_db(cfg)
    out = args.out or os.path.join(C.flags_dir(), "flags_consistency.csv")
    q = conn.execute
    flags = []
    add = lambda rk, st, dt, sec, note, dv="", lv="": flags.append(
        C.make_flag(rk, st, dt, sec, "*", dv, lv, "", note))

    # card sales + tips must equal the card total the payments section gave
    for st, dt, tot, sale, tip in q("""SELECT store, biz_date, cc_total, cc_sales, cc_tips
        FROM sales_daily WHERE cc_total IS NOT NULL AND cc_sales IS NOT NULL
          AND ABS(cc_total - (COALESCE(cc_sales,0)+COALESCE(cc_tips,0))) > 0.05"""):
        add("store_sales", st, dt, "cc_total",
            f"cc_total {tot} != sales {sale} + tips {tip}", tot,
            round((sale or 0)+(tip or 0), 2))

    # third party aggregate vs the individual delivery orders
    for st, dt, agg, det in q("""SELECT s.store, s.biz_date, ROUND(s.third_party,2),
               ROUND(COALESCE(t.s,0),2) FROM sales_daily s
        LEFT JOIN (SELECT store, biz_date, SUM(total) s FROM third_party_txn
                   GROUP BY store, biz_date) t
          ON t.store=s.store AND t.biz_date=s.biz_date
        WHERE s.third_party IS NOT NULL AND ABS(s.third_party-COALESCE(t.s,0)) > 0.05"""):
        add("third_party", st, dt, "third_party_txn",
            f"aggregate {agg} vs order detail {det}", agg, det)

    # product mix revenue should be in the region of the day's gross sales
    for st, dt, gross, rev in q("""SELECT s.store, s.biz_date, s.gross_sales,
               COALESCE(pm.r,0) FROM sales_daily s
        LEFT JOIN (SELECT store, biz_date, SUM(revenue) r FROM product_mix
                   GROUP BY store, biz_date) pm
          ON pm.store=s.store AND pm.biz_date=s.biz_date
        WHERE s.gross_sales > 50 AND COALESCE(pm.r,0) < s.gross_sales * 0.5"""):
        add("product_mix", st, dt, "product_mix",
            f"PMIX revenue {round(rev,2)} vs gross {round(gross,2)}",
            round(rev, 2), round(gross, 2))

    # a day with labor hours but no time card rows
    for st, dt, lh in q("""SELECT s.store, s.biz_date, s.labor_hours FROM sales_daily s
        WHERE s.labor_hours > 0 AND NOT EXISTS (SELECT 1 FROM time_card t
              WHERE t.store=s.store AND t.biz_date=s.biz_date)"""):
        add("time_card", st, dt, "time_card",
            f"labor shows {lh}h but there are no time card rows", lh, 0)

    # logged ok but the day is actually blank
    for st, dt in q("""SELECT sr.store, sr.biz_date FROM scrape_runs sr
        WHERE sr.report='store_sales' AND sr.status='ok'
          AND NOT EXISTS (SELECT 1 FROM sales_daily s WHERE s.store=sr.store
                          AND s.biz_date=sr.biz_date AND s.net_sales IS NOT NULL)"""):
        add("store_sales", st, dt, "sales_daily", "logged ok but the day is blank")

    conn.close()
    finish(flags, out, "consistency")


# ==========================================================================
def main():
    ap = argparse.ArgumentParser(
        description="Verify flexepos.db",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("what", choices=["sales", "payroll", "db"],
                    help="which verification to run")
    ap.add_argument("--config", default=None)
    ap.add_argument("--store")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--out")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--complete-weeks-only", action="store_true")
    ap.add_argument("--weeks", type=int, default=1,
                    help="sales: how many recent complete weeks to check "
                         "(default 1 = last week; 0 = everything). Weeks older "
                         "than last week are pulled day by day. Ignored with "
                         "--start.")
    # payroll-only options
    ap.add_argument("--yes", action="store_true",
                    help="payroll: fix flagged days without prompting")
    ap.add_argument("--no-repull", action="store_true",
                    help="payroll: never offer to fix, just report")
    args = ap.parse_args()
    cfg = C.load_cfg(args.config)
    {"sales": cmd_sales, "payroll": cmd_payroll, "db": cmd_db}[args.what](args, cfg)


if __name__ == "__main__":
    main()
