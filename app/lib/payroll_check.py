"""
lib/payroll_check.py
---------------------------------------------------------------------------
Payroll verification against the PAYROLL REPORT. Read-only: nothing here
writes to the database - it only reports what disagrees.

  Level 1  one Payroll pull per store covering the whole period. Each
           employee's regular + overtime is compared with the DB time card,
           exactly - off by any amount counts.
  Level 2  only for employees that differ: their payroll detail page (a
           per-day list) is compared day by day, so the flag names the day.

Payroll is the authority on hours. The time card is only ever the thing being
checked, never the thing a difference is resolved against - which is why the
old week-by-week check, which re-pulled the time card to decide, is gone.

Two facts about the POS this relies on, both verified on the live site:
  * the Payroll screen accepts an arbitrarily wide range in one request;
  * the detail page's "Worked Hours" is regular PLUS overtime, so it is
    compared with reg+ot from the summary and with raw time_card hours.
---------------------------------------------------------------------------
"""
from . import common as C


def norm(name):
    """Join key between payroll (name + number) and time_card (name only)."""
    return " ".join(str(name or "").split()).lower()


def fresh_range_hours(bot, store, start, end, attempts=3):
    """One payroll pull for the whole range.

    Returns {norm_name: {"name", "number", "regular", "overtime", "hours",
    "href"}} where `hours` is regular + overtime. Leaves the results page up so
    fresh_employee_days() can follow the detail links."""
    why = ""
    for attempt in range(1, attempts + 1):
        try:
            rows = bot.payroll_range(store, C.mdy(start), C.mdy(end))
            if rows:
                out = {}
                for r in rows:
                    k = norm(r.get("name"))
                    if not k:
                        continue
                    e = out.setdefault(k, {
                        "name": r["name"], "number": (r.get("number") or "").strip(),
                        "regular": 0.0, "overtime": 0.0, "hrefs": []})
                    e["regular"] += float(r.get("regular") or 0)
                    e["overtime"] += float(r.get("overtime") or 0)
                    # one detail page per ROW: a person with two employee
                    # numbers has two rows, and their days are split between
                    # the two pages - all of them are read and merged
                    e["hrefs"].append(r.get("href"))
                for e in out.values():
                    e["regular"] = round(e["regular"], 2)
                    e["overtime"] = round(e["overtime"], 2)
                    e["hours"] = round(e["regular"] + e["overtime"], 2)
                return out
            why = "payroll report rendered no rows"
        except Exception as e:                                        # noqa
            why = str(e).splitlines()[0]
        if attempt < attempts:
            bot.page.wait_for_timeout(1500 * attempt)
    raise RuntimeError(why)


def db_range_hours(conn, store, start, end):
    """{norm_name: {"name", "hours"}} - DB time card totals over the range."""
    out = {}
    for nm, h in conn.execute(
            "SELECT employee_name, COALESCE(SUM(hours),0) FROM time_card "
            "WHERE store=? AND biz_date BETWEEN ? AND ? GROUP BY employee_name",
            (store, start.isoformat(), end.isoformat())):
        if norm(nm):
            out[norm(nm)] = {"name": nm, "hours": round(float(h or 0), 2)}
    return out


def compare_totals(fresh, dbv, tol):
    """Employee-level comparison over the range, in both directions.

    Returns (mismatches, store_totals). A person present on one side only is a
    mismatch against zero - that is how a renamed or missing employee surfaces
    instead of being quietly skipped."""
    people = []
    for k in sorted(set(fresh) | set(dbv)):
        fh = fresh.get(k, {}).get("hours", 0.0)
        dh = dbv.get(k, {}).get("hours", 0.0)
        if abs(fh - dh) > tol:
            info = fresh.get(k) or dbv.get(k)
            people.append({
                "key": k, "name": info["name"],
                "number": fresh.get(k, {}).get("number", ""),
                "payroll": fh, "db": dh, "diff": round(fh - dh, 2),
                "hrefs": fresh.get(k, {}).get("hrefs") or [],
                "only": ("db" if k not in fresh else
                         "payroll" if k not in dbv else None)})
    return people, {"payroll": round(sum(e["hours"] for e in fresh.values()), 2),
                    "db": round(sum(e["hours"] for e in dbv.values()), 2)}


def fresh_employee_days(bot, people):
    """{norm_name: {iso_date: hours}} from each employee's detail page.

    None for anyone whose detail page could not be read, so the caller can
    report them as unverified rather than as agreeing."""
    pairs = [(f"{p['key']}\x01{i}", h) for p in people
             for i, h in enumerate(p.get("hrefs") or []) if h]
    raw = bot.payroll_days(pairs)
    out = {}
    for p in people:
        hrefs = p.get("hrefs") or []
        # every row needs a readable page; one missing or unreadable page and
        # the person's days are unknown - reported, never taken as "none"
        pages = [raw.get(f"{p['key']}\x01{i}") if h else None
                 for i, h in enumerate(hrefs)]
        if not pages or any(d is None for d in pages):
            out[p["key"]] = None
            continue
        acc = {}
        for days in pages:
            for mdy, hours in days:
                iso = C.parse_mdy(mdy).isoformat()
                acc[iso] = round(acc.get(iso, 0.0) + float(hours or 0), 2)
        out[p["key"]] = acc
    return out


def db_employee_days(conn, store, name, start, end):
    """{iso_date: hours} for one employee from the DB time card."""
    return {d: round(float(h or 0), 2) for d, h in conn.execute(
        "SELECT biz_date, COALESCE(SUM(hours),0) FROM time_card "
        "WHERE store=? AND employee_name=? AND biz_date BETWEEN ? AND ? "
        "GROUP BY biz_date",
        (store, name, start.isoformat(), end.isoformat()))}


def compare_days(pos_days, db_days, tol, start, end):
    """Day-level comparison for one employee, both directions.

    A day present on one side only is compared against zero, so a day the DB
    invented and a day the DB is missing both surface."""
    lo, hi = start.isoformat(), end.isoformat()
    out = []
    for iso in sorted(set(pos_days) | set(db_days)):
        if not (lo <= iso <= hi):
            continue
        pv = round(pos_days.get(iso, 0.0), 2)
        dv = round(db_days.get(iso, 0.0), 2)
        if abs(pv - dv) > tol:
            if iso not in db_days:
                note = "missing from the DB"
            elif iso not in pos_days:
                note = "in the DB but not on the payroll detail"
            else:
                note = "hours differ"
            out.append({"biz_date": iso, "db": dv, "pos": pv,
                        "diff": round(pv - dv, 2), "note": note})
    return out
