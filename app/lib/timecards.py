"""
lib/timecards.py
---------------------------------------------------------------------------
One implementation of "capture the timecard correctly", used by the backfill
(run.py), the check (verify.py), and the repair (fix.py).

The timecard is a weekly grid, and Flexepos drops transfer employees (and
their hours) from any narrow pull. So we pull it in Monday-aligned 4-week
windows (the POS max), which:
  * includes every employee who worked, transfers included,
  * keeps each week's 7-date header complete so hours land on the right day,
  * is far fewer round-trips than one pull per day.
---------------------------------------------------------------------------
"""
from datetime import datetime, timedelta

from . import common as C

# --------------------------------------------------------------------------
# THE PAYROLL RANGE INVARIANT
# --------------------------------------------------------------------------
# Flexepos omits transfer and recently-terminated employees from any narrow
# time card pull. A range of at least two whole weeks makes it include them.
# Every code path that reads or writes the time card goes through capture() or
# pull_grid(), and both widen to this minimum - so the rule cannot be bypassed
# by a caller asking for a single day.
MIN_WEEKS = 2       # never touch the time card with less than this
MAX_WEEKS = 4       # the POS renders at most 4 weekly tables per request


def _iso(mdy):
    return datetime.strptime(mdy, "%m/%d/%Y").date()


def payroll_window(start, end, weeks=MAX_WEEKS, min_weeks=MIN_WEEKS):
    """Widen [start, end] to a Monday-aligned span of at least `weeks` whole
    weeks, always extending BACKWARD into real history rather than forward into
    future dates that hold no data.

    Returns (win_start, win_end). win_end is never moved past `end`, so a run
    never claims to have captured days that haven't happened yet."""
    weeks = max(min_weeks, min(int(weeks), MAX_WEEKS))
    win_end = end
    # `weeks` weekly tables: the Monday of end's own week, back weeks-1 more
    ws = (win_end - timedelta(days=win_end.weekday())
          - timedelta(days=7 * (weeks - 1)))
    # if end lands mid-week that may still be under min_weeks of actual days,
    # so extend back until the span really is at least min_weeks whole weeks
    while (win_end - ws).days + 1 < min_weeks * 7:
        ws -= timedelta(days=7)
    # honour an explicitly wider request
    if start is not None:
        ws = min(ws, start - timedelta(days=start.weekday()))
    return ws, win_end


def pull_grid(bot, store, start, end, enforce_minimum=True):
    """Return [(employee, iso_date, hours)] for [start, end], captured in
    Monday-aligned 4-week windows.

    The span is widened to the payroll minimum first (unless a caller opts out),
    so even a one-day request is fetched with a range wide enough for Flexepos
    to include transfer employees."""
    if enforce_minimum:
        start, end = payroll_window(start, end)
    grid = []
    cs = start - timedelta(days=start.weekday())        # Monday of start's week
    while cs <= end:
        ce = cs + timedelta(days=27)                    # 4 weeks -> Sunday
        chunk = bot.timecard_range(store, cs.strftime("%m/%d/%Y"),
                                   ce.strftime("%m/%d/%Y")) or []
        for emp, mdy, h in chunk:
            d = _iso(mdy)
            if start <= d <= end:
                grid.append((emp, d.isoformat(), float(h)))
        cs = ce + timedelta(days=1)
    return grid


def overrides(conn, store, start, end):
    """{(iso_date, employee): hours} payroll has corrected in this span."""
    try:
        rows = conn.execute(
            "SELECT biz_date, employee_name, hours FROM hours_override "
            "WHERE store=? AND biz_date BETWEEN ? AND ?",
            (str(store), start.isoformat(), end.isoformat())).fetchall()
    except Exception:                                                 # noqa
        return {}                     # table not created yet (very old DB)
    return {(d, e): round(float(h or 0), 2) for d, e, h in rows}


def apply_overrides(conn, store, start, end):
    """Re-impose payroll's corrections on whatever the time card said.

    Called after every capture rewrites a span. Without it, the next scrape
    would put back exactly the figures payroll contradicted. hours == 0 means
    payroll has no such day, so the row is removed. Returns how many applied."""
    ov = overrides(conn, store, start, end)
    if not ov:
        return 0
    now = datetime.now().isoformat(timespec="seconds")
    for (d, emp), h in ov.items():
        conn.execute("DELETE FROM time_card WHERE store=? AND biz_date=? "
                     "AND employee_name=?", (str(store), d, emp))
        if h > 0:
            conn.execute("INSERT INTO time_card (store, biz_date, employee_name, "
                         "hours, scraped_at) VALUES (?,?,?,?,?)",
                         (str(store), d, emp, h, now))
    conn.commit()
    return len(ov)


class PartialTimecard(Exception):
    """Raised instead of overwriting when the fresh pull is implausibly small
    next to what the DB already holds - i.e. Flexepos rendered only part of the
    grid. Writing then would delete good rows. Mirrors db.EmptyReport."""


