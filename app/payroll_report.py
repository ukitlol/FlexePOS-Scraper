#!/usr/bin/env python3
"""
payroll_report.py  -  bi-weekly payroll workbook
---------------------------------------------------------------------------
Builds a bi-weekly payroll sheet: one row per employee-store with Week 1 /
Week 2 regular & overtime hours, tips, and a Calculated Wages formula.

    python app/payroll_report.py                     # most recent completed period
    python app/payroll_report.py --period-end 2026-07-05
    python app/payroll_report.py --start 2026-06-22 --end 2026-07-05
    python app/payroll_report.py --store 5069

Hours come from the database (time_card table, no scraping). Overtime is the
over-40-hours-per-week split. Pay Rate is left blank for you to fill from your
system; Calculated Wages is a live Excel formula:
    Total Reg x Rate + Total OT x Rate x 1.5 + Total Tips
Tips populate from the Tip Breakdown report once that scrape is added; until
then those columns are blank. Output lands in the Payroll folder.
---------------------------------------------------------------------------
"""
import argparse
import sqlite3
import sys
from datetime import date, datetime, timedelta

from lib import common as C

WEEK_HOURS = 40.0   # overtime threshold per week


# -- pay period ------------------------------------------------------------
def most_recent_completed_period(anchor, length, today):
    delta = (today - anchor).days
    idx = delta // length
    start = anchor + timedelta(days=length * idx)
    if start + timedelta(days=length - 1) >= today:
        start -= timedelta(days=length)
    return start, start + timedelta(days=length - 1)


def period_for_end(anchor, length, end):
    idx = (end - anchor).days // length
    start = anchor + timedelta(days=length * idx)
    return start, start + timedelta(days=length - 1)


# -- data ------------------------------------------------------------------
def collect(conn, stores, p_start, p_end):
    """Return {(empkey, store): {name, number, store, w1, w2}} of total hours
    per week (raw, before the 40-hr split).

    Hours come from the TIME_CARD table. Employee numbers, which the time card
    grid does not carry, are joined in from the roster (employees)."""
    w1_end = p_start + timedelta(days=6)
    # employee_name -> employee_number, from payroll where we have it
    nummap = {}
    anynum = {}
    # ORDER BY matters: employee_number is per ASSIGNMENT, not per person, so
    # someone who has moved around (or been rehired) has several. Take the
    # Active one, then the highest - a rehire is issued a new, higher number -
    # so the fallback below is deterministic instead of whatever the DB
    # happened to return first.
    # no DISTINCT: ordering by an expression that is not in the result set is
    # not portable with DISTINCT, and setdefault already collapses duplicates
    for st, name, num in conn.execute(
            "SELECT store, employee_name, employee_number FROM employees "
            "WHERE employee_number IS NOT NULL AND employee_number != '' "
            "ORDER BY (LOWER(COALESCE(status,'')) = 'active') DESC, "
            "         CAST(employee_number AS INTEGER) DESC"):
        nummap.setdefault((str(st), name), num)
        anynum.setdefault(name, num)
    # A TRANSFER has no roster row at the store they moved to - dedupe_roster
    # keeps one row per person, at their home store - so a per-store lookup
    # finds nothing and they come out looking like a brand new employee with
    # no number. Fall back to the number they carry anywhere else, and then to
    # whatever the time card already has stamped on it.
    for name, num in conn.execute(
            "SELECT employee_name, employee_number FROM time_card "
            "WHERE employee_number IS NOT NULL AND employee_number != '' "
            "GROUP BY employee_name, employee_number "
            "ORDER BY CAST(employee_number AS INTEGER) DESC"):
        anynum.setdefault(name, num)
    rows = conn.execute(
        "SELECT store, employee_name, biz_date, COALESCE(hours,0) FROM time_card "
        "WHERE biz_date BETWEEN ? AND ?",
        (p_start.isoformat(), p_end.isoformat())).fetchall()
    out = {}
    days = {}                      # (empkey, week) -> [(date, store, hours)]
    # NOTE: --store is applied at the END, not here. Overtime depends on every
    # hour the person worked that week, so restricting to one store first would
    # give that store a different (and wrong) REG/OT split than a full run.
    want = {str(s) for s in stores} if stores else None
    for store, name, biz, h in rows:
        if not h:
            continue
        number = nummap.get((str(store), name)) or anynum.get(name, "")
        k = C.emp_key(number, name)
        if k is None:
            continue
        rec = out.setdefault((k, str(store)),
                             {"name": name, "number": number,
                              "store": str(store), "w1": 0.0, "w2": 0.0,
                              "w1_reg": 0.0, "w1_ot": 0.0,
                              "w2_reg": 0.0, "w2_ot": 0.0})
        d = C.parse_iso(biz)
        wk = "w1" if d <= w1_end else "w2"
        rec[wk] += float(h)
        days.setdefault((k, wk), []).append((d, str(store), float(h)))

    # ---- overtime belongs to the PERSON, not the store ---------------------
    # Someone working 25h at one store and 25h at another has a 50-hour week
    # and is owed 10 hours of overtime; splitting the 40-hour threshold per
    # store would show two 25-hour weeks and no overtime at all.
    #
    # The hours are walked in date order and the ones that carry the person
    # past 40 are overtime, charged to the store where the clock actually
    # crossed. Two stores on the same day are ordered by store number so the
    # result is at least deterministic.
    for (k, wk), entries in days.items():
        entries.sort(key=lambda e: (e[0], e[1]))
        cum = 0.0
        for _d, store, h in entries:
            reg = max(0.0, min(h, WEEK_HOURS - cum))
            ot = h - reg
            cum += h
            rec = out[(k, store)]
            rec[f"{wk}_reg"] = round(rec[f"{wk}_reg"] + reg, 2)
            rec[f"{wk}_ot"] = round(rec[f"{wk}_ot"] + ot, 2)
    for rec in out.values():
        for wk in ("w1", "w2"):
            rec[wk] = round(rec[wk], 2)
    if want is not None:
        out = {kk: v for kk, v in out.items() if kk[1] in want}
    return out


