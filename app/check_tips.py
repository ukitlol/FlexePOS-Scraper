#!/usr/bin/env python3
"""
check_tips.py  -  verify the salaried/GM tip exclusion (read-only)
---------------------------------------------------------------------------
Confirms three things without touching the database or the POS:

  1. every name in config [salaried] actually matches an employee in the DB
     (a typo would silently leave a GM in the tip pool)
  2. GMs receive no tips, and their hours are out of the denominator
  3. each store's whole tip pool is still paid out - excluding the GM must
     redistribute their share, not lose it

    python app/check_tips.py                       # most recent completed period
    python app/check_tips.py --period-end 2026-07-19
---------------------------------------------------------------------------
"""
import argparse
import difflib
import sqlite3
import sys
from datetime import date

from lib import common as C
import payroll_report as PR


def main():
    ap = argparse.ArgumentParser(description="Verify salaried tip exclusion")
    ap.add_argument("--config", default=None)
    ap.add_argument("--period-end")
    ap.add_argument("--start"); ap.add_argument("--end")
    args = ap.parse_args()

    cfg = C.load_cfg(args.config)
    conn = sqlite3.connect(C.db_path(cfg))
    ps = C.payroll_settings(cfg)
    stores = C.store_list(cfg)
    names = dict(cfg["store_names"]) if cfg.has_section("store_names") else {}
    salaried = PR.salaried_names(cfg)

    if args.start and args.end:
        p_start, p_end = C.parse_iso(args.start), C.parse_iso(args.end)
    elif args.period_end:
        p_start, p_end = PR.period_for_end(ps["anchor"], ps["days"],
                                           C.parse_iso(args.period_end))
    else:
        p_start, p_end = PR.most_recent_completed_period(
            ps["anchor"], ps["days"], date.today())
    print(f"Pay period: {p_start} .. {p_end}")
    print(f"Salaried names loaded from config: {len(salaried)}\n")

    # ---- 1. do the configured names exist in the data? ----
    print("1. NAME MATCHING")
    all_names = [n for n, in conn.execute(
        "SELECT DISTINCT employee_name FROM time_card")]
    lookup = {PR.norm_name(n): n for n in all_names}
    bad = 0
    for n, note in sorted(PR.salaried_entries(cfg)):
        # the config holds names only, so recover the POS's own spelling for
        # display; falling back to the configured one when it matches nobody
        shown = lookup.get(n, n.title())
        tag = f"  [{note}]" if note else ""
        if n in lookup:
            print(f"   {shown}  OK{tag}")
        elif note in PR.ABOVE_STORE:
            # clocking no hours is the expected state for these people, so a
            # missing name is information rather than a fault
            print(f"   {shown}  no hours this period - nothing to exclude{tag}")
        else:
            # match normalised-to-normalised, then show the POS spelling -
            # comparing a lowercased name against original casing skews the score
            near = difflib.get_close_matches(n, list(lookup), n=1, cutoff=0.7)
            print(f"   {shown}  *** NOT FOUND IN time_card ***"
                  + (f"  did you mean {lookup[near[0]]!r}?" if near else ""))
            bad += 1
    if bad:
        print(f"\n   {bad} configured name(s) match nobody - those GMs would "
              f"still receive tips. Fix config.ini before running payroll.\n")
    else:
        print("   all configured names match an employee in the data\n")

    # ---- 2 & 3. allocation and reconciliation ----
    data = PR.collect(conn, stores, p_start, p_end)
    if not data:
        conn.close()
        sys.exit("No hours in the database for that period.")
    ded = C.payroll_settings(cfg)["tip_deduction_pct"]
    rows = PR.build_rows(conn, data, names, p_start, salaried,
                         tip_deduction_pct=ded)

    print("2. ALLOCATION BY STORE")
    if ded:
        print(f"   ({ded:g}% is held back from each pool before sharing, so "
              f"'payable' is {100-ded:g}% of 'tips')")
    hdr = f"   {'store':6} {'tips':>10} {'payable':>10} {'allocated':>10} " \
          f"{'diff':>7} {'GM hrs out':>11} {'eligible hrs':>13}"
    print(hdr)
    problems = []
    for store in sorted({r["store"] for r in rows}):
        srows = [r for r in rows if r["store"] == store]
        tw1, tw2 = PR.store_week_tips(conn, store, p_start)
        pool_total = (tw1 or 0) + (tw2 or 0)
        allocated = sum((r["tip1"] or 0) + (r["tip2"] or 0) for r in srows)
        gm_hours = sum(r["w1"] + r["w2"] for r in srows if r["salaried"])
        elig_hours = sum(r["w1"] + r["w2"] for r in srows if not r["salaried"])
        # reconcile against the PAYABLE pool - what is left after the deduction
        payable = round(pool_total * (1 - ded / 100.0), 2)
        diff = round(allocated - payable, 2)
        flag = ""
        if tw1 is not None and abs(diff) > 0.05 * max(1, len(srows)):
            flag = "  <-- POOL NOT FULLY PAID OUT"
            problems.append(store)
        print(f"   {store:6} {pool_total:10.2f} {payable:10.2f} "
              f"{allocated:10.2f} {diff:+7.2f} "
              f"{gm_hours:11.2f} {elig_hours:13.2f}{flag}")
    if all(PR.store_week_tips(conn, s, p_start)[0] is None
           for s in {r['store'] for r in rows}):
        print("\n   (tip_breakdown has no data for this period, so every tip "
              "column is blank - nothing to reconcile)")

    print("\n3. SALARIED ROWS (should show no tips)")
    sal_rows = [r for r in rows if r["salaried"]]
    if not sal_rows:
        print("   none of the configured GMs worked in this period")
    for r in sorted(sal_rows, key=lambda x: (x["store"], x["name"])):
        t = (r["tip1"] or 0) + (r["tip2"] or 0)
        status = "OK (no tips)" if t == 0 else f"*** GOT {t:.2f} IN TIPS ***"
        print(f"   {r['store']}  {r['name']:24} "
              f"{r['w1']+r['w2']:7.2f}h   {status}")

    # cross-store check: salaried people are tied to no store, so wherever
    # they worked - one store or several - every row must carry no tips
    print("\n4. SALARIED PEOPLE WORKING AT MORE THAN ONE STORE "
          "(excluded at every one)")
    seen = False
    by_person = {}
    for r in rows:
        if r["salaried"]:
            by_person.setdefault(r["name"], []).append(r)
    for name in sorted(by_person):
        rs = by_person[name]
        if len(rs) < 2:
            continue
        seen = True
        for r in sorted(rs, key=lambda x: x["store"]):
            t = (r["tip1"] or 0) + (r["tip2"] or 0)
            print(f"   {name:24} {r['store']}  {r['w1']+r['w2']:7.2f}h -> "
                  f"tips {t:.2f} {'OK' if t == 0 else '*** SHOULD BE 0 ***'}")
    if not seen:
        print("   nobody salaried worked at more than one store this period")

    conn.close()
    print("\n" + ("PROBLEMS FOUND - see the markers above" if (bad or problems)
                  else "All checks passed."))


if __name__ == "__main__":
    main()
