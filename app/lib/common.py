"""
lib/common.py
---------------------------------------------------------------------------
Shared helpers used by every entry-point script: config loading, path
resolution, date/week math, employee identity, and the flags-CSV format
consumed by fix.py.
---------------------------------------------------------------------------
"""
import configparser
import csv
import os
import sys
from datetime import date, datetime, timedelta

# --------------------------------------------------------------------------
# where things live
# --------------------------------------------------------------------------
#   <project>/             menu.bat, config.ini, flexepos.db, README   ROOT
#   <project>/Payroll/     payroll workbooks + time import CSVs
#   <project>/Sales/       JM sales sheet + weekly sales & labor exports
#   <project>/Reference/   files you keep for reference
#   <project>/app/         the scripts and lib/ - nothing to open here  APP
#   <project>/data/        backups, flags, error screenshots, logs      DATA
#
# APP is wherever the scripts are. If they sit in a folder called "app", the
# project is its parent; otherwise (an older, flat layout) it is that same
# folder - so the code keeps working whichever layout it finds itself in.
APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(APP) if os.path.basename(APP).lower() == "app" else APP
DATA = os.path.join(ROOT, "data")
SALES_DIR = os.path.join(ROOT, "Sales")
REFERENCE_DIR = os.path.join(ROOT, "Reference")


def data_dir(*parts):
    """A folder under data/, created on first use."""
    d = os.path.join(DATA, *parts)
    os.makedirs(d, exist_ok=True)
    return d


def script(name):
    """Absolute path of one of our scripts, for running it as a subprocess."""
    return os.path.join(APP, name)

FLAG_FIELDS = ["report_key", "store", "biz_date", "section", "field",
               "db_value", "live_value", "difference", "note"]


# --------------------------------------------------------------------------
# config / paths
# --------------------------------------------------------------------------
def load_cfg(path=None):
    path = path or os.path.join(ROOT, "config.ini")
    cfg = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
    if not cfg.read(path):
        sys.exit(f"Config file not found: {path}\n"
                 f"Copy config.example.ini to config.ini and fill it in.")
    return cfg


def db_path(cfg):
    p = cfg["run"].get("db_path", "flexepos.db")
    return p if os.path.isabs(p) else os.path.join(ROOT, p)


def store_list(cfg):
    return [s.strip() for s in cfg["run"].get("stores", "").split(",") if s.strip()]


def flags_dir():
    return data_dir("flags")


def save_workbook(wb, path, max_alternates=50):
    """Save an openpyxl workbook, working around Windows file locking.

    If the target is open in Excel, Windows refuses the write with
    PermissionError and the whole run is lost. Rather than crash after doing
    all the work, fall back to 'name (2).xlsx', 'name (3).xlsx', ... and return
    the path actually written, so the caller can tell the user where it went."""
    try:
        wb.save(path)
        return path
    except PermissionError:
        base, ext = os.path.splitext(path)
        for i in range(2, max_alternates + 1):
            alt = f"{base} ({i}){ext}"
            try:
                wb.save(alt)
                return alt
            except PermissionError:
                continue
        raise


# Payroll/<year>/<kind>/ - one folder per type of payroll output.
PAYROLL_KINDS = {
    "workbook": "Payroll Workbooks",
    "time_import": "Time Imports",
}


def payroll_dir(payc, kind, period_end):
    """Folder for one payroll output, created on first use.

    Filed under the year the period ENDS in - the year it is paid - so a period
    running from late December into January belongs to the new year."""
    d = os.path.join(payc["output_dir"], str(period_end.year), PAYROLL_KINDS[kind])
    os.makedirs(d, exist_ok=True)
    return d


# What each kind of payroll output is called. The folder already says what it
# is and which year, so the name is just the period END date plus the type,
# month first: 10-11-2026_Payroll.xlsx. Dashes, not slashes - Windows does not
# allow "/" in a file name. Month first still sorts correctly, because every
# file in a folder shares the same year.
PAYROLL_NAMES = {
    "workbook": ("Payroll", ".xlsx"),
    "time_import": ("TimeCard", ".csv"),
}


def payroll_path(payc, kind, period_end, unverified=False):
    """Full path for one payroll output, e.g.
    Payroll/2026/Payroll Workbooks/10-11-2026_Payroll.xlsx"""
    label, ext = PAYROLL_NAMES[kind]
    name = f"{period_end:%m-%d-%Y}_{label}" + ("_UNVERIFIED" if unverified else "")
    return os.path.join(payroll_dir(payc, kind, period_end), name + ext)


def report_saved(path, requested):
    """Print where a workbook landed, explaining any fallback."""
    if path == requested:
        return
    print(f"NOTE: {os.path.basename(requested)} is open in Excel (locked), so "
          f"this run was saved as {os.path.basename(path)} instead.")
    print("      Close it in Excel and re-run if you want the original name.")


