#!/usr/bin/env python3
"""
weekly_sales_labor.py  -  one-off weekly Net Sales / Labor Hours / Labor Cost
---------------------------------------------------------------------------
Pulls weekly totals straight from Flexepos for every store and writes them to
Excel. This is a REPORTING tool, not a scraper:

    *** IT NEVER WRITES TO flexepos.db ***

It doesn't even open the database. Every number in the workbook comes from a
fresh pull, including the stub weeks, so nothing depends on what happens to be
stored locally.

Default range is week ending 06/07/2026 through the current partial week:

    python app/weekly_sales_labor.py                       # all 18 stores
    python app/weekly_sales_labor.py --store 5003          # one store
    python app/weekly_sales_labor.py --first-week-end 2026-06-07 \
                                 --last-week-end 2026-08-02
    python app/weekly_sales_labor.py --headed              # watch it work

Weeks are Monday-Sunday and named by their ENDING (Sunday) date. One pull per
store-week - a whole week in a single request, which is both far faster than
day-by-day and more reliable (Flexepos renders wide ranges better than single
days). The current week is pulled only through the last COMPLETE day, since
today's numbers are still moving; the workbook says how many days each row
covers so a short week is never mistaken for a sales drop.

Failed pulls are retried in extra passes at the end of the run, the same way
run.py does it.
---------------------------------------------------------------------------
"""
import argparse
import os
import re
import sys
import time
from datetime import date, timedelta

from lib import common as C
from lib.reports import report_by_key

DATE_RE = re.compile(r"(\d{1,2}/\d{1,2}/\d{4})")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def section(report, key):
    for s in report.sections:
        if s.key == key:
            return s
    raise KeyError(key)


def col_index(sec, name):
    """Cell index for a named column, read from the report spec so this stays
    correct if the spec changes."""
    for c in sec.columns:
        if c.name == name and isinstance(c.src, int):
            return c.src
    raise KeyError(f"{name} not in section {sec.key}")


def dated_rows(rows):
    """Only rows whose first cell is a real date - drops TOTAL/blank rows."""
    out = []
    for cells in rows or []:
        if cells and DATE_RE.search(str(cells[0] or "")):
            out.append(cells)
    return out


def week_ends(first_end, last_end):
    d = first_end
    while d <= last_end:
        yield d
        d += timedelta(days=7)


def totals_from(data, report):
    """Sum a week's per-day rows into (net_sales, labor_hours, labor_cost,
    days_counted). Returns None if the report didn't render."""
    if not data:
        return None
    net_sec, lab_sec = section(report, "net"), section(report, "labor")
    net_rows = dated_rows(data.get(net_sec.key))
    lab_rows = dated_rows(data.get(lab_sec.key))
    if not net_rows and not lab_rows:
        return None
    i_net = col_index(net_sec, "net_sales")
    i_hrs = col_index(lab_sec, "labor_hours")
    i_wag = col_index(lab_sec, "labor_wages")

    def total(rows, idx):
        return round(sum((C.num(r[idx]) or 0.0)
                         for r in rows if idx < len(r)), 2)

    return (total(net_rows, i_net), total(lab_rows, i_hrs),
            total(lab_rows, i_wag), len(net_rows))


def pull_week(bot, report, store, wk_start, wk_end):
    """One store-week. Returns (totals_tuple, why)."""
    try:
        data = bot.run_report(report, store, C.mdy(wk_start), C.mdy(wk_end))
        t = totals_from(data, report)
        return (t, "") if t else (None, "report rendered no rows")
    except Exception as e:                                        # noqa
        return None, str(e).splitlines()[0]


# --------------------------------------------------------------------------
# workbook
# --------------------------------------------------------------------------
HEAD = ["Week Ending", "Week Start", "Days", "Complete Week", "Store",
        "Location", "Net Sales", "Labor Hours", "Labor Cost",
        "Labor % of Sales", "Sales per Labor Hour", "Avg Wage"]