def week_split(rec, wk):
    """(regular, overtime) for one week of one store row.

    Prefers the cross-store allocation computed in collect(); falls back to the
    plain per-row 40-hour split for callers that built a record by hand."""
    if f"{wk}_reg" in rec:
        return round(rec[f"{wk}_reg"], 2), round(rec[f"{wk}_ot"], 2)
    return split_ot(rec.get(wk, 0.0))


def split_ot(hours):
    reg = min(WEEK_HOURS, hours)
    return round(reg, 2), round(max(0.0, hours - WEEK_HOURS), 2)


def store_week_tips(conn, store, p_start):
    """Store-level total tips for week 1 / week 2 from the `tip_breakdown`
    table. Returns (w1, w2) or (None, None) if the table/data isn't there yet.
    These get allocated to employees in proportion to hours worked."""
    try:
        conn.execute("SELECT 1 FROM tip_breakdown LIMIT 1")
    except sqlite3.OperationalError:
        return None, None
    w1_end = p_start + timedelta(days=6)
    w2_end = p_start + timedelta(days=13)
    def s(a, b):
        r = conn.execute(
            """SELECT SUM(total) FROM tip_breakdown
               WHERE store=? AND biz_date BETWEEN ? AND ?""",
            (store, a.isoformat(), b.isoformat())).fetchone()[0]
        return None if r is None else round(r, 2)
    return s(p_start, w1_end), s(w1_end + timedelta(days=1), w2_end)


def norm_name(n):
    return " ".join(str(n or "").split()).lower()


PLACEHOLDERS = ("none", "no gm", "n/a", "-", "")
ABOVE_STORE = ("above-store", "above store", "abovestore", "above", "multi-unit")


def salaried_entries(cfg):
    """[(norm_name, note)] from config [salaried].

    [salaried] is a flat LIST OF PEOPLE. No store has to be assigned, because
    nothing about pay or tips depends on one: salary follows the person, so a
    salaried employee takes no tips at any store and their hours are out of
    every store's denominator. A GM in training who leads no store yet, or an
    above-store manager who leads all of them, both just belong on the list.

    The value beside a name is that person's MINIMUM WEEKLY HOURS (see
    salaried_minimums): blank = the [payroll] default, a number = their own,
    above-store = never checked.

    Also reads the two OLDER layouts so an existing or restored config keeps
    working: `store = name` under [salaried], and a separate
    [salaried_above_store] section. Getting this wrong would silently pay tips
    to a GM, so the old shapes are detected rather than assumed away."""
    out = []
    for key, val in (cfg["salaried"].items() if cfg.has_section("salaried") else []):
        k, v = str(key).strip(), str(val or "").strip()
        if k.isdigit() and not v.isdigit():
            k, v = v, ""          # legacy 'store = name'
        n = norm_name(k)
        if n and n not in PLACEHOLDERS:
            out.append((n, v.lower()))
    for _key, val in (cfg["salaried_above_store"].items()
                      if cfg.has_section("salaried_above_store") else []):
        n = norm_name(val)
        if n and n not in PLACEHOLDERS:
            out.append((n, "above-store"))
    return out


# A value above this cannot be weekly hours. It is the OLD layout's store
# number note (Margaret Cosgrove = 5003), so it means "use the default" - a
# restored config must not give someone a 5003-hour minimum.
MAX_WEEK_HOURS = 168


