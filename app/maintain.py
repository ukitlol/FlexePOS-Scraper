#!/usr/bin/env python3
"""
maintain.py  -  database maintenance (run locally, DB Browser CLOSED)
---------------------------------------------------------------------------
    python app/maintain.py cleanup 2026-07-14 2026-07-15
        Remove those days from every table + the scrape log, so the next
        run re-pulls them cleanly.

    python app/maintain.py backup
        Take a dated binary snapshot in data/backup/ (seconds; safe while the DB
        is open). The newest [run] backup_keep snapshots are kept - 14 by
        default. Snapshots are also taken AUTOMATICALLY: once a day before the
        scrape, and before fix.py or a payroll close changes stored values.
        Add --sql to also write the portable text dump flexepos_backup.sql.

    python app/maintain.py backups
        List the snapshots available to restore.

    python app/maintain.py clear-roster
        Empty the `employees` table so the next 'python app/roster.py' rebuilds
        it from scratch. Add --unlink to also blank the employee_number /
        employee_id stamped on time_card rows.

    python app/maintain.py restore [SNAPSHOT]
        Replace flexepos.db with the newest snapshot (or the one named).
        The current file is snapshotted first, so a restore can be undone.
        Falls back to data/backup/flexepos_backup.sql if there are no snapshots.
---------------------------------------------------------------------------
"""
import argparse
import os
import sqlite3
import sys

from lib import backup as B
from lib import common as C

BACKUP_DIR = os.path.join(C.DATA, "backup")
BACKUP_SQL = os.path.join(BACKUP_DIR, "flexepos_backup.sql")


def cmd_cleanup(days, dbp):
    conn = sqlite3.connect(dbp)
    cur = conn.cursor()
    ph = ",".join("?" * len(days))
    tables = [r[0] for r in cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%'")]
    total = 0
    for t in tables:
        cols = [r[1] for r in cur.execute(f'PRAGMA table_info("{t}")')]
        if "biz_date" not in cols:
            continue
        n = cur.execute(f'DELETE FROM "{t}" WHERE biz_date IN ({ph})', days).rowcount
        if n:
            print(f"  {n:6d} rows  <- {t}")
        total += n
    conn.commit()
    cur.execute("VACUUM")
    conn.commit()
    conn.close()
    print(f"\nDeleted {total} rows for: {', '.join(days)}")
    print("These days will be re-pulled on the next run.")


def cmd_clear_roster(dbp, unlink=False):
    conn = sqlite3.connect(dbp)
    cur = conn.cursor()
    before = cur.execute("SELECT COUNT(*) FROM employees").fetchone()[0]
    cur.execute("DELETE FROM employees")
    msg = f"Cleared {before} roster row(s) from employees."
    if unlink:
        n = cur.execute("UPDATE time_card SET employee_number=NULL, "
                        "employee_id=NULL WHERE employee_id IS NOT NULL").rowcount
        msg += f"\nBlanked the ID on {n} time_card row(s)."
    else:
        kept = cur.execute("SELECT COUNT(*) FROM time_card "
                           "WHERE employee_id IS NOT NULL").fetchone()[0]
        msg += (f"\nLeft {kept} time_card row(s) with their existing IDs - "
                f"those numbers are still correct.\nUse --unlink if you want "
                f"them blanked too.")
    conn.commit()
    conn.close()
    print(msg)
    print("\nNext: python app/roster.py   (repopulates the roster and re-stamps IDs)")


def cmd_backup(cfg, dbp, sql=False):
    path = B.snapshot(cfg, "manual")
    mb = os.path.getsize(path) / 1024 / 1024
    print(f"Snapshot written: {os.path.relpath(path, C.ROOT)} ({mb:.1f} MB)")
    print(f"Keeping the newest {B._keep(cfg)}; "
          f"{len(B.snapshots())} on disk now.")
    if sql:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        conn = sqlite3.connect(dbp)
        with open(BACKUP_SQL, "w", encoding="utf-8") as fh:
            for line in conn.iterdump():
                fh.write(line + "\n")
        conn.close()
        mb = os.path.getsize(BACKUP_SQL) / 1024 / 1024
        print(f"Text dump written: {BACKUP_SQL} ({mb:.1f} MB)")


def cmd_list():
    snaps = B.snapshots()
    if not snaps:
        print("No snapshots yet. 'python app/maintain.py backup' takes one.")
        return
    print(f"{len(snaps)} snapshot(s), newest first:")
    for p in snaps:
        mb = os.path.getsize(p) / 1024 / 1024
        print(f"   {os.path.basename(p)}   {mb:6.1f} MB")


def cmd_restore(cfg, dbp, which=None):
    snaps = B.snapshots()
    if which:
        cands = [p for p in snaps if os.path.basename(p) == os.path.basename(which)]
        if not cands and os.path.isfile(which):
            cands = [which]
        if not cands:
            sys.exit(f"No snapshot named {which}. 'python app/maintain.py backups' "
                     f"lists them.")
        src = cands[0]
    elif snaps:
        src = snaps[0]
    else:
        src = None

    if src is None:                                    # legacy text dump only
        if not os.path.exists(BACKUP_SQL):
            sys.exit("Nothing to restore: no snapshots in data/backup/ and no "
                     "flexepos_backup.sql.")
        if os.path.exists(dbp):
            B.before(cfg, "pre-restore")
            os.remove(dbp)
        for j in (dbp + "-journal", dbp + "-wal"):
            if os.path.exists(j):
                os.remove(j)
        conn = sqlite3.connect(dbp)
        with open(BACKUP_SQL, encoding="utf-8") as fh:
            conn.executescript(fh.read())
        conn.commit()
        conn.close()
        print(f"Rebuilt {os.path.basename(dbp)} from the text dump.")
        return

    # snapshot what is there now, so the restore itself can be undone
    if os.path.exists(dbp):
        undo = B.before(cfg, "pre-restore")
        if undo:
            print(f"Current database saved as {os.path.basename(undo)}")
    s = sqlite3.connect(src)
    d = sqlite3.connect(dbp)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    conn = sqlite3.connect(dbp)
    rng = conn.execute("SELECT MIN(biz_date), MAX(biz_date) FROM sales_daily").fetchone()
    conn.close()
    print(f"Restored {os.path.basename(dbp)} from {os.path.basename(src)}: "
          f"sales {rng[0]} .. {rng[1]}")


def main():
    ap = argparse.ArgumentParser(description="flexepos.db maintenance")
    ap.add_argument("action",
                    choices=["cleanup", "backup", "backups", "restore",
                             "clear-roster"])
    ap.add_argument("--sql", action="store_true",
                    help="backup: also write the portable text dump")
    ap.add_argument("--unlink", action="store_true",
                    help="clear-roster: also blank the IDs stamped on time_card")
    ap.add_argument("days", nargs="*",
                    help="cleanup: YYYY-MM-DD dates; restore: a snapshot name")
    ap.add_argument("--config", default=None)
    args = ap.parse_args()
    cfg = C.load_cfg(args.config)
    dbp = C.db_path(cfg)
    if args.action == "clear-roster":
        cmd_clear_roster(dbp, args.unlink)
    elif args.action == "cleanup":
        if not args.days:
            sys.exit("Usage: python app/maintain.py cleanup YYYY-MM-DD [more days]")
        cmd_cleanup(args.days, dbp)
    elif args.action == "backup":
        cmd_backup(cfg, dbp, sql=args.sql)
    elif args.action == "backups":
        cmd_list()
    else:
        cmd_restore(cfg, dbp, args.days[0] if args.days else None)


if __name__ == "__main__":
    main()
