"""
lib/schema.py
---------------------------------------------------------------------------
The database, defined in one place.

Nine tables instead of the previous twenty-six. The guiding rules:

  * one row per store-day for anything daily (sales_daily), rather than
    fourteen parallel store_sales_* tables that always had to be joined,
  * no duplicated facts - bank deposits and register audits live in
    store_transactions only, and the card tip split is folded into
    sales_daily instead of a separate card_payments table,
  * plain INTEGER PRIMARY KEY, not AUTOINCREMENT, so SQLite never creates
    the sqlite_sequence bookkeeping table,
  * employment is described by dates (start_date / termination_date) so
    "were they employed during period P" is derivable without snapshots.
---------------------------------------------------------------------------
"""

# Columns of sales_daily, in sheet order. Everything a store-day needs, drawn
# from the Store Sales report plus the Electronic Payment report (the card tip
# split) - the two reports upsert into the same row.
SALES_DAILY_COLUMNS = [
    # --- headline -------------------------------------------------------
    ("gross_sales", "REAL"),            # pre-discount sales
    ("discounts_coupons", "REAL"),
    ("net_sales", "REAL"),
    ("sales_tax", "REAL"),
    ("surcharge_sales", "REAL"),
    ("royalty_sales", "REAL"),
    ("donations", "REAL"),
    ("ticket_count", "REAL"),
    ("average_check", "REAL"),
    # --- cash handling --------------------------------------------------
    ("cash", "REAL"),
    ("check_amt", "REAL"),
    ("bank_deposit", "REAL"),           # summed from store_transactions
    # Where bank_deposit came from: 'transactions' (the Bank Deposits detail
    # rows) or 'cid' (the "Register Audit (CID)" line, used only when the
    # detail rows are missing). They are not the same measure - CID is the
    # cash THAT DAY generated, while a deposit can bank earlier days' cash -
    # so the source has to travel with the number.
    ("bank_deposit_source", "TEXT"),
    ("register_audit", "REAL"),
    ("payout_count", "REAL"),
    ("payout_amount", "REAL"),
    # --- card / electronic payments (tip split from Electronic Payment) --
    ("cc_total", "REAL"),               # in-store credit card, incl. tips
    ("cc_sales", "REAL"),
    ("cc_tips", "REAL"),
    ("online_cc_total", "REAL"),
    ("online_cc_sales", "REAL"),
    ("online_cc_tips", "REAL"),
    ("gift_card", "REAL"),
    ("online_gift_card", "REAL"),
    ("gift_card_tips", "REAL"),
    ("house_account", "REAL"),
    ("remote_payment", "REAL"),
    ("third_party", "REAL"),
    # --- bread ----------------------------------------------------------
    ("bread_register", "REAL"),
    ("bread_manager", "REAL"),
    ("bread_over_short", "REAL"),
    ("avg_sales_per_loaf", "REAL"),
    # --- discounts / coupons / voids / refunds / cancels -----------------
    ("discount_count", "REAL"),
    ("discount_amount", "REAL"),
    ("discount_pct", "REAL"),
    ("coupon_count", "REAL"),
    ("coupon_amount", "REAL"),
    ("coupon_pct", "REAL"),
    ("void_count", "REAL"),
    ("void_amount", "REAL"),
    ("refund_count", "REAL"),
    ("refund_amount", "REAL"),
    ("canceled_count", "REAL"),
    ("canceled_amount", "REAL"),
    # --- gift cards sold / catering -------------------------------------
    ("gift_cards_sold_count", "REAL"),
    ("gift_cards_sold_amount", "REAL"),
    ("catering_sales", "REAL"),
    ("catering_ticket_count", "REAL"),
    # --- labor ----------------------------------------------------------
    ("labor_hours", "REAL"),
    ("labor_avg_rate", "REAL"),
    ("labor_wages", "REAL"),
    # --- tax detail -----------------------------------------------------
    ("gross_receipts", "REAL"),
    ("non_taxable_sales", "REAL"),
    ("tax_exempt", "REAL"),
    ("third_party_tax_exempt", "REAL"),
    ("total_deductions", "REAL"),
    ("subject_to_tax", "REAL"),
    ("st14_tax", "REAL"),
    ("tax_remitted_3rd_party", "REAL"),   # added to the report ~10/2026
]