def salaried_minimums(cfg, default):
    """{norm_name: minimum weekly hours} for every salaried person who is
    checked. Above-store management is left out - they are not expected to
    clock in, so checking them would flag them every period.

        blank / not a number / old store number   -> `default`
        a number up to 168                        -> that person's minimum
        above-store                               -> not checked

    A minimum of 0 means "not checked" too."""
    out = {}
    for n, note in salaried_entries(cfg):
        if note in ABOVE_STORE:
            continue
        try:
            v = float(note) if note else None
        except ValueError:
            v = None
        mn = v if (v is not None and 0 <= v <= MAX_WEEK_HOURS) else default
        if mn:
            out[n] = mn
    return out


def gm_names(cfg):
    """Salaried people whose weekly hours are checked (not above-store)."""
    return {n for n, note in salaried_entries(cfg) if note not in ABOVE_STORE}


def salaried_names(cfg):
    """Everyone paid a salary. None of them ever share in tips."""
    return {n for n, _note in salaried_entries(cfg)}


def active_without_hours(conn, stores, p_start, p_end, names=None,
                         salaried=frozenset()):
    """Roster rows marked Active that logged NO hours in the pay period.

    The question this answers is "who are we still carrying as staff but did
    not pay?" - someone who quietly stopped showing up, or who was never taken
    off the roster after leaving.

    Hours are checked across EVERY store, not just the one their roster row
    sits at. A person who transferred still has one roster row (at their home
    store) but may be working somewhere else entirely; matching per-store would
    report them as absent when they are not.

    first_worked / last_worked are likewise the first and last day they worked
    anywhere, so 'never' really does mean never."""
    want = {str(s) for s in stores} if stores else None
    worked = {}                       # norm name -> (first, last, last_store)
    for name, first, last in conn.execute(
            "SELECT employee_name, MIN(biz_date), MAX(biz_date) FROM time_card "
            "WHERE COALESCE(hours,0) > 0 GROUP BY employee_name"):
        worked[norm_name(name)] = [first, last, None]
    for name, store in conn.execute(
            "SELECT employee_name, store FROM time_card "
            "WHERE COALESCE(hours,0) > 0 "
            "GROUP BY employee_name HAVING biz_date = MAX(biz_date)"):
        if norm_name(name) in worked:
            worked[norm_name(name)][2] = str(store)
    in_period = {norm_name(n) for n, in conn.execute(
        "SELECT DISTINCT employee_name FROM time_card "
        "WHERE COALESCE(hours,0) > 0 AND biz_date BETWEEN ? AND ?",
        (p_start.isoformat(), p_end.isoformat()))}
    # The time card does not go back forever. Anyone whose first day equals the
    # earliest day we hold was probably working before that, so the date is a
    # floor rather than a start date and has to be labelled as one.
    horizon = conn.execute(
        "SELECT MIN(biz_date) FROM time_card WHERE COALESCE(hours,0) > 0"
    ).fetchone()[0]

    out = []
    for store, name, num, status in conn.execute(
            "SELECT store, employee_name, employee_number, status FROM employees "
            "WHERE LOWER(COALESCE(status,'')) = 'active'"):
        if want is not None and str(store) not in want:
            continue
        n = norm_name(name)
        if n in in_period:
            continue
        first, last, last_store = worked.get(n, (None, None, None))
        since = None
        if last:
            since = (p_end - C.parse_iso(last)).days
        lbl = (names or {}).get(str(store), "").strip()
        out.append({
            "store": str(store),
            "store_lbl": f"{store} - {lbl}" if lbl else str(store),
            "name": name, "number": (num or "").strip(), "status": status,
            "first_worked": first, "last_worked": last,
            "last_store": last_store, "days_since": since,
            "salaried": n in salaried,
            "first_bounded": bool(first and horizon and first <= horizon),
        })
    # longest absent first - never-worked at the top, they are the oddest case
    out.sort(key=lambda r: (r["last_worked"] or "", r["store"], r["name"]))
    return out


