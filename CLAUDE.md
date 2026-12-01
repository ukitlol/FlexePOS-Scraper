# Read this first

Context for any assistant working on this project. `README.md` explains how
everything works; this file is what you would otherwise **guess wrong**: the
rules behind the code, decisions already made, and mistakes already paid for.
Re-read the code before editing it - do not trust memory of an older version.

Owner: Udit (GSR Group). 18 Jersey Mike's franchise stores. Flexepos is the POS
portal; this project scrapes it into `flexepos.db` and produces payroll files.

## Layout - do not move these

```
menu.bat            the owner's front door (may be pinned to the taskbar)
daily_routine.bat   scrape -> verify payroll -> fix -> roster (app/daily.py)
.gitignore          code only in git: no config.ini, db, data/, Payroll/,
                    Paylocity/, Reference/, Sales/ (SSNs, pay, password)
run_flexepos.bat    Task Scheduler runs THIS path - never rename or move it
flexepos.db         DB Browser and Excel (ODBC) point here - keep at top level
config.ini          settings, password, salaried list
Payroll/<year>/Payroll Workbooks/   MM-DD-YYYY_Payroll.xlsx
Payroll/<year>/Time Imports/        MM-DD-YYYY_TimeCard.csv
Sales/  Reference/                  outputs / the owner's kept files
Paylocity/                          Paylocity exports in; Rate Check xlsx out
app/                code; scripts run FROM the project folder (cwd = root)
data/               backup/, flags/, errors/, scraper_log.txt
```

Paths come from `app/lib/common.py` (`ROOT`, `APP`, `DATA`, `payroll_path`).
The owner makes his own subfolders (e.g. `9.28 Archive`, `Archive`) - leave them.

## Payroll rules (decided - do not reopen without asking)

- **Payroll is the authority on hours.** The time card is what gets checked.
  All payroll verification is against the Payroll report (`verify.py payroll`),
  scoped to the pay period. Never settle a difference by re-pulling the time card.
- **Corrections live in `hours_override`.** The daily scrape rewrites the last
  4 weeks of `time_card`; overrides are re-applied after every capture. Without
  that, corrections silently revert (this happened to 11 of them).
- **Any time card pull spans >= 2 whole weeks** (`timecards.payroll_window`).
  Narrow pulls silently drop transfer and recently terminated employees.
- **Pay period:** 14 days, anchored on Monday 2026-07-06. Files are named and
  filed by the period **END** date; month first, dashes (Windows forbids `/`).
- **Overtime is per person per week across all stores**, > 40h, walked in date
  order and charged to the store where the clock crossed 40. Apply `--store`
  AFTER the walk, never before.
- **Tips:** each store-week's `tip_breakdown` total x (1 - 3.5%), shared by
  hours among hourly staff only. Salaried people get none and their hours leave
  the denominator. Salary follows the PERSON, at every store.
- **`[salaried]` is a flat list of names, tied to no store** - hours stay where
  worked. The value is the person's minimum weekly hours: blank = default
  `gm_min_weekly_hours` (45), a number = their own (5003's Margaret Cosgrove
  40; GMs in training Shelton Walker and Matteo Maya 50), `above-store` = not
  checked. Each week on its own, hours across all stores. ANY amount under is
  flagged (amber); more than `gm_flag_margin` (5h) under gets a second, red
  flag. Decided 2026-10-21. The parser also reads the older layouts (a value
  > 168 is an old store number = default); keep that, or a restored backup
  would pay GMs tips. After editing, run `check_tips.py`.
- **GM Tips tab** (10/27): per store, tips/hr of the hourly pool (net of
  3.5%) x the head GM's hours there. Head GM = most salaried hours at the
  store that period (no store is configured for anyone).
- **Time import:** salaried staff are left out (entered by hand). One line per
  employee per store. 16 fields, no header: REG/OT hours in column D, CCTIP
  dollars in column **E**, store in column H. `payroll.py` writes it behind the
  same verification gate as the workbook.

## Data facts that look like bugs but are not

- `employee_number` identifies an ASSIGNMENT, not a person (Tanner Dashner has
  four). Names are the only stable join key. A rename in Flexepos orphans the
  history - `roster.py` reports likely renames.