def build_workbook(rows, weeks, stores, names, path):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    head_fill = PatternFill("solid", fgColor="1F3864")
    head_font = Font(bold=True, color="FFFFFF")
    warn_fill = PatternFill("solid", fgColor="FFF2CC")
    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    def style_header(ws, ncols, row=1):
        for i in range(1, ncols + 1):
            c = ws.cell(row=row, column=i)
            c.font, c.fill = head_font, head_fill
            c.alignment = Alignment(horizontal="center", vertical="center",
                                    wrap_text=True)
            c.border = border

    # ---- sheet 1: one row per store-week (the sheet you build from) ----
    ws = wb.active
    ws.title = "Weekly by Store"
    ws.append(HEAD)
    style_header(ws, len(HEAD))
    for r in rows:
        ws.append([r["week_end"], r["week_start"], r["days"],
                   "Yes" if r["complete"] else "No",
                   int(r["store"]), r["name"],
                   r["net"], r["hours"], r["cost"],
                   (r["cost"] / r["net"]) if r["net"] else None,
                   (r["net"] / r["hours"]) if r["hours"] else None,
                   (r["cost"] / r["hours"]) if r["hours"] else None])
    for row in ws.iter_rows(min_row=2, max_row=ws.max_row):
        for c in row:
            c.border = border
        if row[3].value == "No":                     # flag partial weeks
            for c in row:
                c.fill = warn_fill
        row[0].number_format = row[1].number_format = "m/d/yyyy"
        row[6].number_format = row[8].number_format = '$#,##0.00'
        row[7].number_format = '#,##0.00'
        row[9].number_format = '0.0%'
        row[10].number_format = row[11].number_format = '$#,##0.00'
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(HEAD))}{ws.max_row}"
    for i, w in enumerate([12, 12, 7, 9, 8, 16, 14, 12, 13, 11, 13, 11], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    # ---- sheets 2-4: store x week matrices, one per metric ----
    index = {(r["store"], r["week_end"]): r for r in rows}
    for title, key, fmt in [("Net Sales", "net", '$#,##0.00'),
                            ("Labor Hours", "hours", '#,##0.00'),
                            ("Labor Cost", "cost", '$#,##0.00')]:
        m = wb.create_sheet(title)
        m.append(["Store", "Location"] + [w[1] for w in weeks] + ["Total"])
        style_header(m, len(weeks) + 3)
        for store in stores:
            line = [int(store), names.get(str(store), "")]
            vals = [index.get((store, w[1]), {}).get(key) for w in weeks]
            line += vals + [round(sum(v for v in vals if v is not None), 2)]
            m.append(line)
        # company total row
        tot = ["", "TOTAL"]
        for j in range(len(weeks)):
            col = [index.get((s, weeks[j][1]), {}).get(key) for s in stores]
            tot.append(round(sum(v for v in col if v is not None), 2))
        tot.append(round(sum(v for v in tot[2:] if isinstance(v, (int, float))), 2))
        m.append(tot)
        for row in m.iter_rows(min_row=2, max_row=m.max_row):
            for c in row:
                c.border = border
            for c in row[2:]:
                c.number_format = fmt
        for c in m[m.max_row]:
            c.font = Font(bold=True)
        m.freeze_panes = "C2"
        m.column_dimensions["A"].width = 8
        m.column_dimensions["B"].width = 16
        for i in range(3, len(weeks) + 4):
            m.column_dimensions[get_column_letter(i)].width = 13
        for i, w in enumerate(weeks, start=3):
            m.cell(row=1, column=i).number_format = "m/d/yyyy"

    # ---- sheet 5: company totals per week ----
    s = wb.create_sheet("Company by Week")
    s.append(["Week Ending", "Days", "Complete Week", "Stores Reporting",
              "Net Sales", "Labor Hours", "Labor Cost", "Labor % of Sales",
              "Sales per Labor Hour"])
    style_header(s, 9)
    for wk_start, wk_end, days, complete in weeks:
        wr = [r for r in rows if r["week_end"] == wk_end]
        net = round(sum(r["net"] for r in wr), 2)
        hrs = round(sum(r["hours"] for r in wr), 2)
        cost = round(sum(r["cost"] for r in wr), 2)
        s.append([wk_end, days, "Yes" if complete else "No", len(wr),
                  net, hrs, cost,
                  (cost / net) if net else None,
                  (net / hrs) if hrs else None])
    for row in s.iter_rows(min_row=2, max_row=s.max_row):
        for c in row:
            c.border = border
        if row[2].value == "No":
            for c in row:
                c.fill = warn_fill
        row[0].number_format = "m/d/yyyy"
        row[4].number_format = row[6].number_format = '$#,##0.00'
        row[5].number_format = '#,##0.00'
        row[7].number_format = '0.0%'
        row[8].number_format = '$#,##0.00'
    s.freeze_panes = "A2"
    for i, w in enumerate([12, 7, 9, 10, 15, 13, 14, 11, 13], start=1):
        s.column_dimensions[get_column_letter(i)].width = w

    return C.save_workbook(wb, path)


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(
        description="Weekly net sales / labor hours / labor cost by store",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--config", default=None)
    ap.add_argument("--store", help="limit to one store")
    ap.add_argument("--first-week-end", default="2026-06-07",
                    help="Sunday ending the first week (default 2026-06-07)")
    ap.add_argument("--last-week-end", default=None,
                    help="Sunday ending the last week (default: current week)")
    ap.add_argument("--out", help="output .xlsx path")
    ap.add_argument("--headed", action="store_true")
    args = ap.parse_args()

    cfg = C.load_cfg(args.config)
    stores = [args.store] if args.store else C.store_list(cfg)
    names = dict(cfg["store_names"]) if cfg.has_section("store_names") else {}
    attempts = max(1, int(cfg["run"].get("max_attempts", "3")))
    delay = float(cfg["run"].get("delay_seconds", "1.0"))

    first_end = C.parse_iso(args.first_week_end)
    if first_end.weekday() != 6:
        sys.exit(f"--first-week-end must be a Sunday; {first_end} is a "
                 f"{first_end.strftime('%A')}")
    today = date.today()
    last_complete = today - timedelta(days=1)     # today is still incomplete
    last_end = (C.parse_iso(args.last_week_end) if args.last_week_end
                else last_complete + timedelta(days=6 - last_complete.weekday()))

    # build the week list, clipping the final week to the last complete day
    weeks = []
    for we in week_ends(first_end, last_end):
        ws_ = we - timedelta(days=6)
        eff_end = min(we, last_complete)
        if eff_end < ws_:
            continue                                   # week hasn't started
        days = (eff_end - ws_).days + 1
        weeks.append((ws_, we, days, days == 7))

    if not weeks:
        sys.exit("No weeks in range.")

    print("Weekly Net Sales / Labor Hours / Labor Cost")
    print(f"Stores : {len(stores)}")
    print(f"Weeks  : {len(weeks)}  (week ending {weeks[0][1]} .. {weeks[-1][1]})")
    for ws_, we, days, complete in weeks:
        print(f"         {we}  <- {ws_}..{min(we, last_complete)}  "
              f"{days} day(s){'' if complete else '   PARTIAL'}")
    print(f"Pulls  : {len(stores) * len(weeks)} (one per store-week)")
    print("NOTE   : pulled live from Flexepos; the database is NOT touched.\n")

    report = report_by_key("store_sales")
    from lib.scraper import Flexepos
    fx = cfg["flexepos"]
    bot = Flexepos(fx.get("base_url"), fx.get("username"), fx.get("password"),
                   headless=not args.headed)

    rows, pending = [], []
    try:
        bot.start()
        print("Logging in ...")
        bot.login()
        print("Logged in.\n")

        for ws_, we, days, complete in weeks:
            eff_end = min(we, last_complete)
            print(f"Week ending {we} ({ws_}..{eff_end}):")
            for store in stores:
                t, why = pull_week(bot, report, store, ws_, eff_end)
                if t is None:
                    print(f"  FAIL  {store}: {why}")
                    pending.append((ws_, we, days, complete, store))
                else:
                    net, hrs, cost, ndays = t
                    rows.append({"week_start": ws_, "week_end": we,
                                 "days": ndays or days, "complete": complete,
                                 "store": store, "name": names.get(str(store), ""),
                                 "net": net, "hours": hrs, "cost": cost})
                    print(f"  ok    {store}  net ${net:,.2f}  "
                          f"{hrs:,.2f} hrs  ${cost:,.2f}  ({ndays} days)")
                time.sleep(delay)

        for pass_no in range(2, attempts + 1):
            if not pending:
                break
            print(f"\n===== Retry pass {pass_no} of {attempts} - "
                  f"{len(pending)} store-week(s) =====")
            still = []
            for ws_, we, days, complete, store in pending:
                eff_end = min(we, last_complete)
                t, why = pull_week(bot, report, store, ws_, eff_end)
                if t is None:
                    print(f"  FAIL  {we} {store}: {why}")
                    still.append((ws_, we, days, complete, store))
                else:
                    net, hrs, cost, ndays = t
                    rows.append({"week_start": ws_, "week_end": we,
                                 "days": ndays or days, "complete": complete,
                                 "store": store, "name": names.get(str(store), ""),
                                 "net": net, "hours": hrs, "cost": cost})
                    print(f"  ok    {we} {store}  net ${net:,.2f}")
                time.sleep(delay)
            print(f"  pass {pass_no}: recovered {len(pending) - len(still)}, "
                  f"{len(still)} still failing")
            pending = still
    finally:
        bot.close()

    if not rows:
        sys.exit("Nothing was pulled - no workbook written.")

    rows.sort(key=lambda r: (r["week_end"], r["store"]))
    outdir = C.SALES_DIR
    os.makedirs(outdir, exist_ok=True)
    out = args.out or os.path.join(
        outdir, f"weekly_sales_labor_{weeks[0][1]}_{weeks[-1][1]}.xlsx")
    written = build_workbook(rows, weeks, stores, names, out)

    print(f"\nWrote {len(rows)} store-week row(s) -> {written}")
    C.report_saved(written, out)
    print("Sheets: Weekly by Store | Net Sales | Labor Hours | Labor Cost | "
          "Company by Week")
    if pending:
        print(f"\n{len(pending)} store-week(s) could NOT be pulled and are "
              f"missing from the workbook:")
        for _, we, _, _, store in pending:
            print(f"  week ending {we}  store {store}")
    partial = [w for w in weeks if not w[3]]
    if partial:
        print("\nPartial weeks (shaded in the workbook, 'Complete Week' = No):")
        for ws_, we, days, _ in partial:
            print(f"  week ending {we}: {days} of 7 days")
    print("\nThe database was not modified.")


if __name__ == "__main__":
    main()