def build_rows(conn, data, names, p_start, salaried=frozenset(),
               gm_min_weekly=0.0, tip_deduction_pct=0.0, gms=None,
               minimums=None, flag_margin=5.0, p_end=None, stores=None):
    """Turn collected hours into workbook rows, allocating each store's tips.

    Tips are shared in proportion to hours worked, but ONLY among hourly staff.
    Salaried GMs are removed from the denominator as well as from the payout,
    so the store's whole tip pool goes to the people who are eligible for it
    rather than a share of it being lost.

    `tip_deduction_pct` is held back from the pool before it is shared out
    (card processing). It is applied to the POOL, not to each person's payout,
    which is the same arithmetic - payout = rate x hours, so scaling the rate
    and scaling the pool give identical results - but keeps the shares summing
    to exactly what was distributed, with no rounding drift.

    `minimums` is {norm_name: weekly minimum hours} (salaried_minimums). Each
    week is judged on its own, on the person's hours at EVERY store - read
    from the database, so a --store run judges them the same as a full run.
    Any week under the minimum is flagged; a week more than `flag_margin`
    hours under is flagged again as serious. Older callers can still pass
    `gm_min_weekly` + `gms` (one minimum for everyone)."""
    if minimums is None:
        who = gms if gms is not None else salaried
        minimums = {n: gm_min_weekly for n in who} if gm_min_weekly else {}
    if p_end is None:
        p_end = p_start + timedelta(days=13)

    # A salaried person's week is judged on ALL their hours, not one store's
    # row: a GM covering a shift elsewhere is still working that week. Read
    # straight from time_card, because `data` may already be cut to one store.
    w1_last = (p_start + timedelta(days=6)).isoformat()
    person_week, person_stores = {}, {}
    if minimums:
        for nm, store, biz, h in conn.execute(
                "SELECT employee_name, store, biz_date, COALESCE(hours,0) "
                "FROM time_card WHERE biz_date BETWEEN ? AND ?",
                (p_start.isoformat(), p_end.isoformat())):
            n = norm_name(nm)
            if n not in minimums or not h:
                continue
            pw = person_week.setdefault(n, {"w1": 0.0, "w2": 0.0})
            pw["w1" if biz <= w1_last else "w2"] += float(h)
            person_stores.setdefault(n, set()).add(str(store))


    # Every checked salaried person gets a line, even with NO hours in the
    # period - a GM who did not work at all is exactly what the check is for.
    # They are tied to no store, so the line goes at the store they last
    # worked (else their roster store). `stores` is the --store filter, or
    # None for a full run - only then does someone with no store at all appear.
    # "No hours" means none at ANY store (person_week is read from every
    # store), so a --store run does not invent a line for someone who
    # simply worked elsewhere.
    data = dict(data)
    want = {str(s) for s in stores} if stores else None
    for n in sorted(set(minimums) - set(person_week)):
        name, store = _whereabouts(conn, n)
        if want is not None and store not in want:
            continue
        number = _number_for(conn, n)
        k = C.emp_key(number, name) or ("name", n)
        data[(k, store)] = {"name": name, "number": number, "store": store,
                            "w1": 0.0, "w2": 0.0, "w1_reg": 0.0, "w1_ot": 0.0,
                            "w2_reg": 0.0, "w2_ot": 0.0, "no_hours": True}
    tip_hours = {}                      # tip-eligible hours per store
    for (_k, store), rec in data.items():
        if norm_name(rec["name"]) in salaried:
            continue
        p = tip_hours.setdefault(store, {"w1": 0.0, "w2": 0.0})
        p["w1"] += rec["w1"]; p["w2"] += rec["w2"]

    stores = {store for (_k, store) in data}
    keep = 1.0 - (tip_deduction_pct or 0.0) / 100.0
    store_tips = {}
    for s in stores:
        w1, w2 = store_week_tips(conn, s, p_start)
        store_tips[s] = (None if w1 is None else round(w1 * keep, 2),
                         None if w2 is None else round(w2 * keep, 2))

    rows = []
    for (_k, store), rec in data.items():
        is_salaried = norm_name(rec["name"]) in salaried
        tw1, tw2 = store_tips[store]
        pool = tip_hours.get(store, {"w1": 0.0, "w2": 0.0})
        if is_salaried:
            t1 = t2 = None
        else:
            t1 = round(tw1 * rec["w1"] / pool["w1"], 2) \
                 if (tw1 is not None and pool["w1"]) else None
            t2 = round(tw2 * rec["w2"] / pool["w2"], 2) \
                 if (tw2 is not None and pool["w2"]) else None
        # salaried people have a weekly minimum - flag ANY week under it, and
        # flag again a week more than flag_margin under. Judged per week, on
        # the person's total across every store they worked.
        n = norm_name(rec["name"])
        mn = minimums.get(n)
        flags = []
        if mn:
            pw = person_week.get(n, {"w1": 0.0, "w2": 0.0})
            for i, wk in ((1, "w1"), (2, "w2")):
                h = round(pw[wk], 2)
                if h < mn:
                    under = round(mn - h, 2)
                    flags.append({"week": i, "hours": h, "min": mn,
                                  "under": under, "far": under > flag_margin})
        short = [f"Week {g['week']} {g['hours']:.2f}h" for g in flags]
        lines = ["No hours this period"] if rec.get("no_hours") else []
        if flags:
            k = len(person_stores.get(n, ()))
            lines.append(f"Under {mn:g}h minimum: " + ", ".join(
                f"Week {g['week']} {g['hours']:.2f}h ({g['under']:.2f} under)"
                for g in flags) + (f" - all {k} stores" if k > 1 else ""))
            far = [g for g in flags if g["far"]]
            if far:
                lines.append(f"MORE THAN {flag_margin:g}h UNDER: "
                             + ", ".join(f"Week {g['week']}" for g in far))
        note = "\n".join(lines)

        nm = names.get(str(store), "").strip()
        rows.append({**rec,
                     "store_lbl": f"{store} - {nm}" if nm else str(store),
                     "tip1": t1, "tip2": t2, "salaried": is_salaried,
                     "short_weeks": short, "gm_flags": flags, "note": note})
    rows.sort(key=lambda x: (x["name"].lower(), x["store"]))
    return rows


