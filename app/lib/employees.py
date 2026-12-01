"""
lib/employees.py
---------------------------------------------------------------------------
The employee roster: who exists, their IDs, and whether they are still
employed.

Two sources, deliberately:

  Employee Maintenance LIST  (1 request per store)
      store, employee number, system employee ID, name, job title, status,
      user id, role. Cheap, so it is refreshed wholesale.

  Employee DETAIL page       (1 request per person, on demand only)
      per-store assignment history with the TERMINATION DATE. Fetched only for
      the handful of people a check actually asks about - a store's roster runs
      to hundreds of rows once terminated staff accumulate, and pulling every
      detail page would take longer than the rest of the scrape combined.

The roster is a SNAPSHOT: `captured_on` records when it was taken, so a status
read today is not mistaken for the status during an old pay period.
---------------------------------------------------------------------------
"""
import re
import sqlite3
from datetime import date, datetime

from . import common as C


def norm_name(n):
    """Same join key the payroll checker uses - names are the only stable key."""
    return " ".join(str(n or "").split()).lower()

LIST_COLUMNS = ["listed_store", "employee_number", "employee_name",
                "employee_id", "job_title", "status", "user_id", "role",
                "card_number"]

DATE_RE = re.compile(r"(\d{1,2}/\d{1,2}/\d{4})")


# Roles that are not store staff - excluded from the roster entirely.
EXCLUDED_ROLES = {"owner", "area director", "corporate"}


def init(conn):
    """The employees/manual_fixes tables live in lib/schema.py now."""
    from . import schema
    schema.init(conn)


def _iso(mdy):
    m = DATE_RE.search(str(mdy or ""))
    if not m:
        return None
    d = C.parse_mdy(m.group(1))
    return d.isoformat() if d else None


def capture_store(bot, conn, store, mode="Active"):
    """Refresh one store's roster. Returns (recorded, seen_employee_ids).

    `mode` mirrors the page's "Search for:" dropdown; Active is what the POS
    treats as current staff. Owners, Area Directors and Corporate are skipped -
    they never clock hours and have no detail page.

    Dates are NOT fetched here: they live on each person's detail page, one
    request each. fetch_jobs() fills them in for the few people who need them.
    """
    rows = bot.employee_list(store, mode=mode)
    if not rows:
        return 0, set()
    now = datetime.now().isoformat(timespec="seconds")
    today = date.today().isoformat()
    seen, n = set(), 0
    for r in rows:
        c = (r.get("cells") or []) + [""] * 9
        eid = (c[3] or "").strip()
        role = (c[7] or "").strip()
        if not eid or role.lower() in EXCLUDED_ROLES:
            continue
        conn.execute("""INSERT INTO employees
            (store, employee_id, employee_number, employee_name, role, status,
             start_date, termination_date, detail_href, captured_on, scraped_at)
            VALUES (?,?,?,?,?,?,'',NULL,?,?,?)
            ON CONFLICT(store, employee_id, start_date) DO UPDATE SET
              employee_number=excluded.employee_number,
              employee_name=excluded.employee_name,
              role=excluded.role, status=excluded.status,
              detail_href=excluded.detail_href,
              captured_on=excluded.captured_on, scraped_at=excluded.scraped_at""",
            (str(store), eid, (c[1] or "").strip(), (c[2] or "").strip(),
             role, (c[5] or "").strip(), r.get("href"), today, now))
        seen.add(eid)
        n += 1
    conn.commit()
    return n, seen