- Register Audit (CID) is ONE figure for the whole requested range. It is used
  as the bank deposit fallback only from single-day pulls; never sum it.
  `bank_deposit_source` says `transactions` or `cid`.
- Some stores often enter no deposit in Flexepos for a day (5130, 5069, 5123
  most; habit, not a limitation - all three do record deposits on other days).
  The empty Store Transactions page is accurate, so it is logged `ok`, and the
  CID figure stands in (`bank_deposit_source = cid`). The register still shows
  cash on those days: a cash-handling question for the owner, not a bug.
- **Nothing before the 6/25/2026 takeover is ours** (`start_date`). The
  time card is pulled in whole Monday weeks, so the first week's pull reaches
  back to 6/22; `timecards.capture` drops anything before `C.data_floor()`.
  Without that, deleted 6/22-6/24 rows came back on every wide capture.
  Removed 353 time card + 54 scrape_runs rows on 10/21 (backup taken first).
- Payroll detail "Worked Hours" = regular + overtime.
- **One person can have SEVERAL rows on the Payroll screen** (one per employee
  number/job), each with its own detail page; their days are split between the
  pages. `payroll_check` reads every row's page and merges (fixed 11/13 - it
  read only the first, which made 61 of Tanner Dashner's days look like extra
  DB lines). A detail page without its "Total" row is unreadable (None), never
  "no days".
- **Flexepos stops listing people who left (or changed number) on the time
  card, even over 4 weeks.** The time card refresh used to delete the whole
  span and re-insert, which erased 51 employee-days / 284.84 h for 5 people
  between 9/11 and 10/29/2026. Since 11/13 `timecards.capture` replaces only
  employees the pull shows; absent people keep their rows (payroll check +
  fix.py remain the authority).
- **A termination dated BEFORE someone's last shift hides their hours.**
  Flexepos drops every day after a job's end date from the Payroll screen and
  the time card. Found 11/13 at 5069: Annaya Jackson ended 6/1 (worked to
  7/12), Tiana Tuck ended 6/16 (worked to 8/11), Benjamin Jackson-Gillihan
  ended 6/24 (worked to 8/2) - all three were Active on 9/11, so terminated
  later with back-dated end dates. Fix = owner/GM corrects the end date in
  Flexepos, then verify payroll + fix.py restores the hours. Checked on every
  roster refresh since 11/13 (`employees.late_terminations`, output
  data/flags/flags_terminations.csv).
  Past sweep 11/13 (every person with hours in the DB, the 9/11 backup, the
  recent backups or a payroll workbook, vs their Flexepos job end dates):
  7 cases - the 3 above plus Aidan McGuire 5069 (ended 7/15, worked to 7/24),
  Jack Arrington 5069 (9/30 -> 10/6), Amanda Santiago 5123 (7/9 -> 7/16),
  Christian Johnson 5132 (10/4 -> 10/15). Every hour after those end dates is
  in that period's payroll workbook, so nobody was underpaid. Blind spot: a
  termination back-dated BEFORE the scraper first saw those days leaves no
  trace anywhere we can check..
- A submitted time import can differ from what the DB rebuilds for the same
  period: the owner hand-adjusts the file when GMs enter corrections wrongly
  (e.g. 10-11-2026_TimeCard.csv). Expected - mention it, don't chase it.
- Some days only render inside a wider date range (Flexepos bug); `fix.py`
  widens automatically for date-keyed reports.
- The reverse also happens: a WEEKLY Store Sales pull of any week older than
  the last complete one takes 30s+ (returning only the form) or never
  finishes - even with 2 sections - while last week takes ~6s and a single
  day of any age ~3s (measured 10/21). So `verify.py sales` defaults to last
  week, pulls older weeks day by day, and gives up on any pull after 2
  minutes (`Flexepos.time_limit`).

## New store checklist (decided 10/28/2026)

- `[store_added]` store = first day ours; `C.store_floor(cfg, store)` is the
  one place that answers "from when" (run.py, timecards.capture, verify.py).
  A daily run catches up a dated store's missing days (no sales_daily row);
  an undated store with no data is SKIPPED while the portfolio has data.
