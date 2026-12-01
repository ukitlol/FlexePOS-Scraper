"""
db.py
---------------------------------------------------------------------------
SQLite schema creation, value parsing and idempotent writes.

Idempotency model: for every (store, biz_date) we DELETE existing rows in the
report's tables and re-INSERT the freshly scraped rows. Re-running any date is
therefore safe and never duplicates. A `scrape_runs` log records what ran.
---------------------------------------------------------------------------
"""
import re
from datetime import datetime
from typing import List

from .common import num as parse_num          # single number parser (see common.num)
from .reports import Report, Section


# --------------------------------------------------------------------------
# value parsing
# --------------------------------------------------------------------------
def _is_total(first_cell: str) -> bool:
    return bool(re.search(r"total", str(first_cell or ""), re.I))


# --------------------------------------------------------------------------
# schema
# --------------------------------------------------------------------------
def init_db(conn):
    """Create the database. The shape lives in lib/schema.py.

    Also carries the payroll corrections logged before hours_override existed
    into that table, and re-imposes them on the time card - once, the first
    time an older database is opened."""
    from . import schema
    schema.init(conn)
    from . import recover, timecards
    if recover.seed_overrides_from_fixes(conn):
        for (st,) in conn.execute(
                "SELECT DISTINCT store FROM hours_override").fetchall():
            lo, hi = conn.execute(
                "SELECT MIN(biz_date), MAX(biz_date) FROM hours_override "
                "WHERE store=?", (st,)).fetchone()
            timecards.apply_overrides(conn, st, datetime.fromisoformat(lo).date(),
                                      datetime.fromisoformat(hi).date())


# --------------------------------------------------------------------------
# record building
# --------------------------------------------------------------------------
def build_records(section: Section, rows, store, biz_date) -> List[dict]:
    if rows is None:
        return []
    out = []

    if section.transform == "timecard":
        for cells in rows:
            name = (cells[0] if cells else "").strip()
            if not name:
                continue
            if re.match(r"\d{1,2}/\d{1,2}/\d{4}", name):
                continue
            if name.lower().startswith("total daily hour"):
                continue
            hours = sum((parse_num(x) or 0.0) for x in cells[1:8])
            out.append({"employee_name": name, "hours": hours})
        return out

    for cells in rows:
        if not cells:
            continue
        if section.drop_totals and _is_total(cells[0]):
            continue
        rec = {}
        for col in section.columns:
            src = col.src
            if isinstance(src, tuple):            # ("const", value)
                rec[col.name] = src[1]
            else:
                val = cells[src] if 0 <= src < len(cells) else (
                    cells[src] if src < 0 and abs(src) <= len(cells) else None)
                rec[col.name] = val if col.kind == "text" else parse_num(val)
        out.append(rec)
    return out


def _roll_up_deposits(conn, store, biz_date):
    """Recompute the day's bank deposit / payouts in sales_daily.

    Called whenever EITHER input changes: store_transactions (the deposit
    rows) or store_sales (which carries the Register Audit CID used as the
    fallback). It must also run when store_transactions comes back EMPTY -
    an empty day is exactly when the CID fallback is needed, and returning
    early before this is how 65 store-days lost their deposit."""
    from . import sales_daily as SD
    SD.upsert(conn, store, biz_date, SD.deposits_and_payouts(conn, store, biz_date))


class EmptyReport(Exception):
    """Raised when a scrape returned no data but the DB already has rows for
    that (store, date) - i.e. a failed/partial page load. We refuse to
    overwrite good data with nothing."""


# --------------------------------------------------------------------------
# writing
# --------------------------------------------------------------------------
def write_report(conn, report: Report, extracted: dict, store, biz_date) -> int:
    """Persist one report for one store-day.

    Reports marked `flatten` contribute COLUMNS to the single sales_daily row
    for that day instead of rows of their own, and are upserted so the two
    contributing reports do not overwrite each other."""
    if report.flatten:
        from . import sales_daily as SD
        if report.key == "store_sales":
            vals = SD.from_store_sales(report, extracted, biz_date)
        else:
            vals = SD.from_card_report(report, extracted)
        if not vals:
            existing = conn.execute(
                "SELECT COUNT(*) FROM sales_daily WHERE store=? AND biz_date=?",
                (store, biz_date)).fetchone()[0]
            if existing:
                raise EmptyReport(
                    f"{report.key} {store} {biz_date}: extracted nothing but "
                    f"sales_daily already has this day - not overwriting")
            return 0
        SD.upsert(conn, store, biz_date, vals)
        if report.key == "store_sales":
            _roll_up_deposits(conn, store, biz_date)   # CID may have arrived
        return len(vals)
    return _write_rows(conn, report, extracted, store, biz_date)


