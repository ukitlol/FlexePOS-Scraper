"""
lib/recover.py
---------------------------------------------------------------------------
Re-scraping strategies for repairing one (report, store, day).

Flexepos needs different handling depending on what is broken, and picking the
wrong one is how good data gets destroyed. The rules, in one place:

  time card          -> NEVER per day. A single-day pull omits transfer and
                        recently-terminated employees, so re-pulling a day
                        would delete real hours. Always a wide window capture.
  date-keyed report  -> try the single day; if the page renders empty (the
                        Flexepos single-day bug), pull a wider range and split
                        the rows back out by their Date column.
  aggregate report   -> single day only. A wide pull sums across the range and
                        cannot be attributed back to a day.
---------------------------------------------------------------------------
"""
import re
from datetime import datetime, timedelta

from . import common as C
from . import db as dbmod
from . import timecards
from .reports import report_by_key

DATE_RE = re.compile(r"(\d{1,2}/\d{1,2}/\d{4})")

# Rows in these reports carry their own date, so a wide pull can be split back
# into single days when a day refuses to render on its own.
DATE_KEYED = {"store_sales", "store_transactions", "third_party", "tip_breakdown"}

# These aggregate over whatever range is requested - single day only.
AGGREGATE = {"payroll", "product_mix", "electronic_payment"}

# Handled by the wide time card capture, never by a per-day pull.
TIMECARD = "time_card"

# Flags whose correct value is already IN the flag, carried over from the
# payroll detail page. Nothing needs re-scraping to repair these.
PAYROLL_DAY = "payroll_day"