- Also: `stores` + `[store_names]`; its GM on `[salaried]` with a minimum
  (else they share tips); Flexepos login must see the store; staff kept
  from the previous owner need Paylocity IDs = Flexepos numbers (rate check
  ID Mismatch); first pay period is partial; Refresh roster after adding.

## Pay rates (decided 10/27/2026)

- Source is each employee's DETAIL page (Employee Job Information), read by
  `roster.py` with in-page fetch (~1 min for everyone). Stored on the
  employees table (`pay_rate`, `pay_type`, `rate_notes`, `rate_read_at`) - no
  rate history; Paylocity's export has the history. NOT the Payroll report's
  Pay Rate column (it showed 0.00 where the detail page had 11.00).
- An open job shows "TERMINATE" in its end column; "(Ended: ...)" is closed.
- Salaried managers are set up in Flexepos as Hourly 0.00.
- `paylocity_check.py`: Paylocity Employee Id = Flexepos employee number;
  new hires get a temporary 10000+ Id in Paylocity until the owner sets
  the real one (he keeps the master list) - the ID Mismatch sheet is his
  to-do list, so highlight, never auto-fix. Salaried-not-on-list only flags
  people with hours in the last 28 days: former salaried staff's past tips
  were correct (owner, 10/27);
  salaried = Per Check Salary AND Default Hours; salaried excluded from the
  rate check except promotions (latest change switched type).

## Flexepos quirks

JSF/Seam pages: a submit reloads the page and wipes injected JS (re-inject).
Button labels can be padded (`"   Search   "`). Sessions expire mid-run (the
scraper re-logs in). "ERROR : ... Unable to connect to store" means that store
is offline (fail fast). Daily maintenance 4-6 AM Eastern.

Report columns change without notice. Sales-report headers are matched BY
LABEL (app/lib/extractors.js): extra or reordered columns are fine, renamed
ones go in `ALIASES`, optional ones start with `?` in reports.py. Headings with
a pop-up carry a `span.rich-tool-tip` and a trailing ` *`, both stripped.
Before 11/24/2026 matching was exact, so the pop-ups added ~9/28 (Tax) and
~10/26 (Total section; "Surcharge Sales" became "3rd Party Surcharge") made
those sections silently save nothing. A section that is missing from a
rendered report now prints a WARNING during the run - treat it as data loss.

## Working agreements with the owner

- Verify, don't assume. Look at the live site or the data before designing.
  Prove changes against the real database (on a copy) and say what was not tested.
- Flag, don't fix silently. Verification never writes; `fix.py` repairs and
  takes a backup first. Before deleting code, prove it is unused; if unsure, flag it.
- Discuss schema changes before making them.
- **Never overwrite files in Payroll/ when testing** - use a temp config with
  `output_dir` pointed elsewhere. (This was done once by mistake.)
- Snapshot before changing stored data (`lib/backup.py`). Give SQLite absolute
  paths - a relative path silently creates an empty database.
- Never type the Flexepos password or sign in; ask the owner to log in.
- Tell him plainly about your own mistakes. Keep answers short.

## Environment limits

The Linux sandbox has no Playwright and cannot run `.bat` files - live scrapes
and launchers must be tested by the owner. Note what could not be run.

## Open items (as of 2026-10-28)

Keep this list current: add items when they come up, remove them when done.

- **Sales re-pull 9/28 onward (owner, after the 11/24 fix)**: Net Sales,
  surcharge, royalty, discounts, donations, ticket count, average check were
  not saved from 10/26, and the Tax section (sales tax, gross receipts, tax
  exempt, etc.) not from 9/28. Run
  `python app\run.py --start 2026-09-28 --end <yesterday> --no-timecard --force`,
  then check sales_daily has no zero net_sales/sales_tax rows from 9/28.
- **Donations by type** (Donation Type | Quantity | Total) is on the sales
  report but not stored; only the donations total is. Add if wanted.

- **Scheduled daily scrape** - set up Task Scheduler for `run_flexepos.bat`
  (see app/docs/SCHEDULING.md). Later. Every logged run of the .bat so far
  was stopped partway; scrapes are currently run by hand.