def capture_worked_missing(bot, conn, store, since, mode="All"):
    """Add anyone with hours in our data that the Active search missed.

    The Active list defines current staff, but it is not the whole picture:
    someone who left mid-period still worked days we hold, and without a roster
    row they get no employee number and the absentee check cannot say why they
    stopped.

    This uses "All Employees", NOT "Terminated" - some people show up in
    neither of the narrower lists (a status like 'On Hold' belongs to neither),
    so the superset is the only reliable place to find them. Still one request
    per store; only names that actually appear in the time card on/after
    `since` are kept, which is a handful per store rather than the hundreds of
    historical leavers the full list contains.

    Returns (added, seen_employee_ids)."""
    # `since=None` means "any hours we hold". The time card is captured in
    # Monday-aligned 4-week windows, so it reaches back BEFORE the configured
    # start_date - filtering on that date silently ignores real hours.
    if since:
        worked = {r[0] for r in conn.execute(
            "SELECT DISTINCT employee_name FROM time_card "
            "WHERE store=? AND biz_date >= ?", (str(store), since))}
    else:
        worked = {r[0] for r in conn.execute(
            "SELECT DISTINCT employee_name FROM time_card WHERE store=?",
            (str(store),))}
    if not worked:
        return 0, set()
    rows = bot.employee_list(store, mode=mode)
    if not rows:
        return 0, set()
    now = datetime.now().isoformat(timespec="seconds")
    today = date.today().isoformat()
    seen, n = set(), 0
    for r in rows:
        c = (r.get("cells") or []) + [""] * 9
        eid, name, role = (c[3] or "").strip(), (c[2] or "").strip(), (c[7] or "").strip()
        if not eid or name not in worked or role.lower() in EXCLUDED_ROLES:
            continue
        conn.execute("""INSERT INTO employees
            (store, employee_id, employee_number, employee_name, role, status,
             start_date, termination_date, detail_href, captured_on, scraped_at)
            VALUES (?,?,?,?,?,?,'',NULL,?,?,?)
            ON CONFLICT(store, employee_id, start_date) DO UPDATE SET
              employee_number=excluded.employee_number,
              employee_name=excluded.employee_name,
              role=excluded.role, status=excluded.status,
              detail_href=excluded.detail_href,
              captured_on=excluded.captured_on, scraped_at=excluded.scraped_at""",
            (str(store), eid, (c[1] or "").strip(), name, role,
             (c[5] or "").strip(), r.get("href"), today, now))
        seen.add(eid)
        n += 1
    conn.commit()
    return n, seen


def prune_store(conn, store, keep_ids, worked_since=None):
    """Drop roster rows for a store that the latest capture did not return.

    Anyone with hours in the time card since `worked_since` is kept regardless:
    they have left, but the absentee check still needs their record to say so
    (Sophia Norris is exactly this case). Returns (removed, kept_for_hours)."""
    keep = set(keep_ids or ())
    rows = conn.execute(
        "SELECT employee_id, employee_name FROM employees WHERE store=?",
        (str(store),)).fetchall()
    removed = kept = 0
    for eid, name in rows:
        if eid in keep:
            continue
        if worked_since is not False:
            h = conn.execute(
                "SELECT 1 FROM time_card WHERE store=? AND employee_name=? "
                + ("AND biz_date >= ? " if worked_since else "") + "LIMIT 1",
                ((str(store), name, worked_since) if worked_since
                 else (str(store), name))).fetchone()
            if h:
                kept += 1
                continue
        conn.execute("DELETE FROM employees WHERE store=? AND employee_id=?",
                     (str(store), eid))
        removed += 1
    conn.commit()
    return removed, kept


def fetch_jobs(bot, conn, employee_id, employee_name, href, store=None):
    """Read one person's assignment history and record the start/termination
    dates on their employee row(s). This is the only source of those dates, and
    it costs one page load per person - so call it for people you care about,
    not the whole roster.

    A rehire produces several assignments at the same store; each becomes its
    own row, keyed by start_date."""
    if not href:
        return []
    rows = bot.employee_jobs(href) or []
    now = datetime.now().isoformat(timespec="seconds")
    out = []
    for c in rows:
        c = list(c) + [""] * 7
        st, start, end = str(c[0]).strip(), _iso(c[4]), _iso(c[5])
        if store and st != str(store):
            continue
        rec = {"store": st, "start_date": start or "", "termination_date": end}
        # move the placeholder row ('' start) onto its real start date
        conn.execute("""UPDATE OR IGNORE employees SET start_date=?,
                          termination_date=?, scraped_at=?
                        WHERE store=? AND employee_id=? AND start_date=''""",
                     (rec["start_date"], end, now, st, str(employee_id)))
        conn.execute("""UPDATE employees SET termination_date=?, scraped_at=?
                        WHERE store=? AND employee_id=? AND start_date=?""",
                     (end, now, st, str(employee_id), rec["start_date"]))
        out.append(rec)
    conn.commit()
    return out


