# Flexepos → SQLite Scraper

Pulls data out of the Flexepos Franchise Management Portal (Jersey Mike's) for
all 18 stores and writes it into a local **SQLite** database (`flexepos.db`)
you can open in DB Browser for SQLite. There is no API — it drives a real
browser with [Playwright] the same way you would by hand, then reads the
report tables straight from the page.

## What's in this folder

```
menu.bat             START HERE - double-click for every job (scrape, payroll, exports)
daily_routine.bat    one click: scrape -> verify payroll -> fix flagged -> refresh roster
run_flexepos.bat     the unattended daily scrape; Task Scheduler runs this one
config.ini           your settings: stores, dates, password, salaried staff
flexepos.db          the database (open in DB Browser, or connect from Excel)
README.md            this file
CLAUDE.md            briefing for an AI assistant: rules, decisions, open items

Payroll/             2026/Payroll Workbooks, 2026/Time Imports - one folder
                     per year, then one per type of payroll report.
                     Files are named by period END date, month first:
                     10-11-2026_Payroll.xlsx, 10-11-2026_TimeCard.csv
Sales/               JM sales sheet exports and weekly sales & labor reports
Reference/           files kept for reference (sample exports, notes)
Paylocity/           drop Paylocity pay rate exports here; the rate check
                     writes its report beside them

app/                 the program itself - nothing in here needs opening
data/                looked after automatically: backups, verification flags,
                     error screenshots and the scrape log
```

`menu.bat` and `run_flexepos.bat` keep their names and places on purpose: a
taskbar pin and a Task Scheduler entry point at them. `flexepos.db` stays at
the top so DB Browser and any Excel connection keep finding it.

Inside `data/`:

```
backup/              automatic database snapshots (newest 14 kept)
flags/               what the last verification found, for fix.py
errors/              a screenshot of each failed scrape (kept 30 days)
scraper_log.txt      output of the unattended daily scrape
```

Inside `app/`:

```
run.py               scrape Flexepos into the database
verify.py            check the database against the POS          -> data/flags
fix.py               repair whatever verify flagged
payroll.py           close a pay period: verify -> repair -> workbook + time import
payroll_report.py    the payroll workbook on its own (no verification)
time_import.py       the time import on its own (no verification), or --compare
roster.py            refresh the employee list, IDs and pay rates
paylocity_check.py   Flexepos pay rates vs a Paylocity export
check_tips.py        confirm salaried staff are excluded from tips
sales_export.py      build/correct rows for the "JM sales data" sheet
weekly_sales_labor.py  weekly sales & labor, pulled live
maintain.py          backups, restore, clear days
menu.py              what menu.bat runs
lib/                 shared code used by the scripts above
docs/                SCHEDULING.md - setting up the unattended daily run
```

Running a script by hand: open a command window **in this folder** and type
e.g. `python app\payroll.py`. The menu prints the exact command for every job
it runs, so it doubles as a reference.

Inside `lib/`:

```
common.py     config loading, paths, date/week math, flags CSV format
reports.py    declarative spec of every report + section -> table mapping
schema.py     every table in one place
db.py         idempotent delete-then-insert writes, deposit roll-up
scraper.py    Playwright driver (login, reports, time card, payroll screen)
timecards.py  the one correct time card capture, with payroll overrides
recover.py    repair strategies, incl. applying payroll's day figures
backup.py     rotating automatic snapshots
extractors.js runs in the page to read report tables out of the DOM
```

## One-time setup

1. Install **Python 3.9+**, then in this folder:
   ```
   pip install -r app\requirements.txt
   playwright install chromium
   ```
2. Copy `app\config.example.ini` → `config.ini` (in this folder) and fill in your password.

## How it fits together

Everything reads one config file and one database. There are two ways data
gets in, and they are deliberately different:

```
config.ini
    |
    v
run.py ── per day, per store, per report ──> scraper.run_report ──> db.write_report
    |                                         (Playwright + extractors.js)
    └──── per store, whole window ──────────> timecards.capture  ──> time_card table
                                              (4-week windows, then payroll's
                                               corrections re-applied on top)

verify.py  sales      -> fresh weekly pull vs DB          -> flags_sales.csv       ─┐
verify.py  payroll    -> Payroll screen vs DB, per period  -> flags_payroll.csv     ─┼-> fix.py
verify.py  db         -> SQL cross-checks, no browser     -> flags_consistency.csv ─┘

payroll.py  verify -> repair -> re-verify -> workbook + time import (one gated close)

payroll_report.py / time_import.py / sales_export.py  read the DB only.
```

The time card is windowed rather than daily because Flexepos omits employees
and hours from narrow pulls. `lib/timecards.py` is the single implementation of
that capture; `run.py`, `verify.py payroll` and `fix.py` all call it,
so the rule lives in exactly one place.

## Payroll corrections stick (hours_override)

Payroll is the authority on hours. When `verify.py payroll` finds a day where
the time card disagrees with the Payroll screen, `fix.py` writes payroll's
figure into `time_card` **and** records it in `hours_override`.

The second part is what makes the correction last. Every daily scrape deletes
and rewrites the last four weeks of `time_card` from the time card grid; before
`hours_override` existed, a correction lasted only until the next morning's
scrape put the time card's figure back. Eleven corrections were found reverted
that way (seven inside the 9/28-10/11 period) and have been restored.

Now every capture re-applies the overrides on top of what it pulled. An
override holds until payroll itself says something different - verify will
then flag the day again and `fix.py` updates the override. `hours = 0` means
payroll has no such day, so the time card row is removed.

The capture also restores employee numbers/IDs after rewriting, which it used
to strip from the last four weeks on every run.

## Backups

The database is snapshotted **automatically**: once a day before the scrape,
and before `fix.py` (and therefore a payroll close's repair step) changes any
stored value. Snapshots are binary copies taken with SQLite's online backup
API, named by time and reason, in `data\backup`. The newest `backup_keep` are kept
(14 by default, set in `[run]`).

```
python app\maintain.py backups              # list them
python app\maintain.py backup               # take one now (--sql adds a text dump)
python app\maintain.py restore              # newest; or name one
```

A restore snapshots the current database first, so it can itself be undone.

## The daily routine (daily_routine.bat)

Double-click `daily_routine.bat` (or menu option 12) to run, in order:

1. the daily scrape (`run.py`)
2. payroll verification from the start of the last completed pay period
   through yesterday (`verify.py payroll`, read-only)
3. `fix.py` on what step 2 flagged - only if it flagged something repairable
4. the roster refresh, including pay rates (`roster.py`)

Each step runs even if an earlier one had trouble; a summary at the end says
which steps had problems. Everything is also appended to `data\daily_log.txt`.
For Task Scheduler, run `daily_routine.bat /auto` so it does not wait for a
key press at the end.

## Git

`.gitignore` keeps everything but the program out of git: `config.ini` (the
password), the database and backups, `data\`, and the `Payroll`, `Paylocity`,
`Reference` and `Sales` folders - they hold pay, tips, and employee import
sheets with SSNs and bank details. Never commit those.

## Adding a store

1. Add it to `stores` in `[run]` and give it a name in `[store_names]`.
2. Put the day it became ours in `[store_added]`, e.g. `5170 = 2026-12-01`.
3. The next daily run backfills it from that date - every report, and the time
   card from that day - and nothing earlier, the same way nothing before the
   6/25/2026 takeover is stored for the original 18.

A new store with no `[store_added]` date is skipped (with a warning), so the
previous owner's data can never slip in. The payroll and sales checks also
start each store at its own date. See "New store checklist" in CLAUDE.md for
the rest (GM on the salaried list, Paylocity IDs, ...).

## Scraping (run.py)

Normal runs use a **rolling window**: the previous `days_back` days (3 by
default), always excluding today, whose data is still incomplete.

```
python app\run.py                    # rolling window - the usual daily run
python app\run.py --test             # headed, one store, most recent day
python app\run.py --backfill         # full start_date..end_date from config.ini
python app\run.py --store 5003 --date 2026-07-12
python app\run.py --start 2026-07-01 --end 2026-07-03 --no-timecard   # a past range
python app\run.py --force            # ignore the "already done" log
```

### Retries

A pull counts as failed if it raises **or** if the page renders zero rows (the
Flexepos bug that used to be logged as `ok` and leave a silent hole). Failures
are not retried on the spot — they're collected and re-attempted in **extra
passes at the end of the run**, which is the same as re-running the script,
and gives a stuck page time and a fresh session to recover:

```
pass 1   every store/day/report
pass 2   only what failed in pass 1
pass 3   only what failed in pass 2      (max_attempts = 3 in config.ini)
```

The run log records the *final* outcome, so something that fails early and
recovers on pass 3 ends up simply `ok`. Anything still broken is logged as
`empty` or `error` — never `ok` — so the next scheduled run picks it up
automatically instead of skipping it forever. Set `max_attempts = 1` to
disable retries.

Finished (store, day, report) combos are skipped on re-runs, and days are
delete-then-insert, so re-running never duplicates. It collects 7 reports:
store sales (15 sections), product mix, time cards, payroll, store
transactions, electronic payments, third-party delivery orders, and tip breakdown — 21
tables, every row keyed by `store` + `biz_date`.

### How failures are handled

* **Session expiry.** Flexepos eventually logs a long run out, after which
  every page is the login form. That used to fail every remaining job - and
  every retry pass, identically - with "no clickable control labelled
  'Submit'". The scraper now notices the login page, logs back in and carries
  on, and says how many times it did so.
* **Store unreachable.** When the POS cannot reach a store it shows its own
  banner, "ERROR : ... Unable to connect to store". That is now read and
  reported verbatim, and the store's remaining jobs for that pass are deferred
  instead of each re-submitting four times and timing out. It gets a fresh
  chance in the next retry pass.
* **Genuinely empty pages.** Some stores often enter no deposit in Flexepos
  for a day (5130, 5069 and 5123 most - out of habit; they do record deposits
  on other days). The empty Store Transactions page is accurate, so it is
  logged `ok` instead of `empty` - it was being re-pulled and warned about
  every run. The register still shows cash on those days, so the CID figure
  stands in as the deposit, labelled `cid` in `bank_deposit_source`.
  Delivery orders are treated the same way, but only when the day's sales
  show no third-party payments. A page that never rendered is still a failure.
* **Screenshots** are taken at the moment of failure, one per job, in
  `data\errors`. They used to be taken after all retries, of whatever page the
  browser ended on - 209 of 398 were the same image. Screenshots older than
  30 days are removed at the start of each run.

### The time card is never pulled narrow

Flexepos omits transfer and recently-terminated employees from any short time
card pull, so **anything touching payroll hours uses at least two whole weeks**
— including daily runs.

`run.py` does not hand the time card its rolling `days_back` window. It always
captures at least `timecard_weeks` whole weeks (default 4, minimum 2,
Monday-aligned, ending at the last complete day). A daily run therefore
re-checks the last few weeks every night, which means **a bad day heals itself**
without anyone noticing it — a value corrupted three weeks ago is corrected by
the next ordinary run.

The rule lives in `timecards.payroll_window()`, called by both `capture()` and
`pull_grid()`, so no caller can reach the POS with a narrow range even by
asking for a single day; `fix.py` inherits the same widening.

**Nothing before the takeover is stored.** Pulling whole weeks means the first
week's pull reaches back to Monday 6/22, before the stores were ours. Those
days are dropped: every capture ignores anything dated before `start_date`
in config.ini (2026-06-25), so deleted pre-takeover rows stay deleted.

It costs nothing extra: the POS renders up to 4 weekly tables per request, so a
4-week window is still **one request per store**.

### "WARNING: ... section was not found on the page"

Flexepos changed a report's columns and that part of the report is not being
saved. Stop and get the scraper fixed (app/lib/extractors.js and
app/lib/reports.py), then re-pull the affected days with `--force`. This is
what happened to Net Sales (from 10/26/2026) and Tax (from 9/28/2026) before
the 11/24 fix.

## Verifying data (verify.py)

```
python app\verify.py db              # fast, no browser: cross-table consistency
python app\verify.py sales           # last complete week: fresh pull vs DB, field by field
python app\verify.py payroll         # whole-range payroll totals, then drill to employee-days
```

`verify.py sales` checks **last week** by default - one pull per store, about
2 minutes for all 18. Flexepos answers a weekly pull in ~6s for the most
recent complete week but takes 30s+, or never finishes, for any OLDER week,
while a single day of any age takes ~3s (measured 10/21/2026). So older weeks
(`--weeks 4`, `--weeks 0` for everything, or `--start/--end`) are pulled one
day at a time: slower, but they finish. Any pull not done in 2 minutes is
skipped and listed at the end, and the run carries on with a fresh browser.

If the browser crashes or closes during any run, the scraper starts a fresh
one, logs back in and carries on; the end-of-run summary says how often.

Each writes a CSV into `data\flags` describing what's wrong (store, day, section,
field, DB value, live value). Common options: `--store`, `--headed`, `--out`;
`sales` also takes `--start/--end` and `--complete-weeks-only`.

### Bank deposits

`bank_deposit` normally comes from the Bank Deposits detail rows on the Store
Sales report, summed into `sales_daily`. Those rows are sometimes missing for a
day. When they are, the **`Register Audit (CID)`** line on the same report is
used instead, and `bank_deposit_source` records which one the number came from
(`transactions` or `cid`).

They are not the same measure, so the label matters. CID is the cash **that day
generated**; a deposit is what was **taken to the bank**, which can include
earlier days' cash. On the current data they agree on 1060 of the 1132
store-days that have both - the 72 that differ all have several deposits that
day.

CID is a section-header scalar covering the **whole requested range**, so it
only equals one day's cash when the report was pulled for a single day. The
daily scrape does exactly that, so reading the stored `register_audit` back per
day is correct - but never sum it across days.

```
python app\fix.py --deposits --dry-run    # show what would be filled in
python app\fix.py --deposits              # fill them in (no browser)
```

Backfilling the existing database recovered 214 store-days worth $36,900.15,
without altering a single deposit that already had one.

### Payroll verification

Two levels, both driven by the **Payroll screen**:

1. **One pull per store for the entire period** (`start_date` in config through
   yesterday). The Payroll screen accepts an arbitrarily wide range in a single
   request, so this is one request per store - 18 for the whole estate.
   Each employee's *regular + overtime* is compared against the DB time card,
   and any difference at all counts: the tolerance is exact.
2. **Only for employees that differ**, their payroll **detail page** is opened -
   a per-day list of worked hours - and compared day by day against the DB.
   Days that disagree are flagged individually for `fix.py`.

```
python app\verify.py payroll                        # 6/25 .. yesterday, every store
python app\verify.py payroll --store 5003
python app\verify.py payroll --start 2026-07-01 --end 2026-07-31
python app\verify.py payroll --yes                  # repair without prompting
python app\verify.py payroll --no-repull            # report only, never offer
```

Three details that make this trustworthy rather than merely fast:

* The detail page's "Worked Hours" is regular **plus** overtime, while the
  summary splits them. Both sides are summed before comparing, so an employee
  with overtime is not falsely flagged.
* Employee names on the summary are ordinary `<a href>` links, not JSF
  postbacks, so detail pages are fetched with `fetch()` from inside the results
  page. The results page is never navigated away from and the stateful form
  never has to be re-submitted.
* Comparisons run in **both** directions at both levels. Someone in the DB but
  not on the payroll report, or a day in the DB the POS has never heard of,
  shows up as a flag instead of being silently skipped.

If an employee's total differs but every one of their days agrees, that is
reported separately - it means rounding or a duplicate payroll row, not a bad
day, and there is nothing for `fix.py` to repair.

**Repair does not re-scrape.** The verification already read the correct hours
off the payroll detail page, so the corrected figure travels in the flag and
`fix.py` writes it straight into `time_card` - no browser, no login. This is
the point: re-pulling the time card to "fix" these would be circular, because
the time card is precisely what payroll just contradicted. A flagged day is set
to payroll's number, and a day payroll has no record of is removed. Every change
is written to `manual_fixes` and kept in `hours_override` (see "Payroll
corrections stick" above), and re-running changes nothing further.

The range is **not** clipped to what the database happens to hold. If the DB
stops before the requested end date, those days are still checked and any hours
the POS has there are flagged as missing - a gap you want to see, not hide.

It reports, per employee-day: wrong hours, rows missing from the DB, and rows
the DB has that the POS does not.

All payroll verification is against the **Payroll report**. Payroll is the
authority on hours; the time card is only ever the thing being checked. (An
older week-by-week check that settled differences by re-pulling the time card
has been removed.)

It **never changes data**. At the end it offers to hand the flags to `fix.py`.

## Pay rates and the Paylocity check (paylocity_check.py)

The roster refresh reads every employee's detail page (Employee Job
Information) in the background - about a minute for everyone - and stores the
rate on their current job in `employees.pay_rate` / `pay_type`. `rate_notes`
says when there is no open job, or another open job at a different rate
(`5132=12.00`). The Payroll report's Pay Rate column is NOT used: it showed
0.00 for people the detail page has at 11.00.

To check against Paylocity: export **Employee Pay Rate History** (CSV or
Excel), save it in `Paylocity\`, and run menu option 11 (or
`python app\paylocity_check.py`). It uses the newest export there and writes
`Rate Check MM-DD-YYYY.xlsx` beside it. Nothing is changed.

* Paylocity **Employee Id** = Flexepos **employee number**; when they differ
  the person is matched by name and listed under **Number Mismatch** - the
  time import uses the Flexepos number, so their hours would not reach them.
* The current Paylocity rate is the row with no end date.
* **Salaried** = Per Check Salary and Default Hours on that row. Salaried
  people are not rate-checked (Flexepos holds 0.00 for them), except under
  **Promotions** when their latest change switched hourly <-> salaried.
* **Salaried List** compares Paylocity's salaried people with config.ini
  `[salaried]`, which decides who shares tips.
* Also listed: current in Paylocity but not on the roster, and active on the
  roster (with recent hours) but not in the export.

## Termination dates that hide hours (roster.py)

Flexepos drops every day after a job's END date from the Payroll screen and
the time card. A termination entered with an end date earlier than the
person's last shift therefore makes real hours disappear. Every roster refresh
now compares each job's end date with the last day that person worked at that
store and lists any that end too early:

```
*** 1 job(s) END BEFORE the person's last shift - Flexepos hides those hours
    5069  Benjamin Jackson-Gillihan  ended 2026-06-24, worked to 2026-07-19 ...
```

They are also saved in `data\flags\flags_terminations.csv`. Nothing is
changed: correct the end date in Flexepos (employee page, job, EDIT), then run
the payroll check so the hours come back.

## Employee start dates (roster.py --start-dates)

A start date is taken from the **first day the person actually worked**, not
from the assignment record on their maintenance page. The two disagree often
enough that the worked day is the one to trust - it is backed by hours.

```
python app\roster.py --start-dates                 # all stores, back to 2022
python app\roster.py --store 5003 --start-dates    # one store (try this first)
python app\roster.py --start-dates --overwrite-start-dates
```

`history_start` in `config.ini` sets how far back to look (default
`2022-01-01`). The Payroll screen is the only view that spans years, so this
makes one summary request per store across the whole history, then reads each
employee's detail page - a per-day list - and takes the earliest date. If the
POS refuses a multi-year range, it automatically falls back to one request per
calendar year and keeps the earliest date found.

Two safeguards worth knowing:

* A start date is only ever moved **earlier**, or filled in when blank. A later
  date would just mean a narrower window was searched, so it is ignored unless
  you pass `--overwrite-start-dates`.
* It runs **last**, after termination dates. `fetch_jobs` locates a person's row
  *by* its assignment `start_date`, so rewriting that column first would stop it
  finding the row and silently drop the termination date.

This is the slow pass - one detail page per employee per store, across four
years of history. Run it occasionally, not on the daily schedule.

## Fixing flagged data (fix.py)

One fixer for everything. It reads a flags CSV and chooses the strategy per
flag, so there is no wrong tool to pick:

| flag | what fix.py does |
|---|---|
| time card | one **wide** capture per store covering its flagged days — never per-day, which would drop transfer employees |
| date-keyed report | re-pull that store-day; if Flexepos renders it empty, **widen the range and split the rows back out by date** |
| aggregate report (payroll, product mix, card payments) | re-pull that day only — a wide pull would sum the range and can't be split |
| week-level summary rows | nothing; they're informational |

```
python app\fix.py                                   # data\flags\flags_payroll.csv
python app\fix.py --flags flags_sales.csv
python app\fix.py --dry-run                         # show the plan, change nothing
python app\fix.py --store 5084                      # only this store
```

Repair without a flags file:

```
python app\fix.py --timecard --store 5084 --start 2026-07-27 --end 2026-08-02
python app\fix.py --day 2026-07-14 --store 5075 --report store_sales
```

Writes are delete-then-insert per store-day, so running twice is safe. A time
card capture refuses to write when the live pull returns implausibly fewer rows
than the DB already holds — a half-rendered grid can't delete real hours.

## Closing a pay period (payroll.py)

The bridge between the daily scrape and the payroll sheet. Running the report
straight off the database is how bad hours reach a paycheck, so the check is
part of producing it:

```
python app\payroll.py                    # most recent completed period
python app\payroll.py --period-end 2026-08-02
python app\payroll.py --check            # verify + repair, don't build
python app\payroll.py --force            # build despite unresolved issues
python app\payroll.py --yes              # repair without asking
```

It runs five steps: **verify** the period against the live Payroll screen →
**repair** what was flagged (asks first; a backup is taken before anything
changes) → **re-verify** to confirm → **build** the workbook → **export** the
Universal Time Import CSV.

Verification covers **only the pay period** - the 14 days the workbook
touches - not the whole database. (It briefly checked everything from
`start_date` to yesterday, because the whole-range check ignored the week
options this used to pass.)

It **refuses to build either file** while unresolved differences remain.
`--force` overrides; the sheet is then stamped `UNVERIFIED` in its title bar
and both file names carry `_UNVERIFIED` (`10-11-2026_Payroll_UNVERIFIED.xlsx`), so the override is visible on the
documents themselves. A clean run is stamped `VERIFIED against the POS`;
running `payroll_report.py` directly is stamped `NOT VERIFIED`.

The time import is produced here on purpose. It goes straight into the payroll
system, so it should come from the same verified hours as the workbook rather
than being built separately from whatever the database holds.
`time_import.py` still exists for rebuilding or `--compare`, and says plainly
that its output is unverified.

## Who counts as salaried

`[salaried]` is a **flat list of people**. No store is assigned, because
nothing about pay or tips depends on one - salary follows the **person**, so a
salaried employee takes no tips at any store and their hours come out of every
store's tip denominator. A GM in training who runs no store yet, and an
above-store manager who oversees all of them, both just go on the list.

Their hours stay at whichever store they worked.

```ini
[payroll]
gm_min_weekly_hours = 45   ; the default minimum
gm_flag_margin      = 5    ; more than this under -> a second, red flag

[salaried]
Margaret Cosgrove = 40            ; her own minimum (5003 store manager)
Cara Cooper       =               ; blank = the 45h default
Shelton Walker    = 50            ; GM in training
Vanessa Nichols   = above-store   ; multi-unit; not expected to clock in
```

The value beside a name is that person's **minimum weekly hours**:

| value | minimum | checked |
|-------|---------|---------|
| blank | `gm_min_weekly_hours` (45) | yes |
| a number, e.g. `40` or `50` | that number | yes |
| `above-store` | - | no |

Each week is judged **on its own**, on the person's hours at **every store**
(read from the database, so a `--store` run judges them the same as a full
run). Any week under the minimum, by any amount, is shaded **amber** on the
payroll sheet with a note such as `Under 50h minimum: Week 1 47.87h (2.13
under)`. A week more than `gm_flag_margin` hours under is shaded **red** and
gets a second line, `MORE THAN 5h UNDER: Week 1`. Both are printed at the end
of the run as well.

Above-store managers are not checked because they are not expected to clock
in. If they do pick up hours somewhere, the tip exclusion still applies.
Anything after `;` on a line is a note and is ignored.

Older layouts are still read correctly - `store = name`, `name = store
number`, and a separate `[salaried_above_store]` section - so a restored backup
keeps working. A value above 168 cannot be weekly hours, so an old store-number
value is read as "use the default".

After editing, run `python app\check_tips.py`. It matches every configured name
against the time card and reports any that match nobody: a misspelled name
fails silently by continuing to pay that person tips.

## Bi-weekly payroll report (payroll_report.py)

Builds a bi-weekly payroll workbook - one row per employee-store with Week 1 /
Week 2 regular & overtime hours, tips, and a Calculated Wages **formula**.

### The "GM Tips" sheet

One line per store: Head GM, net sales for the period, total tips (the same
pool the hourly staff shared, after `tip_deduction_pct`), hourly hours,
**Tips / Hr** (tips / hourly hours), the GM's hours at that store, and
**GM Tip** = Tips / Hr x GM hours - what the GM would have earned at the
hourly staff's rate. Tips / Hr and GM Tip are live formulas, with a totals row.
The Head GM is the salaried person (not above-store) with the most hours at
that store this period; anyone else salaried who worked there is in Notes.

### The "No Hours" sheet

A second tab lists everyone still marked **Active** on the roster who logged no
hours in the pay period, with the first and most recent day they worked, how
many days ago that was, and which store it was at. Rows are ordered longest-
absent first, and anything past 60 days is shaded and called out.

It answers "who are we still carrying as staff but did not pay?" - someone who
quietly stopped showing up, or who was never taken off the roster after leaving.

Two details that keep it honest:

* Hours are checked across **every store**, not just the one the roster row
  sits at. A person who transferred keeps one roster row at their home store
  but may be working elsewhere; matching per-store would list them as absent
  when they are not.
* A `*` after "First Hours" means they were already working when the time card
  data begins, so that date is the earliest we hold rather than their start
  date. For real start dates, see `roster.py --start-dates`.

It is a separate sheet rather than extra rows below the payroll table so the
autofilter and the Calculated Wages formulas on the main sheet stay intact.
Both `payroll_report.py` and `payroll.py` write it.

```
python app\payroll_report.py                    # most recent completed period
python app\payroll_report.py --period-end 2026-07-05
python app\payroll_report.py --start 2026-06-22 --end 2026-07-05
python app\payroll_report.py --store 5069
```

- **Hours** come straight from the database (no scraping). Overtime is the
  over-40-hours-per-week split, per week.
- **Pay Rate** is left blank - you fill it from your own system. **Calculated
  Wages** is a live Excel formula: `Total Reg x Rate + Total OT x Rate x 1.5 +
  Total Tips`, so wages compute as soon as you enter a rate. It is left blank
  on salaried rows.
- **Total Regular/OT/Tips** are formulas too (sum of the two weeks).
- **Total Hourly Hours / Total Salary Hours**: each row's regular + overtime,
  in the hourly column or the salary column by wage type, so each column adds
  up to that kind of labour.
- **Every salaried person with a minimum gets a line**, even with no hours in
  the period ("No hours this period", flagged red) - at the store they last
  worked.
- **Store #** shows "number - location" from the `[store_names]` section in
  config.ini.
- **Tips** are the store's daily tips (from the Tip Breakdown report, now
  scraped) allocated to each employee in proportion to hours worked. Backfill
  them once with `python app\run.py --backfill --report tip_breakdown`; daily runs
  capture them automatically thereafter. Tips are net of `tip_deduction_pct`
  (not stated on the sheet).

Output lands in `Payroll\<year>\Payroll Workbooks` as `MM-DD-YYYY_Payroll.xlsx`
(the period end date), filed by the year the
period ends (a period running into January belongs to the new year). (Payroll *reconciliation* - checking DB
hours against Flexepos - is now `python app\verify.py payroll`.)

## Universal Time Import CSV (time_import.py)

Files land in `Payroll\<year>\Time Imports` as `MM-DD-YYYY_TimeCard.csv` (the
period end date), next to that year's workbooks. Dashes rather than slashes,
because Windows does not allow `/` in a file name.

The payroll system's import file. One row per employee per pay code per store,
no header row, 16 fields per line:

| col | contents |
|-----|----------|
| A | employee number |
| B | always `E` |
| C | pay code: `REG`, `OT` or `CCTIP` |
| D | **hours** - REG and OT only |
| E | **dollars** - CCTIP only |
| F, G | blank |
| H | store number |
| I..P | blank |

D and E are **different columns**: REG and OT put hours in D, CCTIP puts the
amount in E. Rows are written REG block, then OT, then CCTIP, store ascending.
A pay code with nothing in it gets no row, which is why OT is only a handful of
lines.

```
python app\time_import.py                          # last completed pay period
python app\time_import.py --period-end 2026-08-30
python app\time_import.py --start 2026-08-17 --end 2026-08-30
python app\time_import.py --compare "364586 -Universal_Time_Import 8.31(1).csv"
```

The figures come from `payroll_report.build_rows` - the same function that
fills the payroll workbook - so the CSV and the Excel can never disagree.
Tips are therefore already net of `tip_deduction_pct`.

**Salaried GMs are left out entirely**, since those are entered by hand.
`--include-salaried` puts their REG/OT rows back; they never get CCTIP.

**Multi-store employees get a line per store.** Someone who worked at 5084 and
5143 in the period appears under both, with the hours they worked at each.

### Overtime across stores

Overtime belongs to the **person**, not the store. Someone working 25h at one
store and 25h at another has a 50-hour week and is owed 10 hours of OT - but a
per-store 40-hour split would show two 25-hour weeks and no overtime at all.
That was under-paying anyone who transferred mid-period or picked up shifts
elsewhere.

`collect()` now walks each person's days in date order across every store and
charges the hours past 40 to the store where the clock actually crossed. Two
stores on the same day are ordered by store number so the result is
deterministic. The payroll workbook and this CSV both use it, so they agree.

`--store` is applied **after** that allocation, not before. Overtime depends on
every hour the person worked that week, so filtering first would give the store
a different REG/OT split than a full run - 25 REG and no OT, instead of 15 REG
and 10 OT. A single-store run now reports exactly what the full run does.

The employee number falls back the same way: a transfer has no roster row at
their new store, so the number is taken from wherever else they hold one (the
Active assignment, then the highest - a rehire is issued a new, higher number).
Without this they arrived in the export as a new employee with a blank number.

`--compare` checks the generated rows against an existing export, keyed on
(pay code, store, employee number), and writes nothing. Order and number
formatting are ignored, so it only reports figures that actually differ.

## Export / correct the JM sales sheet (sales_export.py)

**Export rows to append** (columns in the exact 64-column order of the
'Sales Data' sheet):

```
python app\sales_export.py                     # most recent day, all stores
python app\sales_export.py --date 2026-07-15
python app\sales_export.py --store 5003
python app\sales_export.py --start 2026-07-06 --end 2026-07-12
python app\sales_export.py --all               # every day in the DB
python app\sales_export.py --csv               # also write a .csv
python app\sales_export.py --no-header         # data rows only (pure append)
```

Output lands in `Sales`.

**Correct an existing workbook in place** (rewrites its data rows from the DB,
keeping the header rows, the Helper column, and all formatting):

```
python app\sales_export.py --update "JM sales data.xlsx"
        -> writes "JM sales data - corrected.xlsx"
```

Details of the mapping: credit-card and online **tips are split out** (Card =
sales, Tips = tips; the total column is unchanged and always equals Card +
Tips). **Bank Deposit** comes from the DB (Bank Deposits section, falling back
to Register Audit CID). Third-party platforms (Doordash, UberEats, EZCater,
Grubhub), payouts, and every sales/labor/tax figure come straight from the
database - which is often more complete than a hand-built sheet. All columns are populated from the database (including Gift Cards Sold count/amount and Catering pre-discount sales/ticket count, captured as full tables from the Detail sales report).
the POS data).

## Database maintenance (maintain.py)

Run locally with DB Browser **closed**:

```
python app\maintain.py backup                    # snapshot -> data\backup
python app\maintain.py restore                   # rebuild flexepos.db from backup
python app\maintain.py cleanup 2026-07-14        # purge day(s) for clean re-pull
```

Make a `backup` after each successful backfill — restoring from it takes
seconds if the database file is ever damaged.

## Running automatically

See `app\docs\SCHEDULING.md`. Short version: Task Scheduler → run
`run_flexepos.bat` daily → works headless while the machine is locked.

## Tips

- Close DB Browser before scraping/maintenance - an open DB can cause lock errors.
- `scrape_runs` table = status log of every pull, including error messages.
- Example query - daily net sales by store:
  ```sql
  SELECT store, biz_date, net_sales, ticket_count, average_check
  FROM sales_daily ORDER BY biz_date, store;
  ```

[Playwright]: https://playwright.dev/python/

---
*Security note: your password lives only in `config.ini`. If it has been
shared anywhere, rotate it in Flexepos and update that one line.*
