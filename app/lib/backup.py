"""
lib/backup.py
---------------------------------------------------------------------------
Rotating, automatic database snapshots.

Every daily scrape deletes and rewrites weeks of data, and the repair tools
change stored values. A single hand-made backup that is a month old is not a
safety net. So:

  * snapshot()       a consistent binary copy via SQLite's online backup API -
                     safe while the database is open, and seconds to take
  * daily()          one snapshot per calendar day at most; run.py calls it
                     before scraping, so every day starts from a restore point
  * before(reason)   an extra snapshot ahead of anything that changes stored
                     values (fix.py, payroll.py repairs)
  * prune            keeps the newest `keep` snapshots; nothing else is ever
                     deleted

Snapshots are named flexepos_YYYY-MM-DD_HHMMSS[_reason].db, so they sort by
time and say why they exist.
---------------------------------------------------------------------------
"""
import glob
import os
import re
import sqlite3
from datetime import date, datetime

from . import common as C

DIR = os.path.join(C.DATA, "backup")
PREFIX = "flexepos_"


def _keep(cfg):
    try:
        return max(3, int(cfg["run"].get("backup_keep", "14")))
    except (ValueError, KeyError):
        return 14


def snapshots():
    """Existing binary snapshots, newest first."""
    return sorted(glob.glob(os.path.join(DIR, PREFIX + "*.db")), reverse=True)


def snapshot(cfg, reason=""):
    """Take one snapshot now. Returns its path."""
    os.makedirs(DIR, exist_ok=True)
    tag = re.sub(r"[^A-Za-z0-9-]+", "-", reason).strip("-")[:30]
    name = f"{PREFIX}{datetime.now():%Y-%m-%d_%H%M%S}" + (f"_{tag}" if tag else "")
    path = os.path.join(DIR, name + ".db")
    src = sqlite3.connect(C.db_path(cfg))
    dst = sqlite3.connect(path)
    try:
        src.backup(dst)                 # consistent even if another reader is open
    finally:
        dst.close()
        src.close()
    prune(cfg)
    return path


def prune(cfg):
    """Keep the newest `backup_keep` snapshots. Returns how many were removed."""
    old = snapshots()[_keep(cfg):]
    for p in old:
        try:
            os.remove(p)
        except OSError:
            pass
    return len(old)


def daily(cfg):
    """Snapshot once per day. Returns the new path, or None if one exists."""
    today = f"{PREFIX}{date.today():%Y-%m-%d}_"
    if any(os.path.basename(p).startswith(today) for p in snapshots()):
        return None
    if not os.path.exists(C.db_path(cfg)):
        return None
    return snapshot(cfg, "daily")


def before(cfg, reason):
    """Snapshot ahead of a change to stored values. Never raises - a failed
    backup is reported, but must not stop a repair the user asked for."""
    try:
        return snapshot(cfg, reason)
    except Exception as e:                                            # noqa
        print(f"  (backup before {reason} failed: {str(e).splitlines()[0]})")
        return None
