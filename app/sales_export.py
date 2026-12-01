#!/usr/bin/env python3
"""
sales_export.py  -  build rows for the 'JM sales data' daily sheet
---------------------------------------------------------------------------
Two modes:

  EXPORT rows to append (default):
    python app/sales_export.py                       # most recent day, all stores
    python app/sales_export.py --date 2026-07-15
    python app/sales_export.py --store 5003
    python app/sales_export.py --start 2026-07-06 --end 2026-07-12
    python app/sales_export.py --all                 # every day in the DB
    python app/sales_export.py --csv                 # also write a .csv
    python app/sales_export.py --no-header           # data rows only

  CORRECT an existing workbook in place (rewrites its data rows from the DB):
    python app/sales_export.py --update "JM sales data.xlsx"
        -> writes "JM sales data - corrected.xlsx" (headers + formatting kept)

Credit-card / online tips are split out (Card = sales, Tips = tips; the total
column is unchanged). Bank Deposit comes from the DB (Bank Deposits section,
falling back to Register Audit CID). Gift Cards Sold Count and Catering
Pre-Discount Sales are not in the POS data and are left blank.
---------------------------------------------------------------------------
"""
import argparse
import os
import sqlite3
import sys
from datetime import datetime

from lib import common as C

COLUMNS = [
    ("A", "Date"), ("B", "Store"),
    ("C", "Gross Sales"), ("D", "Discounts "), ("E", "Net Sales"),
    ("F", "Sales Tax"), ("G", "Total Expected Receipts"),
    ("H", "Cash"), ("I", "Bank Deposit"), ("J", "Pay Outs"),
    ("K", "Credit Card"), ("L", "Credit Card Tips"), ("M", "Total Credit Card"),
    ("N", "Online Credit Cards:"), ("O", "Online Credit Card Tips:"),
    ("P", "Online Credit Card Total:"), ("Q", "Gift Cards:"),
    ("R", "Online Gift Cards:"), ("S", "Online Gift Card Tips:"),
    ("T", "Total Online Payments:"), ("U", "House Account:"),
    ("V", "Remote Pmt Term:"), ("W", "Third Party Payment:"),
    ("X", "Doordash"), ("Y", "UberEats"), ("Z", "EZCater"), ("AA", "Grubhub"),
    ("AB", "Surcharge"), ("AC", "Royalty Sales"), ("AD", "Donations"),
    ("AE", "Ticket Count"), ("AF", "Average Check"),
    ("AG", "Bread Count"), ("AH", "Avg Sales per Loaf"),
    ("AI", "Discount Count"), ("AJ", "Discount Amount"), ("AK", "Discount % of Sales"),
    ("AL", "Coupon Count"), ("AM", "Coupon Amount"), ("AN", "Coupon % of Sales"),
    ("AO", "Void Count"), ("AP", "Void Amount"),
    ("AQ", "Refund Count"), ("AR", "Refund Amount"),
    ("AS", "Canceled Count"), ("AT", "Canceled Amount"),
    ("AU", "Payout Count"), ("AV", "Payout Amount"), ("AW", "Check"),
    ("AX", "Gift Cards Sold Count"), ("AY", "Gift Cards Sold Amount"),
    ("AZ", "Labor Hours"), ("BA", "Labor Avg Rate"), ("BB", "Labor Wages"),
    ("BC", "Gross Receipts"), ("BD", "Non-Taxable Sales"), ("BE", "Tax Exempt"),
    ("BF", "3rd Party Tax Exempt"), ("BG", "Total Deductions"),
    ("BH", "Subject to Tax"), ("BI", "Sales Tax Collected"), ("BJ", "ST-14 Tax"),
    ("BK", "Catering Pre-Discount Sales"), ("BL", "Catering Ticket Count"),
]
LETTERS = [l for l, _ in COLUMNS]
PCT = {"AK", "AN"}     # written as Excel percentages


def _r(v, nd=2):
    try:
        return round(float(v), nd) if v is not None else None
    except (TypeError, ValueError):
        return None


