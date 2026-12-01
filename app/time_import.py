#!/usr/bin/env python3
"""
time_import.py  -  build the Universal Time Import CSV
---------------------------------------------------------------------------
One row per employee per pay-code per store, no header:

    col A  employee number
    col B  always "E"
    col C  pay code: REG | OT | CCTIP
    col D  HOURS      - REG and OT only
    col E  AMOUNT ($) - CCTIP only
    col F  blank
    col G  blank
    col H  store number
    col I..P blank            (16 fields per line, matching the sample)

Note that D and E are different columns: REG/OT carry hours in D, CCTIP
carries dollars in E. That is how the reference export does it.

    python app/time_import.py                          # last completed pay period
    python app/time_import.py --period-end 2026-08-30
    python app/time_import.py --start 2026-08-17 --end 2026-08-30
    python app/time_import.py --compare "364586 -Universal_Time_Import 8.31(1).csv"

The numbers come from payroll_report.build_rows - the same function that fills
the payroll workbook - so this file and that workbook can never disagree. Tips
are therefore already net of [payroll] tip_deduction_pct.

Salaried GMs are LEFT OUT entirely (they are entered by hand); --include-salaried
puts their REG/OT back, though never CCTIP.

Someone who worked at more than one store in the period gets a line for EACH
store. Their overtime is worked out across all of them - a 25h + 25h week is 50
hours and owes 10 hours of OT, charged to the store where the clock passed 40.
---------------------------------------------------------------------------
"""
import argparse
import csv
import os
import sqlite3
import sys
from datetime import date

from lib import common as C
import payroll_report as PR

WIDTH = 16          # total fields per line
I_NUMBER, I_E, I_CODE, I_HOURS, I_AMOUNT, I_STORE = 0, 1, 2, 3, 4, 7
CODES = ("REG", "OT", "CCTIP")


def money(v):
    return f"{round(float(v or 0), 2):.2f}"


def build_rows(conn, cfg, stores, p_start, p_end, include_salaried_hours=False):
    """[(code, store, number, name, value)] ready to write, plus warnings."""
    names = dict(cfg["store_names"]) if cfg.has_section("store_names") else {}
    payc = C.payroll_settings(cfg)
    data = PR.collect(conn, stores, p_start, p_end)
    rows = PR.build_rows(conn, data, names, p_start, PR.salaried_names(cfg),
                         tip_deduction_pct=payc["tip_deduction_pct"],
                         p_end=p_end)
    out, missing = [], []
    for r in rows:
        num = (r.get("number") or "").strip()
        if r.get("salaried") and not include_salaried_hours:
            reg = ot = 0.0
        else:
            # week_split, not split_ot: overtime is allocated across every
            # store the person worked, so a transfer's OT is not lost
            w1r, w1o = PR.week_split(r, "w1")
            w2r, w2o = PR.week_split(r, "w2")
            reg, ot = round(w1r + w2r, 2), round(w1o + w2o, 2)
        tip = round((r.get("tip1") or 0) + (r.get("tip2") or 0), 2)
        wrote = False
        for code, val in (("REG", reg), ("OT", ot), ("CCTIP", tip)):
            if val:                      # no row for a code with nothing in it
                out.append((code, str(r["store"]), num, r["name"], val))
                wrote = True
        # only worth chasing a number for someone who is actually in the file
        if wrote and not num:
            missing.append((r["store"], r["name"]))
    # REG block, then OT, then CCTIP; store ascending, then employee number
    out.sort(key=lambda x: (CODES.index(x[0]), x[1],
                            int(x[2]) if x[2].isdigit() else 10**9, x[3]))
    return out, missing


def to_line(code, store, number, value):
    line = [""] * WIDTH
    line[I_NUMBER] = number
    line[I_E] = "E"
    line[I_CODE] = code
    line[I_AMOUNT if code == "CCTIP" else I_HOURS] = money(value)
    line[I_STORE] = store
    return line


def write_csv(path, rows):
    """Write, falling back to 'name (2).csv' if the file is open elsewhere."""
    target = path
    for attempt in range(2):
        try:
            with open(target, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh, lineterminator="\n")
                for code, store, number, _name, value in rows:
                    w.writerow(to_line(code, store, number, value))
            return target
        except PermissionError:
            if attempt:
                raise
            base, ext = os.path.splitext(path)
            target = f"{base} (2){ext}"
    return target


# --------------------------------------------------------------------------
# comparison against a reference export
# --------------------------------------------------------------------------
def read_reference(path):
    """{(code, store, number): value} from an existing Universal Time Import."""
    out = {}
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for raw in csv.reader(fh):
            if len(raw) <= I_STORE:
                continue
            code = (raw[I_CODE] or "").strip().upper()
            if code not in CODES:
                continue
            cell = raw[I_AMOUNT] if code == "CCTIP" else raw[I_HOURS]
            try:
                val = round(float(str(cell).replace(",", "").strip() or 0), 2)
            except ValueError:
                continue
            key = (code, (raw[I_STORE] or "").strip(),
                   (raw[I_NUMBER] or "").strip())
            out[key] = round(out.get(key, 0.0) + val, 2)
    return out


