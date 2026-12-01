#!/usr/bin/env python3
"""
roster.py  -  refresh the employee roster and IDs
---------------------------------------------------------------------------
Scrapes Administration > Employee Maintenance into the `employees` table and
stamps the IDs onto the time card.

    python app/roster.py                       # all stores, then link time_card
    python app/roster.py --store 5130
    python app/roster.py --link-only           # no scraping, just re-link IDs
    python app/roster.py --dates               # start dates for EVERYONE too
                                           # (one request per person - slow)

One request per store for the list, which is cheap. Termination dates live on
each person's DETAIL page - one request per person - so those are fetched only
for staff who are not Active, since nobody else can have one. --dates widens
that to everyone (start dates included) at the cost of a request each.

The roster is a snapshot: `captured_on` records the day it was taken.
---------------------------------------------------------------------------
"""
import argparse
import csv
import os
import sqlite3
import time
from datetime import date

from lib import common as C
from lib import employees as E


def main():
    ap = argparse.ArgumentParser(description="Refresh the employee roster")
    ap.add_argument("--config", default=None)
    ap.add_argument("--store")
    ap.add_argument("--mode", default="Active",
                    choices=["All", "Active", "Terminated"],
                    help="the page's 'Search for:' dropdown (default Active - "
                         "that view is what the POS treats as current staff)")
    ap.add_argument("--no-second-pass", action="store_true",
                    help="skip the 'All Employees' pass that picks up anyone "
                         "with hours the Active search missed")
    ap.add_argument("--keep-unworked", action="store_true",
                    help="keep roster rows for people with no hours in the "
                         "data (default drops them - they inflate headcount)")
    ap.add_argument("--no-dedupe", action="store_true",
                    help="keep duplicate rows (rehires, multi-store people)")
    ap.add_argument("--no-prune", action="store_true",
                    help="keep roster rows the latest search didn't return")
    ap.add_argument("--link-only", action="store_true",
                    help="skip scraping; just re-link time_card IDs")
    ap.add_argument("--dates", action="store_true",
                    help="fetch termination dates for EVERYONE, not just "
                         "non-active staff (one request per person - slow)")
    ap.add_argument("--start-dates", action="store_true",
                    help="derive each person's start date from the FIRST DAY "
                         "THEY WORKED, scanning payroll back to history_start "
                         "(config, default 2022-01-01)")
    ap.add_argument("--overwrite-start-dates", action="store_true",
                    help="with --start-dates: replace a start date even when "
                         "the stored one is already earlier")
    ap.add_argument("--no-rates", action="store_true",
                    help="skip reading pay rates from the detail pages")
    ap.add_argument("--no-dates", action="store_true",
                    help="skip date lookups entirely")
    ap.add_argument("--headed", action="store_true")
    args = ap.parse_args()

    cfg = C.load_cfg(args.config)
    conn = sqlite3.connect(C.db_path(cfg))
    E.init(conn)
    stores = [args.store] if args.store else C.store_list(cfg)

    if args.link_only:
        n, unmatched = E.link_timecard_ids(conn, args.store)
        print(f"Linked {n} time_card row(s) to roster IDs.")
        if unmatched:
            print(f"{len(unmatched)} time card name(s) are not on the roster:")
            for u in unmatched[:20]:
                print("   ", u)
        conn.close()
        return

    from lib.scraper import Flexepos
    fx = cfg["flexepos"]
    bot = Flexepos(fx.get("base_url"), fx.get("username"), fx.get("password"),
                   headless=not args.headed)
    delay = float(cfg["run"].get("delay_seconds", "1.0"))
    total = 0
    try:
        bot.start()
        print("Logging in ...")
        bot.login()
        # anyone who worked since the data starts is kept even if they no
        # longer show up under 'Active' - the absentee check needs them
        # "has hours" means ANY hours we hold, not hours since the configured
        # start_date: the time card window reaches back before it, and someone
        # whose only shifts are in that earlier stretch is still real.
        since = None
        rng = conn.execute("SELECT MIN(biz_date), MAX(biz_date) "
                           "FROM time_card").fetchone()
        span = f"{rng[0]} .. {rng[1]}" if rng and rng[0] else "no time card yet"
        print(f"\nRoster ({args.mode}) - one request per store")
        if not args.no_prune:
            print(f"  (rows the search no longer returns are removed, unless "
                  f"the person has hours in the time card: {span})")
        removed_all = kept_all = 0
        for st in stores:
            try:
                n, seen = E.capture_store(bot, conn, st, mode=args.mode)
                total += n
                msg = f"  {st}: {n} employee(s)"
                # people who left but still have hours in our data need a row
                # too, or they get no employee number
                if args.mode == "Active" and not args.no_second_pass:
                    tn, tseen = E.capture_worked_missing(bot, conn, st, since)
                    if tn:
                        msg += f" + {tn} non-active with hours"
                        total += tn
                    seen |= tseen
                    time.sleep(delay)
                if not args.no_prune and seen:
                    rm, kp = E.prune_store(conn, st, seen, worked_since=since)
                    removed_all += rm; kept_all += kp
                    if rm or kp:
                        msg += f"   (pruned {rm}"
                        msg += f", kept {kp} ex-staff with hours)" if kp else ")"
                print(msg)
            except Exception as e:                                   # noqa
                print(f"  {st}: FAILED {str(e).splitlines()[0]}")
            time.sleep(delay)
        if removed_all or kept_all:
            print(f"\n  removed {removed_all} stale row(s); kept {kept_all} "
                  f"former employee(s) who have hours")

        # one row per person: drop superseded rehire rows, and keep a
        # multi-store person only at their home store
        if not args.no_dedupe:
            rt, ro, notes = E.dedupe_roster(conn, args.store)
            if rt or ro:
                print(f"\nDeduplicated: dropped {rt} superseded row(s) "
                      f"(rehires/terminated) and {ro} row(s) at "
                      f"non-home stores.")
                for n in notes:
                    print(f"   {n}")

        # ---- headcount: the roster is the people behind the time card ----
        if not args.keep_unworked:
            nd, dropped = E.drop_without_hours(conn, since, args.store)
            if nd:
                print(f"\nDropped {nd} roster row(s) with no hours at all "
                      f"({span}) - they inflate headcount:")
                by_store = {}
                for st, nm in dropped:
                    by_store.setdefault(st, []).append(nm)
                for st in sorted(by_store):
                    names = by_store[st]
                    print(f"   {st}: {len(names)}  " + ", ".join(names[:4])
                          + (" ..." if len(names) > 4 else ""))

        # ---- start / termination dates -------------------------------------
        # These only exist on each person's detail page - one request each - so
        # by default we fetch them ONLY for people who are not Active. They are
        # the ones who can have a termination date, and there are usually a
        # handful. --dates does everyone (start dates too), --no-dates skips it.
        if not args.no_dates:
            q = ("SELECT employee_id, employee_name, store, detail_href "
                 "FROM employees WHERE detail_href IS NOT NULL "
                 "AND (start_date = '' OR start_date IS NULL)")
            if not args.dates:
                q += " AND LOWER(COALESCE(status,'')) != 'active'"
            if args.store:
                q += f" AND store = '{args.store}'"
            rows = conn.execute(q).fetchall()
            if rows:
                scope = "everyone" if args.dates else "non-active staff"
                print(f"\nDates ({scope}) - one detail page each, "
                      f"{len(rows)} to fetch:")
                for i, (eid, nm, st, href) in enumerate(rows, 1):
                    try:
                        jobs = E.fetch_jobs(bot, conn, eid, nm, href, store=st)
                        mine = [j for j in jobs if j["store"] == str(st)]
                        if mine:
                            j = mine[-1]
                            print(f"  [{i}/{len(rows)}] {st} {nm}: "
                                  f"started {j['start_date'] or '?'}"
                                  + (f", ended {j['termination_date']}"
                                     if j["termination_date"] else ", still open"))
                        else:
                            print(f"  [{i}/{len(rows)}] {st} {nm}: "
                                  f"no assignment listed for this store")
                    except Exception as e:                           # noqa
                        print(f"  [{i}/{len(rows)}] {st} {nm}: FAILED "
                              f"{str(e).splitlines()[0]}")
                    time.sleep(delay)

        # ---- pay rates: everyone's detail page, read in the background -----
        # ~1s a page, 6 at a time, so the whole roster takes about a minute.
        # Feeds paylocity_check.py.
        if not args.no_rates:
            print("\nPay rates - reading every employee's detail page ...")
            t0 = time.time()
            n, bad, late = E.capture_pay_rates(bot, conn, args.store)
            print(f"  {n} rate(s) recorded in {time.time() - t0:.0f}s"
                  + (f"; {len(bad)} page(s) could not be read" if bad else ""))
            for st, nm in bad[:10]:
                print(f"     {st}  {nm}")
            # a job END DATE before the person's last shift hides real hours
            # from the Payroll screen - written for review, never changed here
            out = os.path.join(C.flags_dir(), "flags_terminations.csv")
            with open(out, "w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=["store", "name", "ended",
                                   "last_worked", "days_after", "hours_after"])
                w.writeheader()
                w.writerows(late)
            if late:
                print(f"\n  *** {len(late)} job(s) END BEFORE the person's last "
                      f"shift - Flexepos hides those hours from Payroll. Fix the "
                      f"end date in Flexepos: ***")
                for x in late:
                    print(f"     {x['store']}  {x['name']:26} ended {x['ended']}, "
                          f"worked to {x['last_worked']} ({x['days_after']} days, "
                          f"{x['hours_after']} h after)")
                print(f"  (saved in {out})")
            else:
                print("  termination dates: none end before the last shift worked")

        # ---- start dates from the first day actually worked -----------------
        # The assignment record and the hours disagree often enough that the
        # worked day is the one to trust: it is the date the person was
        # demonstrably on the clock.
        #
        # Runs LAST on purpose. fetch_jobs above locates a person's row BY its
        # assignment start_date, so rewriting that column first would stop it
        # finding the row and silently drop the termination date.
        if args.start_dates:
            hs = C.parse_iso(cfg["run"].get("history_start", "2022-01-01"))
            he = date.today()
            print(f"\nStart dates from first day worked ({hs} .. {he})")
            print("  one payroll pull per store across the whole history, then "
                  "one\n  detail page per employee - this is the slow pass")
            tot_upd = 0
            for st in stores:
                try:
                    found = E.first_worked_dates(bot, st, hs, he)
                except Exception as e:                               # noqa
                    print(f"  {st}: FAILED {str(e).splitlines()[0]}")
                    continue
                n, changed = E.apply_start_dates(
                    conn, st, found, overwrite=args.overwrite_start_dates)
                tot_upd += n
                print(f"  {st}: {len(found)} employee(s) with worked history, "
                      f"{n} start date(s) set")
                for nm, old, new in changed[:5]:
                    print(f"      {nm:24} {old} -> {new}")
                if len(changed) > 5:
                    print(f"      ... and {len(changed)-5} more")
                time.sleep(delay)
            print(f"\n  {tot_upd} start date(s) updated in total")
    finally:
        bot.close()

    n, unmatched = E.link_timecard_ids(conn, args.store)
    print(f"\n{total} roster row(s) recorded.")
    print(f"Linked {n} time_card row(s) to roster IDs.")
    if unmatched:
        import difflib
        roster_names = [x[0] for x in conn.execute(
            "SELECT DISTINCT employee_name FROM employees")]
        print(f"\n{len(unmatched)} time card name(s) are NOT on the roster "
              f"(no ID stamped):")
        renames = []
        for u in unmatched[:20]:
            tc_name = u.split(" ", 1)[1] if " " in u else u
            near = difflib.get_close_matches(tc_name, roster_names, n=1, cutoff=0.85)
            if near:
                renames.append((u, near[0]))
                print(f"    {u}   <- roster has {near[0]!r}: looks RENAMED")
            else:
                print(f"    {u}")
        if len(unmatched) > 20:
            print(f"    ... and {len(unmatched)-20} more")
        if renames:
            print("\n  A rename in Flexepos leaves the OLD name on the stored time")
            print("  card. Re-capture those days and the POS will write the new")
            print("  name over it:")
            for u, _new in renames:
                st = u.split(" ", 1)[0]
                rng = conn.execute(
                    "SELECT MIN(biz_date), MAX(biz_date) FROM time_card "
                    "WHERE store=? AND employee_name=?",
                    (st, u.split(" ", 1)[1])).fetchone()
                print(f"    python app/fix.py --timecard --store {st} "
                      f"--start {rng[0]} --end {rng[1]}")
            print("  Then re-run roster.py. Also check config.ini [salaried] - a")
            print("  renamed GM stops matching and would start receiving tips.")
    conn.close()


if __name__ == "__main__":
    main()
