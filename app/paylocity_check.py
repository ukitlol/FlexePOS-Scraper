#!/usr/bin/env python3
"""
paylocity_check.py  -  do Flexepos pay rates match Paylocity?
---------------------------------------------------------------------------
Drop a Paylocity "Employee Pay Rate History" export (CSV or .xlsx) into the
Paylocity folder and run this. It checks it against the pay rates the roster
refresh read from Flexepos, and writes an Excel report next to the export.
It never changes the database or Flexepos.

    python app/paylocity_check.py                  # newest export in Paylocity\\
    python app/paylocity_check.py --file "C:\\...\\export.csv"

How the export is read (decided 10/27/2026):
  * Paylocity "Employee Id" = Flexepos employee number.
  * A person's CURRENT rate is their row with no Pay Rate End Date (latest
    effective date first). The file is a history, so older rows are ignored.
  * SALARIED = a Per Check Salary AND Default Hours on that row. Hourly rows
    sometimes repeat the rate as Per Check Salary with 0 hours.
  * Salaried people are left out of the rate comparison - Flexepos holds 0.00
    for them - EXCEPT when their most recent change switched them between
    hourly and salaried (a promotion, or the reverse). Those are listed.
  * Also checked: Paylocity's salaried people against config.ini [salaried],
    because that list decides who shares tips.

Flexepos rates are only as fresh as the last roster refresh (menu: Refresh
roster). The report says when they were read.
---------------------------------------------------------------------------
"""
import argparse
import csv
import glob
import os
import sqlite3
import sys
from datetime import date, datetime

from lib import common as C
import payroll_report as PR

PAYLOCITY_DIR = os.path.join(C.ROOT, "Paylocity")
NEEDED = ["Employee Id", "Last Name", "Preferred/First Name",
          "Pay Rate Effective Date", "Pay Rate End Date", "Base Rate",
          "Per Check Salary", "Default Hours"]
TOL = 0.005


# --------------------------------------------------------------------------
# reading the export
# --------------------------------------------------------------------------
def newest_export():
    os.makedirs(PAYLOCITY_DIR, exist_ok=True)
    files = [f for f in glob.glob(os.path.join(PAYLOCITY_DIR, "*"))
             if f.lower().endswith((".csv", ".xlsx"))
             and not os.path.basename(f).startswith(("~$", "Rate Check"))]
    return max(files, key=os.path.getmtime) if files else None


def read_rows(path):
    if path.lower().endswith(".xlsx"):
        from openpyxl import load_workbook
        ws = load_workbook(path, read_only=True, data_only=True).active
        it = ws.iter_rows(values_only=True)
        head = [str(h or "").strip() for h in next(it)]
        rows = []
        for r in it:
            rec = {}
            for h, v in zip(head, r):
                if isinstance(v, (datetime, date)):
                    v = v.strftime("%m/%d/%Y")
                rec[h] = "" if v is None else str(v).strip()
            rows.append(rec)
    else:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            rows = [{k.strip(): (v or "").strip() for k, v in r.items() if k}
                    for r in csv.DictReader(fh)]
    missing = [h for h in NEEDED if rows and h not in rows[0]]
    if not rows or missing:
        sys.exit(f"{os.path.basename(path)} does not look like the Paylocity "
                 f"pay rate history export"
                 + (f" (missing column(s): {', '.join(missing)})" if missing
                    else " (it is empty)"))
    return rows


def _num(s):
    try:
        return round(float(str(s).replace(",", "").replace("$", "")), 2)
    except ValueError:
        return None


def _date(s):
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(str(s).strip(), fmt).date()
        except ValueError:
            pass
    return None


def is_salaried(r):
    return (_num(r.get("Per Check Salary")) or 0) > 0 and \
           (_num(r.get("Default Hours")) or 0) > 0


def current_rates(rows):
    """{employee_id: {...current row..., "type_changed": prev type or None}}"""
    by = {}
    for r in rows:
        eid = str(r.get("Employee Id", "")).strip()
        if eid:
            by.setdefault(eid, []).append(r)
    out = {}
    for eid, rs in by.items():
        rs.sort(key=lambda r: (_date(r["Pay Rate Effective Date"]) or date.min,
                               _date(r.get("Pay Rate Start Date")) or date.min))
        open_ = [r for r in rs if not r.get("Pay Rate End Date")]
        cur = (open_ or rs)[-1]
        i = rs.index(cur)
        prev = rs[i - 1] if i > 0 else None
        sal = is_salaried(cur)
        out[eid] = {
            "id": eid,
            "name": f'{cur["Preferred/First Name"]} {cur["Last Name"]}'.strip(),
            "rate": _num(cur["Base Rate"]),
            "salaried": sal,
            "effective": cur["Pay Rate Effective Date"],
            "reason": cur.get("Pay Rate Change Reason", ""),
            "annual": _num(cur.get("Annual Salary")),
            "per_check": _num(cur.get("Per Check Salary")),
            "ended": bool(cur.get("Pay Rate End Date")),
            "type_changed": (("Salary" if is_salaried(prev) else "Hourly")
                             if prev is not None and is_salaried(prev) != sal
                             else None),
            "prev_rate": _num(prev["Base Rate"]) if prev else None,
        }
    return out