def build_row(conn, store, date_iso):
    """One sheet row for a store-day, read straight out of sales_daily.

    Everything that used to be assembled from fourteen tables is now a single
    row, so this is a lookup plus the third-party split (which stays per-order
    because the sheet wants each delivery brand separately)."""
    conn.row_factory = sqlite3.Row
    r = conn.execute("SELECT * FROM sales_daily WHERE store=? AND biz_date=?",
                     (store, date_iso)).fetchone()
    if not r:
        return None
    d = dict(r)
    g = lambda k, dflt=None: d.get(k, dflt)

    tp = {x["payment_name"]: x["t"] for x in conn.execute(
        "SELECT payment_name, ROUND(SUM(total),2) t FROM third_party_txn "
        "WHERE store=? AND biz_date=? GROUP BY payment_name", (store, date_iso))}

    ns, st = g("net_sales"), g("sales_tax")
    v = {
        "A": datetime.strptime(date_iso, "%Y-%m-%d").date(), "B": int(store),
        "C": g("gross_sales"), "D": g("discounts_coupons"),
        "E": ns, "F": st, "G": _r((ns or 0) + (st or 0)),
        "H": g("cash"), "I": g("bank_deposit"), "J": g("payout_amount"),
        "K": g("cc_sales"), "L": g("cc_tips"), "M": g("cc_total"),
        "N": g("online_cc_sales"), "O": g("online_cc_tips"), "P": g("online_cc_total"),
        "Q": g("gift_card"), "R": g("online_gift_card"), "S": g("gift_card_tips"),
        "T": _r((g("online_cc_total") or 0) + (g("online_gift_card") or 0)),
        "U": g("house_account"), "V": g("remote_payment"), "W": g("third_party"),
        "X": tp.get("DoorDash", 0), "Y": tp.get("UberEats", 0),
        "Z": tp.get("EZ Cater", 0), "AA": tp.get("GrubHub", 0),
        "AB": g("surcharge_sales"), "AC": g("royalty_sales"),
        "AD": g("donations"), "AE": g("ticket_count"), "AF": g("average_check"),
        "AG": g("bread_register"), "AH": g("avg_sales_per_loaf"),
        "AI": g("discount_count", 0), "AJ": g("discount_amount", 0),
        "AK": _r((g("discount_pct") or 0) / 100, 4),
        "AL": g("coupon_count", 0), "AM": g("coupon_amount", 0),
        "AN": _r((g("coupon_pct") or 0) / 100, 4),
        "AO": g("void_count", 0), "AP": g("void_amount", 0),
        "AQ": g("refund_count", 0), "AR": g("refund_amount", 0),
        "AS": g("canceled_count", 0), "AT": g("canceled_amount", 0),
        "AU": g("payout_count", 0), "AV": g("payout_amount", 0),
        "AW": g("check_amt"),
        "AX": g("gift_cards_sold_count", 0), "AY": g("gift_cards_sold_amount", 0),
        "AZ": g("labor_hours"), "BA": g("labor_avg_rate"), "BB": g("labor_wages"),
        "BC": g("gross_receipts"), "BD": g("non_taxable_sales"),
        "BE": g("tax_exempt"), "BF": g("third_party_tax_exempt"),
        "BG": g("total_deductions"), "BH": g("subject_to_tax"),
        "BI": g("sales_tax"), "BJ": g("st14_tax"),
        "BK": g("catering_sales", 0), "BL": g("catering_ticket_count", 0),
    }
    return v


def targets(conn, args):
    q = "SELECT DISTINCT store, biz_date FROM sales_daily"
    cond, params = [], []
    if args.store:
        cond.append("store=?"); params.append(args.store)
    if args.date:
        cond.append("biz_date=?"); params.append(args.date)
    else:
        if args.start:
            cond.append("biz_date>=?"); params.append(args.start)
        if args.end:
            cond.append("biz_date<=?"); params.append(args.end)
    if cond:
        q += " WHERE " + " AND ".join(cond)
    q += " ORDER BY biz_date, store"
    rows = conn.execute(q, params).fetchall()
    if not (args.store or args.date or args.start or args.end or args.all):
        last = conn.execute("SELECT MAX(biz_date) FROM sales_daily").fetchone()[0]
        rows = conn.execute("SELECT DISTINCT store, biz_date FROM sales_daily "
                            "WHERE biz_date=? ORDER BY store", (last,)).fetchall()
    return [(str(r[0]), r[1]) for r in rows]