def apply_payroll_days(conn, flags, store=None, dry_run=False):
    """Write the payroll detail's hours straight into time_card.

    `verify.py payroll` has already read each disagreeing employee's day-by-day
    hours off the Payroll screen, so the corrected figure is sitting in the
    flag. Re-pulling the time card to "fix" these would be circular: the time
    card is the thing under suspicion, and a re-pull would just restore the
    number payroll says is wrong.

    live_value is authoritative:
      * > 0  -> that employee-day becomes exactly that many hours
      * == 0 -> payroll has no such day, so the time card row is removed
    Idempotent: running twice leaves the same rows. Every change is written to
    manual_fixes. Returns (applied, skipped, [notes])."""
    applied = skipped = 0
    notes = []
    now = datetime.now().isoformat(timespec="seconds")
    for f in flags:
        if (f.get("report_key") or "").strip() != PAYROLL_DAY:
            continue
        st = str(f.get("store") or "").strip()
        day = (f.get("biz_date") or "").strip()
        emp = (f.get("field") or "").strip()
        if store and st != store:
            continue
        try:
            hours = round(float(f.get("live_value")), 2)
        except (TypeError, ValueError):
            skipped += 1
            notes.append(f"{st} {day} {emp}: no usable payroll value")
            continue
        if not (st and day and emp):
            skipped += 1
            continue

        # keep the identifiers already known for this person at this store
        ident = conn.execute(
            "SELECT employee_number, employee_id FROM time_card "
            "WHERE store=? AND employee_name=? AND employee_number IS NOT NULL "
            "LIMIT 1", (st, emp)).fetchone()
        if not ident:
            ident = conn.execute(
                "SELECT employee_number, employee_id FROM employees "
                "WHERE store=? AND employee_name=? LIMIT 1", (st, emp)).fetchone()
        num, eid = (ident or (None, None))

        before = conn.execute(
            "SELECT COALESCE(SUM(hours),0) FROM time_card "
            "WHERE store=? AND biz_date=? AND employee_name=?",
            (st, day, emp)).fetchone()[0]
        if dry_run:
            applied += 1
            continue
        conn.execute("DELETE FROM time_card WHERE store=? AND biz_date=? "
                     "AND employee_name=?", (st, day, emp))
        if hours > 0:
            conn.execute(
                "INSERT INTO time_card (store, biz_date, employee_name, "
                "employee_number, employee_id, hours, scraped_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (st, day, emp, num, eid, hours, now))
        # Record it as an OVERRIDE as well, or the next daily scrape rewrites
        # this span from the time card and silently puts the old figure back.
        # The time card's figure is kept for the record on the first override
        # only - later re-corrections must not overwrite it with payroll's.
        conn.execute(
            "INSERT INTO hours_override (store, biz_date, employee_name, hours, "
            "time_card_hours, source, applied_at) "
            "VALUES (?,?,?,?,?,'payroll_detail',?) "
            "ON CONFLICT(store, biz_date, employee_name) DO UPDATE SET "
            "hours=excluded.hours, applied_at=excluded.applied_at",
            (st, day, emp, hours, round(float(before or 0), 2), now))
        # manual_fixes is UNIQUE(store, biz_date, report), so several employees
        # corrected on the same store-day - or the same fix re-run - must merge
        # into one row rather than collide.
        entry = (f"{emp}: {round(float(before or 0), 2)}h -> {hours}h")
        prev = conn.execute(
            "SELECT note FROM manual_fixes WHERE store=? AND biz_date=? "
            "AND report=?", (st, day, "time_card")).fetchone()
        parts = [p for p in ((prev[0] if prev else "") or "").split(" | ")
                 if p and not p.startswith(f"{emp}:")]
        head = ("from the payroll detail page (payroll is authoritative "
                "for hours)")
        parts = [p for p in parts if p != head] + [entry, head]
        conn.execute(
            "INSERT INTO manual_fixes (store, biz_date, report, method, note, "
            "applied_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(store, biz_date, report) DO UPDATE SET "
            "method=excluded.method, note=excluded.note, "
            "applied_at=excluded.applied_at",
            (st, day, "time_card", "payroll_detail", " | ".join(parts), now))
        applied += 1
    if not dry_run:
        conn.commit()
    return applied, skipped, notes


_FIX_ENTRY = re.compile(r"^(?P<emp>.+?): (?P<old>-?[\d.]+)h -> (?P<new>-?[\d.]+)h$")


def seed_overrides_from_fixes(conn):
    """One-time migration: turn the payroll corrections already logged in
    manual_fixes into hours_override rows.

    Before hours_override existed, corrections lived only as free-text notes,
    so nothing could re-apply them after a scrape. Only runs while
    hours_override is empty; returns how many rows it created."""
    if conn.execute("SELECT COUNT(*) FROM hours_override").fetchone()[0]:
        return 0
    n = 0
    for st, day, note, at in conn.execute(
            "SELECT store, biz_date, note, applied_at FROM manual_fixes "
            "WHERE method='payroll_detail'").fetchall():
        for part in (note or "").split(" | "):
            m = _FIX_ENTRY.match(part.strip())
            if not m:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO hours_override (store, biz_date, "
                "employee_name, hours, time_card_hours, source, applied_at) "
                "VALUES (?,?,?,?,?,'payroll_detail',?)",
                (st, day, m["emp"], round(float(m["new"]), 2),
                 round(float(m["old"]), 2), at))
            n += 1
    conn.commit()
    return n


def row_date(cells):
    """ISO date from a report row's first cell, or None."""
    if not cells:
        return None
    m = DATE_RE.search(str(cells[0] or ""))
    if not m:
        return None
    d = C.parse_mdy(m.group(1))
    return d.isoformat() if d else None


def split_by_day(report, extracted):
    """{iso_date: {section_key: [rows]}} from one wide-range extraction."""
    per_day = {}
    for section in report.sections:
        for cells in (extracted.get(section.key) or []):
            iso = row_date(cells)
            if iso:
                per_day.setdefault(iso, {}).setdefault(section.key, []).append(cells)
    return per_day


def _rendered(report, data):
    return bool(data) and any(data.get(s.key) for s in report.sections)


def repair_report_day(bot, conn, report_key, store, iso, widen_days=3,
                      attempts=2):
    """Repair one (report, store, day). Returns (rows_written, how, why).

    `how` is "direct" (the day pulled normally), "widened" (needed the
    wide-range split), or "" on failure."""
    report = report_by_key(report_key)
    day = C.parse_iso(iso)
    mdy = C.mdy(day)

    # --- strategy 1: pull the single day ---
    why = ""
    for _ in range(attempts):
        try:
            data = bot.run_report(report, store, mdy, mdy)
            if _rendered(report, data):
                n = dbmod.write_report(conn, report, data, store, iso)
                if n:
                    return n, "direct", ""
            why = "page rendered no rows"
        except dbmod.EmptyReport as e:
            return 0, "", str(e)
        except Exception as e:                                        # noqa
            why = str(e).splitlines()[0]

    # --- strategy 2: widen the range and split, if the rows carry dates ---
    if report_key not in DATE_KEYED:
        return 0, "", (f"{why or 'no rows'} - {report_key} aggregates over a "
                       f"date range, so widening cannot be split back per day")

    lo, hi = day - timedelta(days=widen_days), day + timedelta(days=widen_days)
    try:
        data = bot.run_report(report, store, C.mdy(lo), C.mdy(hi))
    except Exception as e:                                            # noqa
        return 0, "", f"{why}; widened pull failed: {str(e).splitlines()[0]}"
    if not _rendered(report, data):
        return 0, "", f"{why}; widened {lo}..{hi} also rendered nothing"

    per_day = split_by_day(report, data)
    if iso not in per_day:
        return 0, "", (f"{why}; widened {lo}..{hi} rendered but had no rows "
                       f"dated {iso}")
    try:
        n = dbmod.write_report(conn, report, per_day[iso], store, iso)
    except dbmod.EmptyReport as e:
        return 0, "", str(e)
    return n, "widened", ""


def repair_timecard(bot, conn, store, start, end, tolerance=0.01):
    """Repair time card hours for a store over a span, the only safe way.
    Returns (employee_days_written, fixed_count). Raises PartialTimecard if the
    live pull looks incomplete, rather than overwriting good rows."""
    fresh, drops = timecards.capture(bot, conn, store, start, end,
                                     write=True, tolerance=tolerance)
    return len(fresh), len(drops)