# --------------------------------------------------------------------------
# the comparison
# --------------------------------------------------------------------------
def flexepos_people(conn):
    """{employee_number: row} and {normalised name: row} from the roster."""
    cols = ("store", "employee_name", "employee_number", "status", "pay_rate",
            "pay_type", "rate_notes", "rate_read_at")
    rows = [dict(zip(cols, r)) for r in conn.execute(
        f"SELECT {', '.join(cols)} FROM employees")]
    by_num, by_name = {}, {}
    for r in rows:
        if (r["employee_number"] or "").strip():
            by_num.setdefault(r["employee_number"].strip(), r)
        by_name.setdefault(PR.norm_name(r["employee_name"]), r)
        by_name.setdefault(short_name(r["employee_name"]), r)
    return rows, by_num, by_name


def short_name(name):
    """First word + last word: "Kim Carpenter Colyer" and "Kim Colyer" both
    become "kim colyer" (Paylocity often holds a fuller legal name)."""
    w = PR.norm_name(name).split()
    return f"{w[0]} {w[-1]}" if len(w) >= 2 else " ".join(w)


def hours_since(conn, name, since):
    return round(conn.execute(
        "SELECT COALESCE(SUM(hours),0) FROM time_card WHERE employee_name=? "
        "AND biz_date >= ?", (name, since)).fetchone()[0], 2)