_SD = ",\n    ".join(f'"{n}" {t}' for n, t in SALES_DAILY_COLUMNS)

TABLES = {

"sales_daily": f"""
CREATE TABLE IF NOT EXISTS sales_daily (
    id INTEGER PRIMARY KEY,
    store TEXT NOT NULL,
    biz_date TEXT NOT NULL,
    {_SD},
    scraped_at TEXT,
    UNIQUE(store, biz_date))""",

"time_card": """
CREATE TABLE IF NOT EXISTS time_card (
    id INTEGER PRIMARY KEY,
    store TEXT NOT NULL,
    biz_date TEXT NOT NULL,
    employee_name TEXT NOT NULL,
    employee_number TEXT,
    employee_id TEXT,
    hours REAL,
    scraped_at TEXT)""",

# One row per person per store per stint. Rehires produce a second row, which
# is why start_date is part of the key. status is Active/Terminated as the POS
# reports it; termination_date is NULL while the assignment is open.
"employees": """
CREATE TABLE IF NOT EXISTS employees (
    id INTEGER PRIMARY KEY,
    store TEXT NOT NULL,
    employee_id TEXT NOT NULL,
    employee_number TEXT,
    employee_name TEXT NOT NULL,
    role TEXT,
    status TEXT,
    start_date TEXT NOT NULL DEFAULT '',   -- '' = not looked up yet
    termination_date TEXT,                 -- NULL = still employed
    detail_href TEXT,
    captured_on TEXT,
    scraped_at TEXT,
    -- from the person's detail page (Employee Job Information), read by
    -- roster.py; compared with Paylocity by paylocity_check.py
    pay_rate REAL,          -- rate on their current (open) job, home store first
    pay_type TEXT,          -- Hourly / Salary, as Flexepos has it
    rate_notes TEXT,        -- other open jobs at a DIFFERENT rate ("5132=12.00"),
                            -- or "no open job"
    rate_read_at TEXT,
    UNIQUE(store, employee_id, start_date))""",

"product_mix": """
CREATE TABLE IF NOT EXISTS product_mix (
    id INTEGER PRIMARY KEY,
    store TEXT NOT NULL,
    biz_date TEXT NOT NULL,
    plu TEXT, button_name TEXT, size TEXT,
    quantity REAL, revenue REAL, avg_price REAL,
    discounts REAL, pct_of_sales REAL,
    scraped_at TEXT)""",

"store_transactions": """
CREATE TABLE IF NOT EXISTS store_transactions (
    id INTEGER PRIMARY KEY,
    store TEXT NOT NULL,
    biz_date TEXT NOT NULL,
    txn_time TEXT, type TEXT, company TEXT, reference_num TEXT,
    amount REAL, comments TEXT,
    scraped_at TEXT)""",

"third_party_txn": """
CREATE TABLE IF NOT EXISTS third_party_txn (
    id INTEGER PRIMARY KEY,
    store TEXT NOT NULL,
    biz_date TEXT NOT NULL,
    txn_time TEXT, sales_ticket TEXT,
    net_sales REAL, surcharge_sales REAL, sales_tax REAL, tip REAL, total REAL,
    payment_name TEXT, reference_number TEXT,
    scraped_at TEXT)""",

"tip_breakdown": """
CREATE TABLE IF NOT EXISTS tip_breakdown (
    id INTEGER PRIMARY KEY,
    store TEXT NOT NULL,
    biz_date TEXT NOT NULL,
    total REAL,
    scraped_at TEXT)""",

"scrape_runs": """
CREATE TABLE IF NOT EXISTS scrape_runs (
    id INTEGER PRIMARY KEY,
    store TEXT, biz_date TEXT, report TEXT,
    status TEXT, rows INTEGER, error TEXT, ts TEXT,
    UNIQUE(store, biz_date, report))""",

# Hours that PAYROLL says are right where the time card disagrees.
#
# The daily scrape deletes and rewrites the last few weeks of time_card from
# the time card grid. Without this table, a correction taken from the payroll
# detail page lasts only until the next morning's scrape puts the time card's
# figure back. Every capture re-applies these rows on top of what it pulled,
# so a correction holds until payroll itself says something different - at
# which point verify.py flags it and fix.py updates the row here.
#   hours = 0  means payroll has no such day: the time card row is removed.
"hours_override": """
CREATE TABLE IF NOT EXISTS hours_override (
    id INTEGER PRIMARY KEY,
    store TEXT NOT NULL,
    biz_date TEXT NOT NULL,
    employee_name TEXT NOT NULL,
    hours REAL NOT NULL,
    time_card_hours REAL,              -- what the time card said at the time
    source TEXT NOT NULL DEFAULT 'payroll_detail',
    applied_at TEXT,
    UNIQUE(store, biz_date, employee_name))""",

# A day that only renders inside a wider date range (the Flexepos single-day
# bug) is recovered by fix.py. Recording it means a future rebuild knows the
# day needs the workaround instead of silently coming back empty.
"manual_fixes": """
CREATE TABLE IF NOT EXISTS manual_fixes (
    id INTEGER PRIMARY KEY,
    store TEXT NOT NULL,
    biz_date TEXT NOT NULL,
    report TEXT NOT NULL,
    method TEXT,
    note TEXT,
    applied_at TEXT,
    UNIQUE(store, biz_date, report))""",
}