def payroll_settings(cfg):
    """The [payroll] section with defaults applied - the one place pay-period
    math and hour-comparison tolerance are read from config."""
    p = cfg["payroll"] if cfg.has_section("payroll") else {}
    out_dir = p.get("output_dir", "Payroll")
    return {
        "anchor": parse_iso(p.get("period_anchor", "2026-07-06")),
        "days": int(p.get("period_days", "14")),
        # a single employee-day must differ by more than this to be flagged
        "hours_tolerance": float(p.get("variance_tolerance", "0.01")),
        # a WEEKLY total must differ by more than this - looser, because a week
        # is a sum of ~7 rounded daily figures
        "week_tolerance": float(p.get("week_hours_tolerance", "0.25")),
        # whole weeks the time card is always pulled over (min 2, POS max 4)
        "timecard_weeks": max(2, min(4, int(p.get("timecard_weeks", "4")))),
        # default weekly minimum for salaried staff; a person's own minimum in
        # [salaried] overrides it. Any week under the minimum is flagged.
        "gm_min_weekly_hours": float(p.get("gm_min_weekly_hours", "45")),
        # a week MORE than this many hours under the minimum is flagged again
        "gm_flag_margin": float(p.get("gm_flag_margin", "5")),
        # percentage held back from each store's tip pool before it is shared
        # out (card processing). 3.5 means employees receive 96.5% of tips.
        "tip_deduction_pct": float(p.get("tip_deduction_pct", "0")),
        "output_dir": out_dir if os.path.isabs(out_dir)
                      else os.path.join(ROOT, out_dir),
    }


def data_floor(cfg=None):
    """The first day whose data is OURS: [run] start_date - the 6/25/2026
    takeover. Nothing dated earlier is stored, even when a pull reaches back
    past it (the time card is always pulled in whole Monday weeks, so it sees
    the previous owner's days). Only a real YYYY-MM-DD counts: a relative
    value like 'yesterday' would silently hide history, so it means no floor."""
    cfg = cfg or load_cfg()
    s = cfg["run"].get("start_date", "") if cfg.has_section("run") else ""
    s = str(s).split("#")[0].split(";")[0].strip()
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def store_added(cfg):
    """{store: date} from [store_added] - the day each store LATER added to
    the portfolio became ours. Stores not listed use [run] start_date."""
    out = {}
    if cfg is not None and cfg.has_section("store_added"):
        for st, v in cfg["store_added"].items():
            v = str(v).split("#")[0].split(";")[0].strip()
            try:
                out[str(st).strip()] = datetime.strptime(v, "%Y-%m-%d").date()
            except ValueError:
                sys.exit(f"config.ini [store_added]: {st} = {v!r} is not a "
                         f"date (use YYYY-MM-DD)")
    return out


def store_floor(cfg, store):
    """First day whose data is ours FOR THIS STORE: its [store_added] date,
    else start_date. Nothing dated earlier is scraped, stored or checked -
    the previous owner's days are not ours."""
    cfg = cfg or load_cfg()
    return store_added(cfg).get(str(store)) or data_floor(cfg)


# --------------------------------------------------------------------------
# dates & weeks
# --------------------------------------------------------------------------
def parse_iso(s):
    s = str(s).split("#")[0].split(";")[0].strip().lower()
    if s in ("today", "now"):
        return date.today()
    if s == "yesterday":
        return date.today() - timedelta(days=1)
    return datetime.strptime(s, "%Y-%m-%d").date()


def parse_mdy(s):
    """'07/12/2026' -> date, else None."""
    try:
        return datetime.strptime((s or "").strip(), "%m/%d/%Y")\
                       .date()
    except ValueError:
        return None


def mdy(d):
    return d.strftime("%m/%d/%Y")


def daterange(start, end):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def mon_sun_weeks(start, end, only_complete=False):
    """(monday, sunday) for every Mon-Sun week overlapping [start, end]."""
    d = start - timedelta(days=start.weekday())
    while d <= end:
        wk = (d, d + timedelta(days=6))
        if not only_complete or (wk[0] >= start and wk[1] <= end):
            yield wk
        d += timedelta(days=7)


# --------------------------------------------------------------------------
# values / employees
# --------------------------------------------------------------------------
def num(v):
    if v is None:
        return None
    t = str(v).strip().replace(",", "").replace("$", "").replace("%", "")
    if t in ("", "-"):
        return None
    try:
        return float(t)
    except ValueError:
        return None


def values_match(a, b, tol=0.01):
    x, y = num(a), num(b)
    if x is not None and y is not None:
        return abs(x - y) <= tol
    return str(a or "").strip() == str(b or "").strip()


def emp_key(number, name, mode="number_then_name"):
    """Stable identity for one payroll row. Number wins, name is the fallback
    for a blank number.

    Note an employee_number identifies an ASSIGNMENT, not a person - someone
    who has worked at several stores can hold several (Tanner Dashner has
    four). So never use this to decide whether two rows are the same person;
    compare names for that."""
    number = (number or "").strip()
    name = (name or "").strip()
    if mode == "name":
        return ("name", name.lower())
    if number:
        return ("num", number)
    if mode == "number_only":
        return None
    return ("name", name.lower())


# --------------------------------------------------------------------------
# flags CSV
# --------------------------------------------------------------------------
def write_flags(path, flags):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FLAG_FIELDS)
        w.writeheader()
        for f in flags:
            w.writerow({k: f.get(k, "") for k in FLAG_FIELDS})


def read_flags(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


# Flag kinds that EXPLAIN a difference but have no single day to repair.
# Shown to the user; never sent to fix.py and never allowed to block a payroll
# close. One definition, used by verify.py, fix.py and payroll.py.
INFORMATIONAL = ("payroll_week", "payroll_employee")


def make_flag(report_key, store, biz_date, section, field,
              db_value="", live_value="", difference="", note=""):
    return {"report_key": report_key, "store": store, "biz_date": biz_date,
            "section": section, "field": field, "db_value": db_value,
            "live_value": live_value, "difference": difference, "note": note}