def compare(conn, cfg, pl):
    rows, by_num, by_name = flexepos_people(conn)
    names = dict(cfg["store_names"]) if cfg.has_section("store_names") else {}
    lbl = lambda st: f"{st} - {names[str(st)]}" if str(st) in names else str(st or "")
    salaried_list = PR.salaried_names(cfg)
    recent = conn.execute("SELECT date(MAX(biz_date), '-28 days') FROM time_card"
                          ).fetchone()[0] or "2000-01-01"

    rep = {k: [] for k in ("mismatch", "number", "type_change", "salaried_list",
                           "only_paylocity", "only_flexepos", "notes", "unread")}
    matched = set()
    n_compared = n_salaried = 0
    for eid, p in sorted(pl.items(), key=lambda kv: kv[1]["name"].lower()):
        fx = by_num.get(eid)
        how = "number"
        if fx is None:
            fx = (by_name.get(PR.norm_name(p["name"]))
                  or by_name.get(short_name(p["name"])))
            how = "name"
        if fx is None:
            if not p["ended"]:
                rep["only_paylocity"].append({
                    "Paylocity Id": eid, "Name (Paylocity)": p["name"],
                    "Paylocity Rate": p["rate"],
                    "Type": "Salary" if p["salaried"] else "Hourly",
                    "Effective": p["effective"], "Reason": p["reason"]})
            continue
        matched.add(id(fx))
        fx_name = fx["employee_name"]
        on_list = PR.norm_name(fx_name) in salaried_list
        base = {"Store": lbl(fx["store"]), "Name (Flexepos)": fx_name,
                "Employee #": eid,
                "Name (Paylocity)": p["name"] if PR.norm_name(p["name"]) !=
                PR.norm_name(fx_name) else ""}
        if how == "name":
            base["Note"] = (f"matched by name - Flexepos number is "
                            f"{fx['employee_number'] or 'blank'}")
            # the time import identifies people by the FLEXEPOS number, so
            # this person's hours would not reach them in Paylocity
            rep["number"].append({
                "Store": lbl(fx["store"]), "Name (Flexepos)": fx_name,
                "Name (Paylocity)": p["name"],
                "Flexepos #": fx["employee_number"] or "",
                "Paylocity Id": eid,
                f"Hours since {recent}": hours_since(conn, fx_name, recent),
                "Why it matters": "the time import uses the Flexepos number"})

        # promotions / demotions: always shown, salaried or not
        if p["type_changed"]:
            now = "Salary" if p["salaried"] else "Hourly"
            todo = []
            if p["salaried"] and not on_list:
                todo.append("ADD to [salaried] in config.ini (else they get tips)")
            if not p["salaried"] and on_list:
                todo.append("REMOVE from [salaried] in config.ini")
            if not p["salaried"] and fx["pay_rate"] is not None and \
                    abs(fx["pay_rate"] - (p["rate"] or 0)) > TOL:
                todo.append("Flexepos rate differs")
            rep["type_change"].append({**base,
                "Change": f'{p["type_changed"]} -> {now}',
                "Effective": p["effective"], "Reason": p["reason"],
                "Paylocity Rate": p["rate"], "Flexepos Rate": fx["pay_rate"],
                "Flexepos Type": fx["pay_type"],
                "On salaried list": "yes" if on_list else "no",
                "To do": "; ".join(todo) or "nothing"})

        # who decides tips: Paylocity's salaried people vs the config list
        # only people working NOW: a former salaried employee's past tips
        # were correct, so their old hours are not news (owner, 10/27/2026)
        h_recent = hours_since(conn, fx_name, recent)
        if p["salaried"] and not on_list and not p["type_changed"] and h_recent:
            rep["salaried_list"].append({**base, "Problem":
                "salaried in Paylocity, NOT on [salaried] - sharing tips",
                f"Hours since {recent}": h_recent})
        if not p["salaried"] and on_list and not p["type_changed"]:
            rep["salaried_list"].append({**base, "Problem":
                "on [salaried], but HOURLY in Paylocity - gets no tips",
                "Paylocity Rate": p["rate"]})

        if p["salaried"]:
            n_salaried += 1
            continue
        if fx["pay_rate"] is None:
            rep["unread"].append({**base, "Paylocity Rate": p["rate"]})
            continue
        n_compared += 1
        if p["rate"] is not None and abs(fx["pay_rate"] - p["rate"]) > TOL:
            rep["mismatch"].append({**base, "Paylocity Rate": p["rate"],
                "Flexepos Rate": fx["pay_rate"],
                "Difference": round(fx["pay_rate"] - p["rate"], 2),
                "Paylocity Effective": p["effective"],
                "Flexepos Notes": fx["rate_notes"] or ""})
        elif fx["rate_notes"]:
            rep["notes"].append({**base, "Rate": fx["pay_rate"],
                                 "Flexepos Notes": fx["rate_notes"]})

    for r in rows:
        if id(r) in matched or (r["status"] or "").lower() != "active":
            continue
        h = hours_since(conn, r["employee_name"], recent)
        if not h and PR.norm_name(r["employee_name"]) in salaried_list:
            continue
        rep["only_flexepos"].append({
            "Store": lbl(r["store"]), "Name (Flexepos)": r["employee_name"],
            "Employee #": r["employee_number"] or "",
            "Flexepos Rate": r["pay_rate"], f"Hours since {recent}": h,
            "Flexepos Notes": r["rate_notes"] or ""})
    read = [r["rate_read_at"] for r in rows if r["rate_read_at"]]
    return rep, {"compared": n_compared, "salaried": n_salaried,
                 "people": len(pl), "read_at": max(read) if read else None,
                 "read_count": len(read), "roster": len(rows)}


# --------------------------------------------------------------------------
# output
# --------------------------------------------------------------------------
SHEETS = [
    ("mismatch", "Rate Mismatches", "Hourly staff whose Flexepos rate differs from Paylocity"),
    ("number", "ID Mismatch", "Same person, different number - fix the Paylocity Id (time import uses the Flexepos number)"),
    ("type_change", "Promotions", "Switched between hourly and salaried at their latest change"),
    ("salaried_list", "Salaried List", "Paylocity salaried vs config.ini [salaried] (decides tips)"),
    ("only_paylocity", "Only in Paylocity", "Current in Paylocity, not found on the Flexepos roster"),
    ("only_flexepos", "Only in Flexepos", "Active in Flexepos, not in this export"),
    ("notes", "Flexepos Notes", "Rate matches, but Flexepos shows something worth a look"),
    ("unread", "No Flexepos Rate", "No rate read yet - run Refresh roster"),
]