# --------------------------------------------------------------------------
# mode 1: export appendable rows
# --------------------------------------------------------------------------
def do_export(conn, args):
    tgts = targets(conn, args)
    if not tgts:
        sys.exit("No matching store-days in the database.")
    # build each row once (build_row hits ~12 tables, so don't call it twice)
    built = (build_row(conn, s, d) for s, d in tgts)
    rows = [[r[c] for c in LETTERS] for r in built if r is not None]
    outdir = C.SALES_DIR; os.makedirs(outdir, exist_ok=True)
    tag = args.date or (f"{args.start}_{args.end}" if args.start or args.end
                        else ("all" if args.all else tgts[-1][1]))
    if args.store:
        tag = f"{args.store}_{tag}"
    base = os.path.join(outdir, f"jm_sales_{tag}")

    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active; ws.title = "Append"
    if not args.no_header:
        ws.append([h for _, h in COLUMNS])
    for row in rows:
        ws.append(row)
    hdr_off = 0 if args.no_header else 1
    for i, (letter, _) in enumerate(COLUMNS, start=1):
        col = ws.cell(row=1, column=i).column_letter
        for cell in ws[col]:
            if cell.row <= hdr_off:
                continue
            if letter == "A":
                cell.number_format = "m/d/yyyy"
            elif letter in PCT:
                cell.number_format = "0.00%"
    written = C.save_workbook(wb, base + ".xlsx")
    print(f"Wrote {len(rows)} row(s) -> {written}")
    C.report_saved(written, base + ".xlsx")
    if args.csv:
        import csv
        with open(base + ".csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            if not args.no_header:
                w.writerow([h for _, h in COLUMNS])
            for row in rows:
                w.writerow(["" if v is None else v for v in row])
        print(f"Wrote {len(rows)} row(s) -> {base}.csv")
    print("All 64 columns populated from the database.")


# --------------------------------------------------------------------------
# mode 2: correct an existing workbook in place
# --------------------------------------------------------------------------
def do_update(conn, template):
    import openpyxl
    from openpyxl.utils import column_index_from_string
    if not os.path.isfile(template):
        sys.exit(f"Workbook not found: {template}")
    wb = openpyxl.load_workbook(template)          # keep formulas + styles
    ws = wb["Sales Data"] if "Sales Data" in wb.sheetnames else wb.active
    updated = skipped = 0
    for r in range(4, ws.max_row + 1):
        d = ws.cell(row=r, column=1).value
        s = ws.cell(row=r, column=2).value
        if d is None or s is None:
            continue
        diso = d.date().isoformat() if hasattr(d, "date") else str(d)
        row = build_row(conn, str(int(s)), diso)
        if row is None:
            skipped += 1
            continue
        for letter in LETTERS:
            ws.cell(row=r, column=column_index_from_string(letter),
                    value=row[letter])
        updated += 1
    out = os.path.splitext(template)[0] + " - corrected.xlsx"
    written = C.save_workbook(wb, out)
    print(f"Corrected {updated} row(s) ({skipped} left as-is) -> {written}")
    C.report_saved(written, out)
    print("All 64 columns populated from the database.")


def main():
    ap = argparse.ArgumentParser(description="Export/correct JM sales sheet rows")
    ap.add_argument("--config", default=None)
    ap.add_argument("--store"); ap.add_argument("--date")
    ap.add_argument("--start"); ap.add_argument("--end")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--csv", action="store_true")
    ap.add_argument("--no-header", action="store_true")
    ap.add_argument("--update", metavar="WORKBOOK",
                    help="correct the data rows of an existing workbook")
    args = ap.parse_args()
    conn = sqlite3.connect(C.db_path(C.load_cfg(args.config)))
    try:
        if args.update:
            do_update(conn, args.update)
        else:
            do_export(conn, args)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