def first_worked_dates(bot, store, history_start, history_end, chunk_years=True):
    """{norm_name: (display_name, employee_number, first_iso_date)} for a store.

    The start date we want is the first day the person actually worked, not
    whatever the assignment record claims - those disagree, and the worked day
    is the one backed by hours.

    Reads it from the Payroll screen, which is the only view that spans years:
    one summary request for the whole history, then each employee's detail page
    (a per-day list) for their earliest date. The detail pages are plain GETs
    fetched from inside the results page, so the summary is requested once.

    If the POS refuses a multi-year range, falls back to one request per
    calendar year and keeps the earliest date seen."""
    def scan(a, b):
        rows = bot.payroll_range(str(store), C.mdy(a), C.mdy(b))
        if not rows:
            return {}
        # one page per ROW - a person with two employee numbers has two
        pairs = [(str(i), r["href"]) for i, r in enumerate(rows) if r.get("href")]
        days = bot.payroll_days(pairs)
        found = {}
        for i, r in enumerate(rows):
            d = days.get(str(i))
            if not d:
                continue
            iso = sorted(C.parse_mdy(m).isoformat() for m, h in d)
            k = norm_name(r["name"])
            if iso and (k not in found or iso[0] < found[k][2]):
                found[k] = (r["name"], (r.get("number") or "").strip(), iso[0])
        return found

    out = {}

    def merge(found):
        for k, v in found.items():
            if k not in out or v[2] < out[k][2]:
                out[k] = v if k not in out else (out[k][0] or v[0],
                                                 out[k][1] or v[1], v[2])

    try:
        merge(scan(history_start, history_end))
        if out:
            return out
    except Exception:                                                 # noqa
        if not chunk_years:
            raise
    if not chunk_years:
        return out
    # year-by-year fallback
    y = history_start.year
    while y <= history_end.year:
        a = max(history_start, date(y, 1, 1))
        b = min(history_end, date(y, 12, 31))
        try:
            merge(scan(a, b))
        except Exception:                                             # noqa
            pass
        y += 1
    return out


def apply_start_dates(conn, store, found, overwrite=False):
    """Write first-worked dates onto the roster.

    Only ever moves a start date EARLIER (or fills a blank), because a later
    date would mean we simply looked at a narrower window. `overwrite` allows
    replacing a date that is already earlier - use it only to correct bad data.
    Returns (updated, [(name, old, new)])."""
    now = datetime.now().isoformat(timespec="seconds")
    changed = []
    for _k, (name, _num, iso) in found.items():
        # a rehire has several rows at the same store; the first worked day
        # belongs to the ORIGINAL assignment, so prefer a blank start_date and
        # otherwise the earliest one
        row = conn.execute(
            "SELECT id, start_date FROM employees WHERE store=? AND employee_name=? "
            "ORDER BY (COALESCE(start_date,'')='') DESC, start_date ASC LIMIT 1",
            (str(store), name)).fetchone()
        if not row:
            continue
        old = (row[1] or "").strip()
        if old and not overwrite and old <= iso:
            continue
        if old == iso:
            continue
        try:
            conn.execute("UPDATE employees SET start_date=?, scraped_at=? "
                         "WHERE id=?", (iso, now, row[0]))
        except sqlite3.IntegrityError:
            # a row already exists on that start_date (a rehire); leave both
            continue
        changed.append((name, old or "(blank)", iso))
    conn.commit()
    return len(changed), changed