def write_report(rep, stats, src, path):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws["A1"] = "Paylocity rate check"
    ws["A1"].font = Font(bold=True, size=13)
    ws["A2"] = (f"Export: {os.path.basename(src)}   |   Flexepos rates read "
                f"{(stats['read_at'] or 'never').replace('T', ' ')}   |   "
                f"checked {datetime.now():%m/%d/%Y %I:%M %p}")
    ws["A2"].font = Font(italic=True, size=9, color="595959")
    ws["A4"], ws["B4"] = "People in export", stats["people"]
    ws["A5"], ws["B5"] = "Hourly rates compared", stats["compared"]
    ws["A6"], ws["B6"] = "Salaried (not compared)", stats["salaried"]
    r = 8
    for key, title, desc in SHEETS:
        ws.cell(row=r, column=1, value=title).font = Font(bold=True)
        c = ws.cell(row=r, column=2, value=len(rep[key]))
        if rep[key] and key not in ("notes",):
            c.fill = PatternFill("solid", fgColor="FFC7CE" if key == "number"
                                 else "FFEB9C")
        ws.cell(row=r, column=3, value=desc)
        r += 1
    ws.column_dimensions["A"].width = 26
    ws.column_dimensions["C"].width = 70
    for key, title, desc in SHEETS:
        items = rep[key]
        s = wb.create_sheet(title)
        s["A1"] = f"{title}  ({len(items)})  -  {desc}"
        s["A1"].font = Font(bold=True)
        if not items:
            s["A3"] = "None."
            continue
        heads = []
        for it in items:
            for k in it:
                if k not in heads:
                    heads.append(k)
        for i, h in enumerate(heads, 1):
            c = s.cell(row=3, column=i, value=h)
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="1F3864")
            c.alignment = Alignment(wrap_text=True, vertical="center")
            s.column_dimensions[get_column_letter(i)].width = max(12, min(48, len(h) + 4))
        for j, it in enumerate(items, 4):
            for i, h in enumerate(heads, 1):
                c = s.cell(row=j, column=i, value=it.get(h, ""))
                if "Rate" in h or h == "Difference":
                    c.number_format = "0.00"
        s.freeze_panes = "A4"
        s.auto_filter.ref = f"A3:{get_column_letter(len(heads))}{len(items) + 3}"
    return C.save_workbook(wb, path)


def main():
    ap = argparse.ArgumentParser(description="Check Flexepos pay rates against "
                                 "a Paylocity export")
    ap.add_argument("--config", default=None)
    ap.add_argument("--file", help="the export (default: newest in Paylocity\\)")
    args = ap.parse_args()

    cfg = C.load_cfg(args.config)
    src = args.file or newest_export()
    if not src or not os.path.isfile(src):
        sys.exit(f"No Paylocity export found. Save the 'Employee Pay Rate "
                 f"History' export (CSV or .xlsx) into:\n  {PAYLOCITY_DIR}")
    print(f"Paylocity export: {os.path.basename(src)}")
    pl = current_rates(read_rows(src))

    conn = sqlite3.connect(C.db_path(cfg))
    from lib import schema
    schema.init(conn)                    # adds the pay-rate columns if missing
    rep, stats = compare(conn, cfg, pl)
    conn.close()

    if not stats["read_count"]:
        print("\nNo Flexepos pay rates have been read yet - run 'Refresh "
              "roster' first.\n(The report still lists promotions and the "
              "salaried-list check.)")
    else:
        print(f"Flexepos rates read {stats['read_at'].replace('T', ' ')} "
              f"({stats['read_count']} of {stats['roster']} roster rows)")
    print(f"\n{stats['people']} people in the export: {stats['compared']} hourly "
          f"rates compared, {stats['salaried']} salaried left out\n")
    for key, title, _ in SHEETS:
        print(f"  {title:20} {len(rep[key])}")
    if rep["number"]:
        print("\n  ID MISMATCHES - fix the Paylocity Id to the Flexepos number:")
        for it in rep["number"]:
            print(f"     {it['Name (Flexepos)']:24} Flexepos {it['Flexepos #']:>6}"
                  f"   Paylocity {it['Paylocity Id']:>6}   ({it['Store']})")
        print()
    for it in rep["mismatch"][:15]:
        print(f"     {it['Store']:22} {it['Name (Flexepos)']:24} Paylocity "
              f"{it['Paylocity Rate']:.2f}  Flexepos {it['Flexepos Rate']:.2f}")
    if len(rep["mismatch"]) > 15:
        print(f"     ... and {len(rep['mismatch']) - 15} more")

    out = os.path.join(os.path.dirname(os.path.abspath(src)),
                       f"Rate Check {date.today():%m-%d-%Y}.xlsx")
    written = write_report(rep, stats, src, out)
    print(f"\nReport: {written}")
    C.report_saved(written, out)


if __name__ == "__main__":
    main()