def _write_rows(conn, report: Report, extracted: dict, store, biz_date) -> int:
    """Delete + insert every section of one report for (store, biz_date).
    Returns total rows written. Raises EmptyReport rather than blanking
    existing rows when the scrape came back empty."""
    c = conn.cursor()
    now = datetime.now().isoformat(timespec="seconds")
    tables = {s.table for s in report.sections}
    if report.summary_table:
        tables.add(report.summary_table)

    # Build all records first so we can detect an empty/failed scrape BEFORE
    # deleting anything.
    section_recs = [(s, build_records(s, extracted.get(s.key), store, biz_date))
                    for s in report.sections]
    total_new = sum(len(r) for _, r in section_recs)
    has_scalar = bool(report.summary_table and report.scalars and any(
        parse_num(extracted.get(sc.key)) is not None for sc in report.scalars))

    if total_new == 0 and not has_scalar:
        existing = sum(c.execute(f'SELECT COUNT(*) FROM "{t}" '
                                 f'WHERE store=? AND biz_date=?',
                                 (store, biz_date)).fetchone()[0] for t in tables)
        if existing:
            raise EmptyReport(
                f"{report.key} {store} {biz_date}: extracted 0 rows but DB has "
                f"{existing} - not overwriting (likely a slow/failed page load)")
        if report.key == "store_transactions":
            _roll_up_deposits(conn, store, biz_date)   # no rows -> CID fallback
        return 0                      # nothing before, nothing now

    for t in tables:
        c.execute(f'DELETE FROM "{t}" WHERE store=? AND biz_date=?',
                  (store, biz_date))

    total = 0
    for section, recs in section_recs:
        for rec in recs:
            names = ["store", "biz_date"] + list(rec.keys()) + ["scraped_at"]
            vals = [store, biz_date] + list(rec.values()) + [now]
            ph = ", ".join("?" * len(names))
            cols = ", ".join(f'"{n}"' for n in names)
            c.execute(f'INSERT INTO "{section.table}" ({cols}) VALUES ({ph})', vals)
            total += 1

    if report.summary_table and report.scalars:
        rec = {sc.column: parse_num(extracted.get(sc.key)) for sc in report.scalars}
        names = ["store", "biz_date"] + list(rec.keys()) + ["scraped_at"]
        vals = [store, biz_date] + list(rec.values()) + [now]
        ph = ", ".join("?" * len(names))
        cols = ", ".join(f'"{n}"' for n in names)
        c.execute(f'INSERT INTO "{report.summary_table}" ({cols}) VALUES ({ph})', vals)
        total += 1

    conn.commit()

    # Bank deposits and payouts are recorded once, in store_transactions, and
    # rolled into sales_daily so the sheet can read them without a join.
    if report.key == "store_transactions":
        _roll_up_deposits(conn, store, biz_date)
    return total


def empty_is_genuine(conn, report, extracted, store, biz_date):
    """True when a report RENDERED with no rows and that is the real answer.

    Only for reports marked may_be_empty, and only when the page actually
    rendered (some section came back as a list, not None). Delivery orders get
    one more check: an empty list is only believable if the day's sales show
    no third-party payments - otherwise orders exist and the page failed."""
    if not getattr(report, "may_be_empty", False):
        return False
    if not any((extracted or {}).get(s.key) is not None for s in report.sections):
        return False                                   # never rendered
    if report.key == "third_party":
        r = conn.execute("SELECT third_party FROM sales_daily "
                         "WHERE store=? AND biz_date=?", (store, biz_date)).fetchone()
        if r and (r[0] or 0) > 0.005:
            return False
    return True


def log_run(conn, store, biz_date, report_key, status, rows=0, error=None):
    conn.execute(
        """INSERT INTO scrape_runs (store, biz_date, report, status, rows, error, ts)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(store, biz_date, report) DO UPDATE SET
             status=excluded.status, rows=excluded.rows,
             error=excluded.error, ts=excluded.ts""",
        (store, biz_date, report_key, status, rows, error,
         datetime.now().isoformat(timespec="seconds")))
    conn.commit()


def already_ok(conn, store, biz_date, report_key) -> bool:
    row = conn.execute(
        "SELECT status FROM scrape_runs WHERE store=? AND biz_date=? AND report=?",
        (store, biz_date, report_key)).fetchone()
    return bool(row and row[0] == "ok")
