#!/usr/bin/env python3
"""
run.py  -  Flexepos -> SQLite scraper (entry point)
---------------------------------------------------------------------------
Usage:
    python app/run.py                 # scrape everything in config.ini
    python app/run.py --test          # headed, first store + first date only
    python app/run.py --store 5003    # one store
    python app/run.py --date 2026-07-12
    python app/run.py --report store_sales
    python app/run.py --force         # re-scrape dates already marked ok

Config lives in config.ini (copy config.example.ini and fill it in).
---------------------------------------------------------------------------
"""
import argparse
import os
import re
import sqlite3
import sys
import time
from datetime import date, timedelta

from lib import backup
from lib import common as C
from lib import db
from lib import timecards
from lib.reports import REPORTS, report_by_key
from lib.scraper import Flexepos, StoreUnavailable



ERRDIR = os.path.join(C.DATA, "errors")
SCREENSHOT_DAYS = 30            # failure screenshots older than this are pruned


def _screenshot(bot, label):
    """Capture the page AT THE MOMENT of failure.

    Screenshots used to be taken after every retry pass had finished, of
    whatever page the browser happened to end on - so most of them were the
    same image filed under different names. One file per job label, replaced
    on each failure, so it always shows the most recent failure."""
    name = re.sub(r"[^0-9A-Za-z._-]+", "_", label) + ".png"
    try:
        bot.page.screenshot(path=os.path.join(ERRDIR, name))
    except Exception:                                                 # noqa
        pass


def _prune_screenshots():
    cutoff = time.time() - SCREENSHOT_DAYS * 86400
    n = 0
    for f in os.listdir(ERRDIR):
        p = os.path.join(ERRDIR, f)
        if f.lower().endswith(".png") and os.path.getmtime(p) < cutoff:
            try:
                os.remove(p)
                n += 1
            except OSError:
                pass
    return n


def run_job(bot, conn, job, tol, status_of, offline):
    """Attempt one unit of work once and record the outcome.

    A job is either a single (day, store, report) scrape or one store's
    windowed time card capture. Returns "ok", "empty" or "error":
      ok     - rows were written, or the page rendered empty and that is the
               genuine answer (a day with no deposits - see empty_is_genuine)
      empty  - the page rendered but produced no rows where some were expected
      error  - the pull raised; includes the POS saying it cannot reach the
               store, in which case the store goes into `offline` and the rest
               of its jobs this pass are deferred instead of each timing out

    The result is logged to scrape_runs immediately, so an interrupted run
    still leaves an accurate record. log_run upserts, so a later retry pass
    overwrites a failure with "ok" when it succeeds.
    """
    label = job["label"]
    if job["kind"] == "report":
        report, store, iso = job["report"], job["store"], job["iso"]
        data = None
        try:
            data = bot.run_report(report, store, job["mdy"], job["mdy"])
            rows = db.write_report(conn, report, data, store, iso)
            why = "" if rows else "page rendered no rows"
        except StoreUnavailable as e:
            rows, why = None, str(e).splitlines()[0]
            offline.add(store)
        except Exception as e:                                    # noqa
            rows, why = None, str(e).splitlines()[0]
        status = "ok" if rows else ("empty" if rows == 0 else "error")
        if status == "empty" and db.empty_is_genuine(conn, report, data, store, iso):
            status, why = "ok", ""
        db.log_run(conn, store, iso, report.key, status, rows or 0, why or None)
        print(f"  {'ok   ' if status == 'ok' else status.upper():5} {label}"
              + (f"  ({rows} rows)" if status == "ok" else f": {why}"))
    else:                                                          # timecard
        store, start, end = job["store"], job["start"], job["end"]
        try:
            fresh, drops = timecards.capture(bot, conn, store, start, end,
                                             floor=job.get("floor"),
                                             write=True, tolerance=tol,
                                             weeks=job.get("weeks", 4))
            why = "" if fresh else "time card returned no rows"
        except StoreUnavailable as e:
            fresh, drops, why = None, [], str(e).splitlines()[0]
            offline.add(store)
        except Exception as e:                                    # noqa
            fresh, drops, why = None, [], str(e).splitlines()[0]
        status = "ok" if fresh else ("empty" if fresh is not None else "error")
        if status == "ok":
            for d in sorted({k[0] for k in fresh}):
                db.log_run(conn, store, d, "time_card", "ok",
                           sum(1 for k in fresh if k[0] == d))
            print(f"  ok    {label}  ({len(fresh)} employee-days, "
                  f"{len(drops)} were missing/wrong before)")
        else:
            db.log_run(conn, store, end.isoformat(), "time_card",
                       status, 0, why)
            print(f"  {status.upper():5} {label}: {why}")

    if status != "ok":
        _screenshot(bot, label)
    status_of[label] = status
    return status