INDEXES = [
    'CREATE INDEX IF NOT EXISTS ix_sales_daily ON sales_daily (store, biz_date)',
    'CREATE INDEX IF NOT EXISTS ix_time_card ON time_card (store, biz_date)',
    'CREATE INDEX IF NOT EXISTS ix_time_card_name ON time_card (store, employee_name)',
    'CREATE INDEX IF NOT EXISTS ix_hours_override ON hours_override (store, biz_date)',
    'CREATE INDEX IF NOT EXISTS ix_employees_name ON employees (store, employee_name)',
    'CREATE INDEX IF NOT EXISTS ix_product_mix ON product_mix (store, biz_date)',
    'CREATE INDEX IF NOT EXISTS ix_store_txn ON store_transactions (store, biz_date)',
    'CREATE INDEX IF NOT EXISTS ix_third_party ON third_party_txn (store, biz_date)',
    'CREATE INDEX IF NOT EXISTS ix_tips ON tip_breakdown (store, biz_date)',
]


def _migrate(conn):
    """Add sales_daily columns introduced after a database was created.

    CREATE TABLE IF NOT EXISTS leaves an existing table untouched, so a new
    entry in SALES_DAILY_COLUMNS would never appear on an already-built DB.
    Adding a column is safe and idempotent; nothing here drops or rewrites."""
    try:
        have = {r[1] for r in conn.execute("PRAGMA table_info(sales_daily)")}
    except Exception:                                                 # noqa
        return []
    if not have:
        return []
    added = []
    for name, typ in SALES_DAILY_COLUMNS:
        if name not in have:
            conn.execute(f'ALTER TABLE sales_daily ADD COLUMN "{name}" {typ}')
            added.append(name)
    return added


# employees columns added after the table first existed (10/27/2026)
EMPLOYEE_ADDED_COLUMNS = [("pay_rate", "REAL"), ("pay_type", "TEXT"),
                          ("rate_notes", "TEXT"), ("rate_read_at", "TEXT")]


def _migrate_employees(conn):
    """Add the pay-rate columns to an employees table built before them.
    Adding a column is safe and idempotent; nothing is dropped or rewritten."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(employees)")}
    if not have:
        return
    for name, typ in EMPLOYEE_ADDED_COLUMNS:
        if name not in have:
            conn.execute(f'ALTER TABLE employees ADD COLUMN "{name}" {typ}')


def init(conn):
    for ddl in TABLES.values():
        conn.execute(ddl)
    for ix in INDEXES:
        conn.execute(ix)
    _migrate(conn)
    _migrate_employees(conn)
    conn.commit()