def read_db(conn, store, start, end):
    """{(iso_date, employee): hours} already stored for this store/span."""
    return {(d, e): round(float(h or 0), 2) for d, e, h in conn.execute(
        "SELECT biz_date, employee_name, COALESCE(hours,0) FROM time_card "
        "WHERE store=? AND biz_date BETWEEN ? AND ?",
        (store, start.isoformat(), end.isoformat()))}


def compare(fresh, have, tolerance=0.01, only_days=None):
    """The single fresh-vs-DB time card comparison, used by both the checker
    (verify.py payroll) and the fixer (fix.py), so they can never disagree.

    Bidirectional on purpose: it reports rows the DB is missing, rows whose
    hours differ, AND rows the DB has that the live time card does not. That
    last case matters - it's how a stale or duplicated row gets noticed."""
    out = []
    for key in sorted(set(fresh) | set(have)):
        iso, emp = key
        if only_days is not None and iso not in only_days:
            continue
        f, d = fresh.get(key), have.get(key)
        if f is None:
            out.append({"store": None, "biz_date": iso, "employee": emp,
                        "db_hours": d, "pos_hours": "",
                        "diff": round(-(d or 0), 2),
                        "note": "in DB but NOT in the live time card"})
        elif d is None:
            out.append({"store": None, "biz_date": iso, "employee": emp,
                        "db_hours": "", "pos_hours": f, "diff": f,
                        "note": "missing from DB"})
        elif abs(f - d) > tolerance:
            out.append({"store": None, "biz_date": iso, "employee": emp,
                        "db_hours": d, "pos_hours": f,
                        "diff": round(f - d, 2), "note": "hours differ"})
    return out


def capture(bot, conn, store, start, end, write=True, tolerance=0.01,
            min_keep_ratio=0.5, weeks=MAX_WEEKS, floor=None):
    """Pull complete timecard hours for one store and reconcile them with the
    DB. Returns (fresh {(date, emp): hours}, drops [dicts]); rewrites time_card
    if write.

    [start, end] is WIDENED to at least MIN_WEEKS whole weeks (see
    payroll_window) before anything happens. A caller asking for one day - a
    daily run, say - still gets a payroll-safe pull, because a narrow one would
    silently omit transfer employees and then delete their hours.

    `tolerance` is the hours difference below which DB and POS count as equal.
    `min_keep_ratio` guards against a partial render: if the fresh pull holds
    fewer than this fraction of the rows already stored, refuse to write and
    raise PartialTimecard rather than delete good data."""
    start, end = payroll_window(start, end, weeks=weeks)
    grid = pull_grid(bot, store, start, end)
    # The PULL must span whole weeks (or Flexepos drops transfers), but days
    # before the takeover belong to the previous owner: never compared, never
    # written, never deleted. `floor` defaults to the store's own first day
    # ([store_added], else start_date).
    if floor is None:
        floor = C.store_floor(None, store)
    if floor and floor > start:
        start = floor
    if start > end:
        return {}, []
    fresh = {}
    for emp, d, h in grid:
        if d < start.isoformat():
            continue
        fresh[(d, emp)] = round(fresh.get((d, emp), 0.0) + h, 2)

    have = read_db(conn, store, start, end)
    # Employee-days payroll has corrected are EXPECTED to differ from the time
    # card - that is the whole point of the override - so they are not news.
    ov = overrides(conn, store, start, end)
    drops = [d for d in compare(fresh, have, tolerance)
             if (d["biz_date"], d["employee"]) not in ov]
    for d in drops:
        d["store"] = store

    if write and fresh:
        # Deleting the span and re-inserting is only safe when the pull is
        # plausibly complete. A half-rendered grid would wipe real hours.
        if have and len(fresh) < len(have) * min_keep_ratio:
            raise PartialTimecard(
                f"{store} {start}..{end}: live time card returned {len(fresh)} "
                f"employee-day(s) but the DB holds {len(have)} - refusing to "
                f"overwrite (looks like a partial render). Re-run to retry.")
        # Replace only the people this pull SHOWS. Flexepos stops listing an
        # employee who has left (or moved to another number), even over 4
        # weeks, so deleting the whole span used to erase their last weeks:
        # 51 employee-days / 284.84 h were lost that way between 9/11 and
        # 10/29/2026. Someone absent from the pull keeps their rows; if those
        # are wrong, the payroll check flags them and fix.py corrects them.
        for emp in sorted({e for (_d, e) in fresh}):
            conn.execute("DELETE FROM time_card WHERE store=? AND employee_name=? "
                         "AND biz_date BETWEEN ? AND ?",
                         (store, emp, start.isoformat(), end.isoformat()))
        now = datetime.now().isoformat(timespec="seconds")
        for (d, emp), h in fresh.items():
            conn.execute("INSERT INTO time_card (store, biz_date, employee_name, "
                         "hours, scraped_at) VALUES (?,?,?,?,?)",
                         (store, d, emp, h, now))
        conn.commit()
        # payroll's corrections win over the grid we just wrote
        apply_overrides(conn, store, start, end)
        # The rewrite inserted rows without employee numbers/IDs; put them
        # back from the roster, or every scrape would strip the last few
        # weeks of the IDs the payroll export depends on.
        from . import employees
        employees.link_timecard_ids(conn, store)
    return fresh, drops