def main():
    ap = argparse.ArgumentParser(description="Flexepos -> SQLite scraper")
    ap.add_argument("--config", default=None)
    ap.add_argument("--test", action="store_true",
                    help="headed run, first store + first date, all reports")
    ap.add_argument("--force", action="store_true",
                    help="re-scrape even if already logged ok")
    ap.add_argument("--headed", action="store_true", help="show the browser")
    ap.add_argument("--store", help="limit to a single store number")
    ap.add_argument("--date", help="limit to a single date (YYYY-MM-DD)")
    ap.add_argument("--start", help="first date of an explicit range (YYYY-MM-DD)")
    ap.add_argument("--end", help="last date of an explicit range (YYYY-MM-DD)")
    ap.add_argument("--no-timecard", action="store_true",
                    help="skip the time card. Its window always reaches back to "
                         "a Monday at least 2 weeks earlier, so a short "
                         "historical range would otherwise pull (and store) "
                         "older weeks too.")
    ap.add_argument("--report", help="limit to a single report key")
    ap.add_argument("--backfill", action="store_true",
                    help="use the full start_date..end_date range from config "
                         "instead of the rolling 'days_back' window")
    args = ap.parse_args()

    cfg = C.load_cfg(args.config)
    fx = cfg["flexepos"]
    run = cfg["run"]

    base_url = fx.get("base_url", "https://fms.flexepos.com/FlexeposWeb/")
    username = fx.get("username")
    password = fx.get("password")
    if not username or not password:
        sys.exit("username/password missing in config.ini [flexepos]")

    db_path = C.db_path(cfg)
    stores = C.store_list(cfg)
    days_back = int((run.get("days_back", "0") or "0").strip() or 0)
    cfg_start = C.parse_iso(run.get("start_date", "yesterday"))
    cfg_end = C.parse_iso(run.get("end_date", "yesterday"))
    delay = float(run.get("delay_seconds", "1.0"))
    headless = run.getboolean("headless", fallback=True)
    ps = C.payroll_settings(cfg)
    tol = ps["hours_tolerance"]
    tc_weeks = ps["timecard_weeks"]
    attempts = max(1, int(run.get("max_attempts", "3")))

    reports = list(REPORTS)
    rep_filter = args.report or run.get("reports", "all")
    if rep_filter and rep_filter != "all":
        reports = [report_by_key(k.strip()) for k in rep_filter.split(",")]

    # The time card is NOT scraped per day: a narrow pull drops transfer
    # employees (and their hours). It's captured separately, once per store,
    # over the whole window in Monday-aligned 4-week chunks (see lib/timecards).
    do_timecard = (any(r.key == "time_card" for r in reports)
                   and not args.no_timecard)
    reports = [r for r in reports if r.key != "time_card"]
    # Payroll is pulled live by verify.py payroll but is never stored here;
    # the time card is the source of truth for hours.
    reports = [r for r in reports if r.persist]

    # ----- decide the date window -----
    if args.date:                       # explicit single day wins
        start = end = C.parse_iso(args.date)
    elif args.start or args.end:        # explicit range
        start = C.parse_iso(args.start or args.end)
        end = C.parse_iso(args.end or args.start)
    elif args.backfill:                 # full historical range from config
        start, end = cfg_start, cfg_end
    elif days_back > 0:                 # rolling window, NEVER includes today
        end = date.today() - timedelta(days=1)
        start = date.today() - timedelta(days=days_back)
    else:                               # fall back to config range
        start, end = cfg_start, cfg_end

    if args.store:
        stores = [args.store]
    if args.test:
        headless = False
        stores = stores[:1]
        start = end                     # single most-recent complete day
    if args.headed:
        headless = False

    if not stores:
        sys.exit("No stores configured. Set stores=... in config.ini [run]")

    dates = list(C.daterange(start, end))

    # Each store's first day: [store_added] date, else start_date. Days
    # before it belonged to the previous owner and are never pulled.
    added = C.store_added(cfg)
    floors = {s: C.store_floor(cfg, s) for s in stores}
    for s in added:
        if s not in stores and not args.store:
            print(f"NOTE: [store_added] lists {s}, which is not in [run] "
                  f"stores - it is ignored until it is added there.")
    rep_labels = [r.key for r in reports] + (
        [f"time_card ({tc_weeks}-week window)"] if do_timecard else [])
    print(f"Stores : {', '.join(stores)}")
    print(f"Dates  : {start} .. {end}  ({len(dates)} day(s))")
    print(f"Reports: {', '.join(rep_labels)}")
    print(f"DB     : {db_path}")
    print(f"Browser: {'headed' if not headless else 'headless'}\n")

    # one restore point per day, before anything is rewritten
    snap = backup.daily(cfg)
    if snap:
        print(f"Backup : {os.path.relpath(snap, C.ROOT)}")

    conn = sqlite3.connect(db_path)
    db.init_db(conn)

    # Days a newly added store is still missing (rolling runs only; an
    # explicit --date/--start/--backfill does exactly what it is told).
    catchup = {}
    if not (args.date or args.start or args.end or args.backfill or args.test):
        last = date.today() - timedelta(days=1)
        for s in stores:
            if s not in added:
                continue
            have = {r[0] for r in conn.execute(
                "SELECT biz_date FROM sales_daily WHERE store=?", (s,))}
            catchup[s] = [d for d in C.daterange(floors[s], last)
                          if d.isoformat() not in have and d not in dates]
    # A NEW store (no data yet) without a [store_added] date is NOT scraped
    # at all: even a rolling run would store the previous owner's last days
    # and weeks of time card. Only once the portfolio has data, so a first
    # ever backfill of an empty database still works.
    if conn.execute("SELECT 1 FROM sales_daily LIMIT 1").fetchone():
        undated = [s for s in stores if s not in added and not conn.execute(
            "SELECT 1 FROM sales_daily WHERE store=? LIMIT 1", (s,)).fetchone()]
        for s in undated:
            print(f"WARNING: store {s} is new (no data yet) and has no "
                  f"[store_added] date in config.ini, so it is SKIPPED.\n"
                  f"         Add  {s} = YYYY-MM-DD  (the day it became ours) "
                  f"and the next run backfills it from that day.")
        stores = [s for s in stores if s not in undated]

    os.makedirs(ERRDIR, exist_ok=True)
    pruned = _prune_screenshots()
    if pruned:
        print(f"(removed {pruned} failure screenshot(s) older than "
              f"{SCREENSHOT_DAYS} days)")

    bot = Flexepos(base_url, username, password, headless=headless)
    skip_count = 0
    pending = []            # jobs that failed and are queued for a later pass
    status_of = {}          # job label -> final "ok" / "empty" / "error"
    offline = set()         # stores the POS could not reach during this pass
    ever_offline = set()
    try:
        bot.start()
        print("Logging in ...")
        bot.login()
        print("Logged in.\n")

        # ---------------- pass 1: everything ----------------
        for d in dates:
            iso = d.isoformat()
            day_mdy = d.strftime("%m/%d/%Y")
            for store in stores:
                if d < floors[store]:
                    continue            # before this store was ours
                for report in reports:
                    if not args.force and db.already_ok(conn, store, iso, report.key):
                        skip_count += 1
                        print(f"  skip  {iso} store {store} {report.key} (already ok)")
                        continue
                    job = {"kind": "report", "report": report, "store": store,
                           "iso": iso, "mdy": day_mdy,
                           "label": f"{iso} store {store} {report.key}"}
                    if store in offline:        # already known unreachable
                        pending.append(job)
                        continue
                    if run_job(bot, conn, job, tol, status_of, offline) != "ok":
                        pending.append(job)
                    time.sleep(delay)

        # ---- catch-up: a store added with a [store_added] date gets every
        # day from that date that has no sales row yet - so adding a store
        # backfills it from the day it became ours, and never earlier.
        for store in [s for s in stores if s in added]:
            missing = catchup.get(store, [])
            if not missing:
                continue
            print(f"\nCatch-up for store {store} (ours since {floors[store]}): "
                  f"{len(missing)} day(s) with no data")
            for d in missing:
                iso, day_mdy = d.isoformat(), d.strftime("%m/%d/%Y")
                for report in reports:
                    if db.already_ok(conn, store, iso, report.key):
                        continue
                    job = {"kind": "report", "report": report, "store": store,
                           "iso": iso, "mdy": day_mdy,
                           "label": f"{iso} store {store} {report.key}"}
                    if store in offline:
                        pending.append(job)
                        continue
                    if run_job(bot, conn, job, tol, status_of, offline) != "ok":
                        pending.append(job)
                    time.sleep(delay)

        # ----- time card: one windowed capture per store over [start, end] -----
        if do_timecard:
            # The time card is never pulled over the rolling window alone: a
            # narrow range makes Flexepos omit transfer/terminated employees.
            # Always at least `timecard_weeks` whole weeks, ending at the last
            # complete day, so a daily run also re-checks recent history.
            tc_start, tc_end = timecards.payroll_window(start, end, weeks=tc_weeks)
            print(f"\nTime card ({tc_weeks} whole weeks {tc_start}..{tc_end}, "
                  f"Monday-aligned, transfers included):")
            for store in stores:
                # a store being caught up gets its time card from its first day
                s_tc = min(tc_start, floors[store]) if catchup.get(store) \
                    else tc_start
                if tc_end < floors[store]:
                    continue
                job = {"kind": "timecard", "store": store,
                       "start": s_tc, "end": tc_end, "weeks": tc_weeks,
                       "floor": C.store_floor(cfg, store),
                       "label": f"{tc_start}..{tc_end} store {store} time_card"}
                if store in offline:
                    pending.append(job)
                    continue
                if run_job(bot, conn, job, tol, status_of, offline) != "ok":
                    pending.append(job)
                time.sleep(delay)

        # ---------------- passes 2..N: only what failed -----------------
        # Retries are deferred to whole extra passes rather than fired off
        # immediately, so a stuck report gets time (and a fresh session) to
        # recover - the same effect as re-running the script.
        for pass_no in range(2, attempts + 1):
            if not pending:
                break
            ever_offline |= offline
            offline = set()             # an unreachable store gets a new chance
            print(f"\n===== Retry pass {pass_no} of {attempts} - "
                  f"{len(pending)} item(s) that failed earlier =====")
            still = []
            for job in pending:
                if job["store"] in offline:
                    still.append(job)
                    continue
                if run_job(bot, conn, job, tol, status_of, offline) != "ok":
                    still.append(job)
                time.sleep(delay)
            recovered = len(pending) - len(still)
            print(f"  pass {pass_no}: recovered {recovered}, "
                  f"{len(still)} still failing")
            pending = still

        ever_offline |= offline
    finally:
        bot.close()
        conn.close()

    ok_count = sum(1 for s in status_of.values() if s == "ok")
    empty_count = sum(1 for s in status_of.values() if s == "empty")
    err_count = sum(1 for s in status_of.values() if s == "error")

    never = sum(1 for j in pending if j["label"] not in status_of)
    print(f"\nDone. ok={ok_count} skipped={skip_count} "
          f"empty={empty_count} errors={err_count}"
          + (f" not-attempted={never}" if never else ""))
    if ever_offline:
        print(f"The POS could not reach store(s) {', '.join(sorted(ever_offline))} "
              f"(its own error banner). Their remaining reports were deferred "
              f"rather than each timing out; the next run picks them up.")
    if bot.relogins:
        print(f"The Flexepos session expired {bot.relogins} time(s) during the "
              f"run and was renewed automatically.")
    if bot.restarts:
        print(f"The browser crashed or closed {bot.restarts} time(s) and was "
              f"restarted automatically.")
    if empty_count:
        print(f"{empty_count} report(s) still rendered nothing after {attempts} "
              f"attempts - logged 'empty', so the next run retries them "
              f"automatically. If a store/day is genuinely closed this is "
              f"expected; if not, the wide-range workaround may be needed.")
    if err_count:
        print("See data/errors for screenshots and the 'scrape_runs' "
              "table for messages. Re-run to retry just the failures.")


if __name__ == "__main__":
    main()