def dedupe_roster(conn, store=None):
    """Collapse the roster to ONE row per person.

    Two things create duplicates, and neither is the scraper's doing:

      Within a store  - the POS issues a NEW employee_number for a rehire, so
                        someone who left and came back has an Active row and a
                        Terminated one (Alison Marion at 5116: 4044 active,
                        2110 terminated). If any row is Active, the terminated
                        ones are history and get dropped.

      Across stores   - a person who covers shifts elsewhere gets a row at each
                        store, again with different numbers (Tanner Dashner has
                        four). Keep only their HOME store: where most of their
                        hours are, falling back to their earliest appearance
                        when there are no hours to judge by.

    Matching is by NAME, because employee_number is per-assignment, not per
    person - it cannot identify anyone across stores or across a rehire.
    Returns (removed_terminated, removed_other_store, notes)."""
    where = " WHERE store = ?" if store else ""
    args = (str(store),) if store else ()

    # ---- 1. within a store: Active beats Terminated ----
    removed_term = 0
    groups = conn.execute(
        f"SELECT store, employee_name, COUNT(*) FROM employees{where} "
        f"GROUP BY store, employee_name HAVING COUNT(*) > 1", args).fetchall()
    for st, name, _n in groups:
        rows = conn.execute(
            "SELECT id, status, start_date, employee_id FROM employees "
            "WHERE store=? AND employee_name=?", (st, name)).fetchall()
        active = [r for r in rows if (r[1] or "").lower() == "active"]
        pool = active if active else rows
        # newest wins: latest start date, then highest system id
        keep = sorted(pool, key=lambda r: ((r[2] or ""), int(r[3] or 0)))[-1][0]
        for rid, *_ in rows:
            if rid != keep:
                conn.execute("DELETE FROM employees WHERE id=?", (rid,))
                removed_term += 1

    # ---- 2. across stores: keep the home store only ----
    removed_other, notes = 0, []
    multi = [r[0] for r in conn.execute(
        "SELECT employee_name FROM employees GROUP BY employee_name "
        "HAVING COUNT(DISTINCT store) > 1")]
    for name in multi:
        by_hours = conn.execute(
            "SELECT store, COALESCE(SUM(hours),0) h, MIN(biz_date) f "
            "FROM time_card WHERE employee_name=? GROUP BY store "
            "ORDER BY h DESC, f ASC", (name,)).fetchall()
        stores = [r[0] for r in conn.execute(
            "SELECT DISTINCT store FROM employees WHERE employee_name=?", (name,))]
        if by_hours and by_hours[0][0] in stores:
            home = by_hours[0][0]
            why = f"most hours ({round(by_hours[0][1], 2)}h)"
        elif by_hours:
            # All their hours are at a store the POS doesn't list them at -
            # a roster gap, not a scraping error. Keep a row we actually have
            # so the ID still links, and say plainly what happened.
            home = sorted(stores)[0]
            why = (f"WARNING: hours are at {by_hours[0][0]} "
                   f"({round(by_hours[0][1], 2)}h) but they are not on that "
                   f"store's roster - homed at {home} instead")
        else:
            home = sorted(stores)[0]
            why = "no hours recorded - earliest store"
        for st in stores:
            if st != home:
                removed_other += conn.execute(
                    "DELETE FROM employees WHERE employee_name=? AND store=?",
                    (name, st)).rowcount
        notes.append(f"{name}: home {home} ({why})")

    conn.commit()
    return removed_term, removed_other, notes


def drop_without_hours(conn, since, store=None):
    """Remove roster rows for people with no hours in the data.

    The roster exists to describe the people behind the time card - IDs for
    their hours, and an answer to "why did they stop?". Someone the POS lists
    as Active who has never clocked a shift in our window is not headcount for
    any purpose we have; keeping them inflates every per-store count.

    Hours are checked ACROSS stores, not just the row's own store: a person is
    homed at one store by dedupe_roster but may have worked at another, and
    dropping them for that would lose the record their hours point at.

    Returns (removed, [(store, name), ...])."""
    # `since=None` = any hours at all. See capture_worked_missing: the time
    # card holds days earlier than the configured start_date, and someone whose
    # only shifts fall in that earlier stretch is still real headcount.
    if since:
        q = """SELECT store, employee_id, employee_name FROM employees e
                WHERE NOT EXISTS (SELECT 1 FROM time_card t
                                  WHERE t.employee_name = e.employee_name
                                    AND t.biz_date >= ?)"""
        args = [since]
    else:
        q = """SELECT store, employee_id, employee_name FROM employees e
                WHERE NOT EXISTS (SELECT 1 FROM time_card t
                                  WHERE t.employee_name = e.employee_name)"""
        args = []
    if store:
        q += " AND e.store = ?"
        args.append(str(store))
    doomed = conn.execute(q, args).fetchall()
    for st, eid, _nm in doomed:
        conn.execute("DELETE FROM employees WHERE store=? AND employee_id=?",
                     (st, eid))
    conn.commit()
    return len(doomed), [(st, nm) for st, _e, nm in doomed]