def _whereabouts(conn, n):
    """(POS spelling, store) for a salaried person with no hours this period:
    the store they last worked at, else their roster store, else no store."""
    for nm, st in conn.execute(
            "SELECT employee_name, store FROM time_card "
            "WHERE COALESCE(hours,0) > 0 ORDER BY biz_date DESC"):
        if norm_name(nm) == n:
            return nm, str(st)
    for nm, st in conn.execute(
            "SELECT employee_name, store FROM employees "
            "ORDER BY (LOWER(COALESCE(status,'')) = 'active') DESC"):
        if norm_name(nm) == n:
            return nm, str(st)
    return n.title(), ""


def _number_for(conn, n):
    """Employee number for a person, by name - Active assignment first, then
    the highest (same preference as collect())."""
    for nm, num in conn.execute(
            "SELECT employee_name, employee_number FROM employees "
            "WHERE employee_number IS NOT NULL AND employee_number != '' "
            "ORDER BY (LOWER(COALESCE(status,'')) = 'active') DESC, "
            "         CAST(employee_number AS INTEGER) DESC"):
        if norm_name(nm) == n:
            return num
    return ""


def store_gm_summary(conn, rows, names, p_start, p_end, tip_deduction_pct=0.0,
                     gms=frozenset()):
    """One line per store for the "GM Tips" tab: what the store's GM WOULD
    have earned had they shared the tip pool at the hourly staff's rate.

    Head GM = the store-level salaried person (not above-store) with the most
    hours AT THAT STORE this period - [salaried] ties nobody to a store, so it
    is read from the hours. Anyone else salaried who worked there (a GM in
    training, a GM covering) is named in Notes. Tips are the same pool the
    hourly staff shared: Tip Breakdown, net of tip_deduction_pct."""
    keep = 1.0 - (tip_deduction_pct or 0.0) / 100.0
    stores = sorted({r["store"] for r in rows if r.get("store")})
    out = []
    for st in stores:
        here = [r for r in rows if r["store"] == st]
        hourly = round(sum(r["w1"] + r["w2"] for r in here
                           if not r["salaried"]), 2)
        cands = sorted((r for r in here if r["salaried"]
                        and norm_name(r["name"]) in gms),
                       key=lambda r: -(r["w1"] + r["w2"]))
        head = cands[0] if cands else None
        sales = conn.execute(
            "SELECT SUM(net_sales) FROM sales_daily WHERE store=? AND "
            "biz_date BETWEEN ? AND ?",
            (st, p_start.isoformat(), p_end.isoformat())).fetchone()[0]
        tips = conn.execute(
            "SELECT SUM(total) FROM tip_breakdown WHERE store=? AND "
            "biz_date BETWEEN ? AND ?",
            (st, p_start.isoformat(), p_end.isoformat())).fetchone()[0]
        others = [f"{r['name']} {r['w1'] + r['w2']:.2f}h" for r in cands[1:]
                  if r["w1"] + r["w2"]]
        lbl = (names or {}).get(st, "").strip()
        out.append({
            "store_lbl": f"{st} - {lbl}" if lbl else st,
            "gm": head["name"] if head else "",
            "sales": round(sales, 2) if sales is not None else None,
            "tips": round(tips * keep, 2) if tips is not None else None,
            "hourly_hours": hourly,
            "gm_hours": round(head["w1"] + head["w2"], 2) if head else 0.0,
            "notes": ("also salaried here: " + ", ".join(others)) if others
                     else ("" if head else "no salaried GM worked here"),
        })
    return out


def print_gm_flags(rows, margin):
    """Console summary of salaried weeks under their minimum."""
    flagged = [r for r in rows if r.get("gm_flags")]
    if not flagged:
        return
    far = sum(1 for r in flagged for g in r["gm_flags"] if g["far"])
    print(f"\n{len(flagged)} salaried row(s) under their weekly minimum "
          f"(amber on the sheet; red = more than {margin:g}h under"
          + (f", {far} week(s)" if far else "") + "):")
    for r in flagged:
        print(f"   {r['store_lbl']:22} {r['name']:22} " + ", ".join(
            f"Week {g['week']} {g['hours']:.2f}h of {g['min']:g}"
            + ("  <-- MORE THAN %gh UNDER" % margin if g["far"] else "")
            for g in r["gm_flags"]))


# -- workbook --------------------------------------------------------------
HEADERS = ["Store #", "Employee Name", "Employee Number", "Wage Type",
           "Pay Rate", "Week 1 Regular Hours", "Week 1 Overtime Hours",
           "Week 2 Regular Hours", "Week 2 Overtime Hours",
           "Total Regular Hours", "Total OT Hours",
           "Total Hourly Hours", "Total Salary Hours",
           "Tips Week 1", "Tips Week 2", "Total Tips",
           "Calculated Wages", "Notes"]