def compare(rows, ref_path, tol=0.01):
    mine = {}
    for code, store, number, _name, value in rows:
        k = (code, store, number)
        mine[k] = round(mine.get(k, 0.0) + round(float(value), 2), 2)
    theirs = read_reference(ref_path)
    names = {(c, s, n): nm for c, s, n, nm, _v in rows}

    only_mine = sorted(set(mine) - set(theirs))
    only_ref = sorted(set(theirs) - set(mine))
    differ = sorted(k for k in set(mine) & set(theirs)
                    if abs(mine[k] - theirs[k]) > tol)

    print(f"\nComparing against {os.path.basename(ref_path)}")
    print(f"  reference rows : {len(theirs)}")
    print(f"  generated rows : {len(mine)}")
    print(f"  matching       : {len(set(mine) & set(theirs)) - len(differ)}")
    print(f"  different value: {len(differ)}")
    print(f"  only generated : {len(only_mine)}")
    print(f"  only reference : {len(only_ref)}")

    def show(title, keys, fmt):
        if not keys:
            return
        print(f"\n  {title}")
        for k in keys[:15]:
            print("    " + fmt(k))
        if len(keys) > 15:
            print(f"    ... and {len(keys)-15} more")

    show("value differs (code store number: generated vs reference)", differ,
         lambda k: f"{k[0]:5} {k[1]} {k[2]:>6}  "
                   f"{mine[k]:>9.2f} vs {theirs[k]:>9.2f}  "
                   f"({mine[k]-theirs[k]:+.2f})  {names.get(k,'')}")
    show("in mine only", only_mine,
         lambda k: f"{k[0]:5} {k[1]} {k[2]:>6}  {mine[k]:>9.2f}  "
                   f"{names.get(k,'')}")
    show("in reference only", only_ref,
         lambda k: f"{k[0]:5} {k[1]} {k[2]:>6}  {theirs[k]:>9.2f}")

    ok = not (differ or only_mine or only_ref)
    print("\n  " + ("EXACT MATCH" if ok else
                    "differences above - check the pay period first "
                    "(--start/--end)"))
    return ok


def main():
    ap = argparse.ArgumentParser(description="Universal Time Import CSV")
    ap.add_argument("--config", default=None)
    ap.add_argument("--store")
    ap.add_argument("--start"); ap.add_argument("--end")
    ap.add_argument("--period-end")
    ap.add_argument("--out")
    ap.add_argument("--compare", metavar="FILE",
                    help="compare the generated rows against an existing "
                         "export instead of trusting them blind")
    ap.add_argument("--include-salaried", action="store_true",
                    help="also write REG/OT rows for salaried GMs. They are "
                         "left out by default - salaried staff are entered "
                         "by hand - and are never given CCTIP either way.")
    args = ap.parse_args()

    cfg = C.load_cfg(args.config)
    conn = sqlite3.connect(C.db_path(cfg))
    stores = [args.store] if args.store else C.store_list(cfg)
    payc = C.payroll_settings(cfg)

    if args.start and args.end:
        p_start, p_end = C.parse_iso(args.start), C.parse_iso(args.end)
    elif args.period_end:
        p_start, p_end = PR.period_for_end(payc["anchor"], payc["days"],
                                           C.parse_iso(args.period_end))
    else:
        p_start, p_end = PR.most_recent_completed_period(
            payc["anchor"], payc["days"], date.today())
    print(f"Pay period: {p_start} .. {p_end}")
    if not args.compare:
        print("NOTE: this file is built straight from the database WITHOUT "
              "checking it against\n      the POS. 'python app/payroll.py' verifies "
              "the period first and writes this\n      same CSV alongside the "
              "workbook - use that for anything you submit.\n")

    rows, missing = build_rows(conn, cfg, stores, p_start, p_end,
                               include_salaried_hours=args.include_salaried)
    conn.close()
    if not rows:
        sys.exit("No hours or tips for that period in the database.")

    counts = {c: sum(1 for r in rows if r[0] == c) for c in CODES}
    totals = {c: round(sum(r[4] for r in rows if r[0] == c), 2) for c in CODES}
    print(f"  REG   {counts['REG']:4} rows  {totals['REG']:>10,.2f} hours")
    print(f"  OT    {counts['OT']:4} rows  {totals['OT']:>10,.2f} hours")
    print(f"  CCTIP {counts['CCTIP']:4} rows  ${totals['CCTIP']:>9,.2f}")
    if payc["tip_deduction_pct"]:
        print(f"        (tips are net of {payc['tip_deduction_pct']:g}%, "
              f"same as the payroll workbook)")

    if args.compare:
        ref = args.compare
        if not os.path.isfile(ref):
            # look by name in the project folder, Reference/, and anywhere
            # under Payroll/ (exports are filed by year and type there)
            want = os.path.basename(ref)
            for base in (C.ROOT, C.REFERENCE_DIR, payc["output_dir"]):
                hit = None
                for dirpath, _dirs, files in os.walk(base):
                    if want in files:
                        hit = os.path.join(dirpath, want)
                        break
                    if base == C.ROOT:
                        break                  # the top level only
                if hit:
                    ref = hit
                    break
        if not os.path.isfile(ref):
            sys.exit(f"No such file: {args.compare}")
        ok = compare(rows, ref)
        sys.exit(0 if ok else 1)

    out = args.out or C.payroll_path(payc, "time_import", p_end)
    written = write_csv(out, rows)
    print(f"\nWrote {len(rows)} row(s) -> {written}")
    C.report_saved(written, out)

    if missing:
        print(f"\n{len(missing)} employee(s) have NO employee number - their "
              f"rows were written\nwith column A blank and will not import "
              f"until the roster is fixed:")
        for st, nm in missing[:15]:
            print(f"   {st}  {nm}")
        if len(missing) > 15:
            print(f"   ... and {len(missing)-15} more")
        print("   Try:  python app/roster.py")


if __name__ == "__main__":
    main()