def link_timecard_ids(conn, store=None):
    """Fill time_card.employee_number / employee_id from the roster, matching
    on NAME. Returns (rows_updated, unmatched_names).

    The time card carries no ID at all, so the name is the only join there is.
    Anyone the roster doesn't know is reported rather than silently left
    blank. Called after every time card capture as well as by roster.py, since
    a capture re-inserts rows without IDs."""
    # Match on NAME only. The roster holds one row per person at their home
    # store, so someone covering a shift elsewhere still resolves to their own
    # record - joining on (store, name) would leave those hours unstamped.
    sql = """
        UPDATE time_card
           SET employee_number = (SELECT e.employee_number FROM employees e
                                   WHERE e.employee_name = time_card.employee_name),
               employee_id     = (SELECT e.employee_id FROM employees e
                                   WHERE e.employee_name = time_card.employee_name)
         WHERE EXISTS (SELECT 1 FROM employees e
                        WHERE e.employee_name = time_card.employee_name)"""
    args = []
    if store:
        sql += " AND time_card.store = ?"
        args.append(str(store))
    cur = conn.execute(sql, args)
    updated = cur.rowcount

    q = """SELECT DISTINCT t.store, t.employee_name FROM time_card t
            WHERE NOT EXISTS (SELECT 1 FROM employees e
                               WHERE e.employee_name = t.employee_name)"""
    a2 = []
    if store:
        q += " AND t.store = ?"
        a2.append(str(store))
    unmatched = [f"{s} {n}" for s, n in conn.execute(q, a2)]
    conn.commit()
    return updated, unmatched


def status_of(conn, store, employee_name):
    """Roster row for one person at one store, most recent stint first."""
    r = conn.execute(
        "SELECT status, employee_id, employee_number, detail_href, captured_on, "
        "start_date, termination_date FROM employees "
        "WHERE store=? AND employee_name=? ORDER BY start_date DESC LIMIT 1",
        (str(store), employee_name)).fetchone()
    if not r:
        return None
    return {"status": r[0], "employee_id": r[1], "employee_number": r[2],
            "detail_href": r[3], "captured_on": r[4],
            "start_date": r[5] or None, "termination_date": r[6]}


def termination_date(conn, employee_id, store):
    r = conn.execute(
        "SELECT termination_date FROM employees WHERE employee_id=? AND store=? "
        "AND termination_date IS NOT NULL ORDER BY termination_date DESC LIMIT 1",
        (str(employee_id), str(store))).fetchone()
    return r[0] if r else None


def worked_previously(conn, store, employee_name, before_iso, days=28):
    """Did this person clock hours in the `days` before the period started?
    Used to tell 'stopped showing up' apart from 'left months ago'."""
    from datetime import timedelta
    lo = (C.parse_iso(before_iso) - timedelta(days=days)).isoformat()
    r = conn.execute(
        "SELECT ROUND(COALESCE(SUM(hours),0),2) FROM time_card "
        "WHERE store=? AND employee_name=? AND biz_date >= ? AND biz_date < ?",
        (str(store), employee_name, lo, before_iso)).fetchone()
    return r[0] or 0.0


# --------------------------------------------------------------------------
# pay rates (Employee Job Information on the detail page)
# --------------------------------------------------------------------------
def _num(v):
    try:
        return round(float(str(v).replace(",", "").replace("$", "").strip()), 2)
    except ValueError:
        return None