GREEN_COLS = {"E", "J", "K", "P", "Q"}     # highlighted like the sample
AMBER = "FFEB9C"                            # salaried week under minimum
RED = "FFC7CE"                              # ... and more than the margin under


def write_workbook(rows, path, p_start, p_end, verified=None, issues=0,
                   tip_deduction_pct=0.0, no_hours=None, gm_tips=None):
    """Build the payroll workbook.

    `verified` stamps the sheet: True = the period was checked against the live
    POS and came back clean, False = built over unresolved differences, None =
    built without any verification (payroll_report.py run directly)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook(); ws = wb.active; ws.title = "Payroll"
    stamp = {True:  ("VERIFIED against the POS", "006100", "C6EFCE"),
             False: (f"UNVERIFIED - built over {issues} unresolved difference(s)",
                     "9C0006", "FFC7CE"),
             None:  ("NOT VERIFIED - generated without a POS check", "9C6500",
                     "FFEB9C")}[verified]
    title = ws.cell(row=1, column=1,
                    value=f"Payroll  |  {p_start:%m/%d/%Y} - {p_end:%m/%d/%Y}  "
                          f"(Week 1: {p_start:%m/%d} - {p_start+timedelta(days=6):%m/%d}, "
                          f"Week 2: {p_start+timedelta(days=7):%m/%d} - {p_end:%m/%d})"
                          f"   -   {stamp[0]}")
    title.font = Font(bold=True, size=12, color=stamp[1])
    title.fill = PatternFill("solid", fgColor=stamp[2])
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(HEADERS))

    # Generated-on stamp. The workbook is often re-issued after a repull, so the
    # copy on someone's desk needs to say which run produced it.
    # %-I/%#I differ by platform, so strip the leading zero by hand
    now = datetime.now()
    when = f"{now:%m/%d/%Y at %I:%M %p}".replace(" at 0", " at ")
    note = f"Workbook generated {when}"
    sub = ws.cell(row=2, column=1, value=note)
    sub.font = Font(italic=True, size=9, color="595959")
    sub.alignment = Alignment(horizontal="left")
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(HEADERS))

    hrow = 3
    hfill = PatternFill("solid", fgColor="1F3864")
    green = PatternFill("solid", fgColor="C6EFCE")
    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for i, h in enumerate(HEADERS, start=1):
        col = get_column_letter(i)
        cell = ws.cell(row=hrow, column=i, value=h)
        cell.font = Font(bold=True, color=("006100" if col in GREEN_COLS else "FFFFFF"))
        cell.fill = green if col in GREEN_COLS else hfill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border

    r = hrow + 1
    for row in rows:
        w1r, w1o = week_split(row, "w1")
        w2r, w2o = week_split(row, "w2")
        store_lbl = row["store_lbl"]
        wage_type = "Salary" if row.get("salaried") else "Hourly"
        # a row's total hours go in ONE of the two columns, by wage type, so
        # each column sums to that kind of labour
        total_h = f"=J{r}+K{r}"
        vals = [store_lbl, row["name"], row["number"], wage_type, None,
                w1r, w1o, w2r, w2o,
                f"=F{r}+H{r}", f"=G{r}+I{r}",
                None if row.get("salaried") else total_h,
                total_h if row.get("salaried") else None,
                row["tip1"], row["tip2"], f"=N{r}+O{r}",
                # salaried pay is not hours x rate - left blank
                None if row.get("salaried") else
                f"=J{r}*E{r}+K{r}*E{r}*1.5+P{r}",
                row.get("note", "")]
        gflags = row.get("gm_flags") or []
        low_cols = {}                         # column -> fill colour
        for g in gflags:                      # shade the week that came up short
            colour = RED if g["far"] else AMBER
            for col in (("F", "G") if g["week"] == 1 else ("H", "I")):
                low_cols[col] = colour
        if gflags:
            low_cols["R"] = RED if any(g["far"] for g in gflags) else AMBER
        for i, v in enumerate(vals, start=1):
            col = get_column_letter(i)
            cell = ws.cell(row=r, column=i, value=v)
            cell.border = border
            if col in GREEN_COLS:
                cell.fill = green
            if col in low_cols:
                cell.fill = PatternFill("solid", fgColor=low_cols[col])
            if col in ("E", "N", "O", "P", "Q"):
                cell.number_format = '$#,##0.00'
            elif col in ("F", "G", "H", "I", "J", "K", "L", "M"):
                cell.number_format = '0.00'
            elif col == "R":
                cell.alignment = Alignment(wrap_text=True, vertical="top")
        r += 1

    ws.freeze_panes = f"A{hrow + 1}"      # keep title, stamp and headers on screen
    ws.auto_filter.ref = f"A{hrow}:{get_column_letter(len(HEADERS))}{r-1}"
    widths = [16, 20, 12, 10, 10, 11, 11, 11, 11, 11, 10, 11, 11, 11, 11, 11, 15, 34]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    if no_hours is not None:
        _write_no_hours(wb, no_hours, p_start, p_end)
    if gm_tips is not None:
        _write_gm_tips(wb, gm_tips, p_start, p_end, tip_deduction_pct)
    return C.save_workbook(wb, path)      # may fall back if open in Excel


GT_HEADERS = ["Store #", "Head GM", "Net Sales", "Total Tips", "Hourly Hours",
              "Tips / Hr", "GM Hours", "GM Tip", "Notes"]


def _write_gm_tips(wb, rows, p_start, p_end, tip_deduction_pct=0.0):
    """Third sheet: per store, what the GM's share would be at the hourly
    staff's tip rate. Tips / Hr and GM Tip are live formulas."""
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    ws = wb.create_sheet("GM Tips")
    t = ws.cell(row=1, column=1,
                value=f"GM tip share  |  {p_start:%m/%d/%Y} - {p_end:%m/%d/%Y}")
    t.font = Font(bold=True, size=12)
    ws.merge_cells(start_row=1, start_column=1, end_row=1,
                   end_column=len(GT_HEADERS))
    sub_ = ("Tips / Hr = store tips / hourly hours (the rate the hourly staff "
            "were paid at). GM Tip = Tips / Hr x the GM's hours at that store. "
            "Head GM = the salaried person with the most hours at the store.")
    if tip_deduction_pct:
        sub_ += f" Tips are after the {tip_deduction_pct:g}% deduction."
    s = ws.cell(row=2, column=1, value=sub_)
    s.font = Font(italic=True, size=9, color="595959")
    s.alignment = Alignment(wrap_text=True, vertical="top")
    ws.merge_cells(start_row=2, start_column=1, end_row=2,
                   end_column=len(GT_HEADERS))
    ws.row_dimensions[2].height = 28

    hrow = 3
    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for i, h in enumerate(GT_HEADERS, start=1):
        c = ws.cell(row=hrow, column=i, value=h)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F3864")
        c.alignment = Alignment(horizontal="center", vertical="center",
                                wrap_text=True)
        c.border = border
    money, hours = '$#,##0.00', '0.00'
    r = hrow + 1
    for row in rows:
        vals = [row["store_lbl"], row["gm"], row["sales"], row["tips"],
                row["hourly_hours"], f'=IF(E{r}>0,D{r}/E{r},"")',
                row["gm_hours"], f'=IF(F{r}="","",F{r}*G{r})', row["notes"]]
        for i, v in enumerate(vals, start=1):
            c = ws.cell(row=r, column=i, value=v)
            c.border = border
            c.number_format = {3: money, 4: money, 5: hours, 6: money,
                               7: hours, 8: money}.get(i, "General")
        r += 1
    last = r - 1
    tot = ["Total", "", f"=SUM(C{hrow+1}:C{last})", f"=SUM(D{hrow+1}:D{last})",
           f"=SUM(E{hrow+1}:E{last})", f'=IF(E{r}>0,D{r}/E{r},"")',
           f"=SUM(G{hrow+1}:G{last})", f"=SUM(H{hrow+1}:H{last})", ""]
    for i, v in enumerate(tot, start=1):
        c = ws.cell(row=r, column=i, value=v)
        c.font = Font(bold=True)
        c.border = border
        c.number_format = {3: money, 4: money, 5: hours, 6: money,
                           7: hours, 8: money}.get(i, "General")
    ws.freeze_panes = f"A{hrow + 1}"
    for i, w in enumerate([20, 22, 13, 12, 12, 10, 10, 11, 40], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    return ws


NH_HEADERS = ["Store #", "Employee Name", "Employee #", "First Hours",
              "Last Hours", "Days Since", "Last Worked At", "Notes"]


def _write_no_hours(wb, rows, p_start, p_end):
    """Second sheet: still on the roster as Active, but paid nothing.

    Its own sheet rather than extra rows under the payroll table, so the
    autofilter and the Calculated Wages column on the main sheet stay intact."""
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    ws = wb.create_sheet("No Hours")
    title = ws.cell(row=1, column=1,
                    value=f"Marked ACTIVE but no hours  |  "
                          f"{p_start:%m/%d/%Y} - {p_end:%m/%d/%Y}  |  "
                          f"{len(rows)} employee(s)")
    title.font = Font(bold=True, size=12, color="9C6500")
    title.fill = PatternFill("solid", fgColor="FFEB9C")
    ws.merge_cells(start_row=1, start_column=1, end_row=1,
                   end_column=len(NH_HEADERS))
    sub = ws.cell(row=2, column=1,
                  value="Hours are checked across every store, so a transfer is "
                        "not listed here just for moving. \"First Hours\" marked "
                        "with * means they were already working when our data "
                        "begins - it is the earliest we hold, not their start date.")
    sub.font = Font(italic=True, size=9, color="595959")
    ws.merge_cells(start_row=2, start_column=1, end_row=2,
                   end_column=len(NH_HEADERS))

    hrow = 3
    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for i, h in enumerate(NH_HEADERS, start=1):
        c = ws.cell(row=hrow, column=i, value=h)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F3864")
        c.alignment = Alignment(horizontal="center", vertical="center",
                                wrap_text=True)
        c.border = border

    r = hrow + 1
    for row in rows:
        notes = []
        if row.get("salaried"):
            notes.append("salaried")
        if not row.get("last_worked"):
            notes.append("no hours on record at all")
        elif (row.get("days_since") or 0) >= 60:
            notes.append("not seen in 60+ days - still on the roster?")
        vals = [row["store_lbl"], row["name"], row["number"],
                (row["first_worked"] or "never")
                + ("*" if row.get("first_bounded") else ""),
                row["last_worked"] or "never",
                row["days_since"], row.get("last_store") or "",
                "; ".join(notes)]
        for i, v in enumerate(vals, start=1):
            c = ws.cell(row=r, column=i, value=v)
            c.border = border
            if i == 6 and isinstance(v, int) and v >= 60:
                c.fill = PatternFill("solid", fgColor="FFEB9C")
            if i == 8:
                c.alignment = Alignment(wrap_text=True, vertical="top")
        r += 1

    if not rows:
        ws.cell(row=r, column=1,
                value="Everyone marked Active worked this period.").font = \
            Font(italic=True, color="006100")
        r += 1
    else:
        ws.auto_filter.ref = f"A{hrow}:{get_column_letter(len(NH_HEADERS))}{r-1}"
    ws.freeze_panes = f"A{hrow + 1}"
    for i, w in enumerate([16, 24, 12, 13, 13, 11, 14, 38], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    return ws


def main():
    ap = argparse.ArgumentParser(description="Bi-weekly payroll workbook")
    ap.add_argument("--config", default=None)
    ap.add_argument("--store")
    ap.add_argument("--start"); ap.add_argument("--end")
    ap.add_argument("--period-end")
    args = ap.parse_args()

    cfg = C.load_cfg(args.config)
    conn = sqlite3.connect(C.db_path(cfg))
    stores = [args.store] if args.store else C.store_list(cfg)
    names = dict(cfg["store_names"]) if cfg.has_section("store_names") else {}

    payc = C.payroll_settings(cfg)
    anchor, length = payc["anchor"], payc["days"]
    if args.start and args.end:
        p_start, p_end = C.parse_iso(args.start), C.parse_iso(args.end)
    elif args.period_end:
        p_start, p_end = period_for_end(anchor, length, C.parse_iso(args.period_end))
    else:
        p_start, p_end = most_recent_completed_period(anchor, length, date.today())
    print(f"Pay period: {p_start} .. {p_end}")

    data = collect(conn, stores, p_start, p_end)
    salaried = salaried_names(cfg)
    rows = build_rows(conn, data, names, p_start, salaried,
                      tip_deduction_pct=payc["tip_deduction_pct"],
                      minimums=salaried_minimums(cfg, payc["gm_min_weekly_hours"]),
                      flag_margin=payc["gm_flag_margin"], p_end=p_end,
                      stores=[args.store] if args.store else None)
    n_sal = sum(1 for r in rows if r["salaried"])
    # must run before the connection closes
    no_hours = active_without_hours(conn, stores, p_start, p_end, names, salaried)
    gm_tips = store_gm_summary(conn, rows, names, p_start, p_end,
                               payc["tip_deduction_pct"], gm_names(cfg))
    conn.close()
    if not rows:
        sys.exit("No payroll data for that period in the database.")

    out = C.payroll_path(payc, "workbook", p_end)
    written = write_workbook(rows, out, p_start, p_end,
                             tip_deduction_pct=payc["tip_deduction_pct"],
                             no_hours=no_hours, gm_tips=gm_tips)
    tips_on = any(r["tip1"] is not None for r in rows)
    print(f"Wrote {len(rows)} employee-row(s) -> {written}")
    C.report_saved(written, out)
    print("Pay Rate is blank (fill from your system); Calculated Wages is a formula.")
    if no_hours:
        stale = sum(1 for r in no_hours if (r.get("days_since") or 0) >= 60)
        print(f"\n'No Hours' sheet: {len(no_hours)} employee(s) marked Active "
              f"with no hours this period"
              + (f", {stale} not seen in 60+ days" if stale else ""))
    if n_sal:
        print(f"{n_sal} salaried row(s) marked 'Salary' and excluded from tip "
              f"sharing (their hours are out of the denominator too).")
    print_gm_flags(rows, payc["gm_flag_margin"])
    if not tips_on:
        print("Tips columns are blank - add the Tip Breakdown scrape to populate them.")


if __name__ == "__main__":
    main()