- **5069 on 2026-08-24**: `cc_total` 1261.50 is $20 more than sales 1165.06 +
  tips 76.44 (`verify.py db`). Not investigated.
- **Confirm on Windows** the first `verify.py sales` run after 10/21: it should
  finish in ~2 min. If a week is skipped, check the browser was really
  stopped (`kill_browser` uses PowerShell; only the Linux path was tested).
- **GitHub repo cleanup (urgent, owner)**: the 11/10 first commit to the
  PRIVATE repo ukitlol/FlexePOS-Scraper held everything - config.ini with the
  Flexepos password, flexepos.db + backups, payroll workbooks, time imports,
  Paylocity rates, and Reference/11.08.26 employee import.xlsx with 2
  employees' SSNs, birthdates and bank account numbers. .gitignore added
  11/10; the commit must be replaced (history), and the Flexepos password
  changed.
- **Restore lost hours (11/13)**: run Verify data -> Payroll for the full range
  (6/25 -> yesterday) with the 11/13 fixes; it should flag Jack Levasseur's 11
  days (7/21-8/6, 5069) and Tanner Dashner's 5143 8/24-8/25 + 5123 7/24 as
  missing - fix.py restores them from payroll and locks them (hours_override).
  Tiana Tuck (122.57 h), Annaya Jackson (33.03 h) and Benjamin
  Jackson-Gillihan (58 h): their Flexepos end dates are before their last
  shift (see Data facts) - correct those in Flexepos first, then verify. Already-paid periods are
  unaffected (workbooks were built before the loss).
- **Correct 7 Flexepos job end dates** (owner): see Data facts, "A termination
  dated BEFORE someone's last shift" - 3 at 5069 known, plus McGuire,
  Arrington (5069), Santiago (5123), Johnson (5132).
- **Flexepos number 4058** is Naaziyr Brister's (5003, and Paylocity) but
  Flexepos also used it for Tanner Dashner at 5143 on 8/24-8/25. Owner to check.
- **Pay rates were NOT saved** (still 0 after the 11/9 refresh; since 11/13 the
  refresh prints why the bulk read failed and falls back to one page at a
  time - read that output on the next run) by the 10/27 4:33 PM roster refresh (0 rows
  have pay_rate). Cause unknown - need that run's output; suspect the detail
  page fetch (`employee_jobs_many`). Chrome session had expired on 10/28, so
  not re-tested live.
- **Kim Colyer** (5143, started 10/22) added to [salaried] on 10/28 with the
  45h default - owner to confirm her minimum (Paylocity Default Hours 50 per
  check; GMs have 90 = 45/wk). The saved 10-25-2026_Payroll.xlsx still pays
  her as Hourly with $83.27 tips: rebuild the 10/12-10/25 workbook + time
  import (payroll.py --period-end 2026-10-25); her tips then go to 5143's
  hourly staff (total unchanged, 456.82).
- Mikalah Roberts (2560): Paylocity 11.00, Flexepos showed 12.50 (Payroll
  report, 10/27). Confirm with the real rate check.
- `roster.py --start-dates` has never run against the live site; try one store.
- **ID mismatches** (owner fixes in Paylocity): Kim Colyer Flexepos 6974 vs
  Paylocity 10005; Ashley Behrend 798 vs 5555.
- 5034 labor on 10/12 and 10/14 differs from Flexepos (sales check 10/21);
  menu Fix flagged data -> flags_sales.csv re-pulls those two days.

Resolved 10/21: "Page crashed" errors (one browser crash at 10:52 cascaded
through every later job; the scraper now restarts a dead browser), the sales
check hanging (see Data facts).
Also resolved: 09-27 tips (owner says fine); GM minimum-hours logic (built and
tested on a DB copy against 9/28-10/11 and 10/12-10/25 - hours, tips and the
time import identical to the old code; only the flags changed). Workbook layout:
Bonus/Gas removed, Total Hourly/Salary Hours added, deduction note removed from
row 2, salaried people with no hours still get a line.

`Payroll/2026/Employee inserts/` holds the owner's Paylocity WebLink new-hire
import (template: `Reference/WebLinkEmployeeImportSheet(3).xlsx`). No script
uses it - leave it alone.