def pick_rate(jobs, store):
    """(pay_rate, pay_type, rate_notes) from one person's job rows.

    A job is OPEN when its end-date cell is not "(Ended: ...)" (an open one
    shows the TERMINATE action there). The rate is the open job at the row's
    own store, else any open job, else - with the note "no open job" - the most
    recently started one. Other open jobs at a different rate are listed in
    the notes, so a person paid differently at two stores is never hidden."""
    if not jobs:
        return None, None, "no jobs listed"

    def started(j):
        d = C.parse_mdy(j[4])
        return d.isoformat() if d else ""

    open_ = [j for j in jobs if "ended" not in str(j[5]).lower()]
    here = [j for j in open_ if str(j[0]).strip() == str(store)]
    pool = here or open_
    notes = []
    if pool:
        main = max(pool, key=started)
    else:
        same = [j for j in jobs if str(j[0]).strip() == str(store)]
        main = max(same or jobs, key=started)
        notes.append("no open job")
    rate = _num(main[1])
    for j in sorted(open_, key=lambda j: str(j[0])):
        if j is main:
            continue
        r = _num(j[1])
        if r is not None and r != rate:
            notes.append(f"{str(j[0]).strip()}={r:.2f}")
    return rate, (str(main[2]).strip() or None), "; ".join(notes) or None


def _ended(cell):
    """'(Ended: 06/24/2026)' -> '2026-06-24'; an open job -> None."""
    m = DATE_RE.search(str(cell or ""))
    if "ended" not in str(cell or "").lower() or not m:
        return None
    d = C.parse_mdy(m.group(1))
    return d.isoformat() if d else None


def late_terminations(conn, name, jobs):
    """Jobs whose END DATE is earlier than the last day this person worked at
    that store. Flexepos hides every day after a job's end date from the
    Payroll screen and the time card, so a back-dated termination makes real
    hours disappear (found 11/13/2026: three 5069 staff ended 6/1, 6/16 and
    6/24 who worked until 7/12, 8/11 and 8/2). Returns [dict]."""
    out = []
    for j in jobs or []:
        end = _ended(j[5])
        if not end:
            continue
        st = str(j[0]).strip()
        row = conn.execute(
            "SELECT MAX(biz_date), COUNT(*), COALESCE(SUM(hours),0) FROM time_card "
            "WHERE store=? AND employee_name=? AND biz_date > ? AND hours > 0",
            (st, name, end)).fetchone()
        if row and row[0]:
            out.append({"store": st, "name": name, "ended": end,
                        "last_worked": row[0], "days_after": row[1],
                        "hours_after": round(row[2], 2)})
    return out


def capture_pay_rates(bot, conn, store=None):
    """Read every roster row's detail page: store its current rate, and check
    every job's end date against the hours (late_terminations).
    Returns (updated, unreadable [(store, name)], late [dict])."""
    q = ("SELECT id, store, employee_name, detail_href FROM employees "
         "WHERE detail_href IS NOT NULL AND detail_href != ''")
    args = []
    if store:
        q += " AND store = ?"
        args.append(str(store))
    rows = conn.execute(q, args).fetchall()
    got = bot.employee_jobs_many([r[3] for r in rows])
    errors = getattr(bot, "jobs_errors", [])
    if errors:
        print(f"    reading the pages in bulk failed: {errors[0]}")
    missing = [r for r in rows if got.get(r[3]) is None]
    if rows and len(missing) > len(rows) / 2:
        # the fast way did not work: open the pages one at a time (slow but
        # the same navigation the termination dates have always used)
        print(f"    opening {len(missing)} page(s) one at a time instead "
              f"(about 2 s each) ...")
        for _rid, _st, _name, href in missing:
            try:
                got[href] = bot.employee_jobs(href)
            except Exception as e:                                    # noqa
                got[href] = None
                if not errors:
                    errors.append(str(e).splitlines()[0][:200])
                    print(f"    page failed: {errors[0]}")
    now = datetime.now().isoformat(timespec="seconds")
    done, bad, late = 0, [], []
    for rid, st, name, href in rows:
        jobs = got.get(href)
        if jobs is None:
            bad.append((st, name))
            continue
        rate, ptype, notes = pick_rate(jobs, st)
        conn.execute("UPDATE employees SET pay_rate=?, pay_type=?, rate_notes=?, "
                     "rate_read_at=? WHERE id=?", (rate, ptype, notes, now, rid))
        done += 1
        late += late_terminations(conn, name, jobs)
    conn.commit()
    return done, bad, late
