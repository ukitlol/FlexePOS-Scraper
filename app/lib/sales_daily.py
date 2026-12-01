"""
lib/sales_daily.py
---------------------------------------------------------------------------
Flattens the Store Sales report (and the card tip split from the Electronic
Payment report) into ONE row per store-day.

Two reports feed the same row, so writes are an UPSERT of just the columns
that report supplies - never a whole-row replace, or whichever report ran
second would blank the other's columns.

The mapping is written out explicitly rather than derived from the section
specs. It is the one place where "cell in the POS" becomes "column you read",
so being able to see the whole thing at once is worth more than being clever.
---------------------------------------------------------------------------
"""
from datetime import datetime

from .common import num

# section key -> {column in that section : column in sales_daily}
FROM_STORE_SALES = {
    "net": {
        "pre_discount_sales": "gross_sales",
        "total_discounts_coupons": "discounts_coupons",
        "net_sales": "net_sales",
        "surcharge_sales": "surcharge_sales",
        "royalty_sales": "royalty_sales",
        "donations": "donations",
        "ticket_count": "ticket_count",
        "average_check": "average_check",
    },
    "payments": {
        "cash": "cash",
        "check_amt": "check_amt",
        "instore_cc": "cc_total",
        "online_cc": "online_cc_total",
        "gift_card": "gift_card",
        "online_gift_card": "online_gift_card",
        "house_account": "house_account",
        "remote_payment": "remote_payment",
        "third_party": "third_party",
    },
    "bread": {
        "register": "bread_register",
        "manager": "bread_manager",
        "over_short": "bread_over_short",
        "avg_sales_per_loaf": "avg_sales_per_loaf",
    },
    "discounts": {"number": "discount_count", "amount": "discount_amount",
                  "pct_of_sales": "discount_pct"},
    "coupons":   {"number": "coupon_count", "amount": "coupon_amount",
                  "pct_of_sales": "coupon_pct"},
    "voids":     {"voided_items": "void_count", "amount": "void_amount"},
    "refunds":   {"tickets": "refund_count", "amount": "refund_amount"},
    "canceled":  {"count": "canceled_count", "amount": "canceled_amount"},
    "gift_cards_sold": {"count": "gift_cards_sold_count",
                        "amount": "gift_cards_sold_amount"},
    "catering":  {"pre_discount_sales": "catering_sales",
                  "ticket_count": "catering_ticket_count"},
    "labor":     {"labor_hours": "labor_hours",
                  "labor_avg_rate": "labor_avg_rate",
                  "labor_wages": "labor_wages"},
    "tax": {
        "gross_receipts": "gross_receipts",
        "non_taxable_sales": "non_taxable_sales",
        "tax_exempt": "tax_exempt",
        "third_party_tax_exempt": "third_party_tax_exempt",
        "total_deductions": "total_deductions",
        "subject_to_tax": "subject_to_tax",
        "sales_tax": "sales_tax",
        "st14_tax": "st14_tax",
        "tax_remitted_3rd_party": "tax_remitted_3rd_party",
    },
}

# Electronic Payment: card SALES and TIPS by channel. store_sales only carries
# the combined figure, so this is the only source of the split.
CARD_SECTIONS = {"instore": ("cc_sales", "cc_tips"),
                 "online": ("online_cc_sales", "online_cc_tips"),
                 "giftcard": (None, "gift_card_tips")}


def _cells_for_day(section, rows, want_iso):
    """The row of a date-keyed section belonging to one day."""
    from .recover import row_date
    out = []
    for cells in rows or []:
        if row_date(cells) == want_iso:
            out.append(cells)
    return out


def from_store_sales(report, extracted, biz_date, include_scalars=True):
    """{column: value} contributed by the Store Sales report for one day.

    `include_scalars` must be FALSE when the extraction covers more than one
    day. Register Audit is a section-header scalar - the POS reports a single
    figure for whatever range you asked for, not one per day - so attributing
    it to each day of a week would be wrong. The daily scrape pulls one day at
    a time and can keep it; the weekly verify and any widened-range recovery
    cannot."""
    vals = {}
    by_key = {s.key: s for s in report.sections}
    for skey, colmap in FROM_STORE_SALES.items():
        section = by_key.get(skey)
        if section is None:
            continue
        rows = _cells_for_day(section, extracted.get(skey), biz_date)
        if not rows:
            continue
        cells = rows[0]
        for col in section.columns:
            target = colmap.get(col.name)
            if target is None or not isinstance(col.src, int):
                continue
            if 0 <= col.src < len(cells):
                vals[target] = num(cells[col.src])
    if include_scalars:
        ra = extracted.get("register_audit_cid")
        if ra is not None:
            vals["register_audit"] = num(ra)
    return vals


def from_card_report(report, extracted):
    """{column: value} contributed by the Electronic Payment report.

    That report is not date-keyed - it is already scoped to the requested day -
    so every row belongs to the day being written."""
    vals = {}
    by_key = {s.key: s for s in report.sections}
    for skey, (sale_col, tip_col) in CARD_SECTIONS.items():
        section = by_key.get(skey)
        if section is None:
            continue
        rows = extracted.get(skey)
        if rows is None:
            continue
        idx = {c.name: c.src for c in section.columns if isinstance(c.src, int)}
        sale = tip = 0.0
        seen = False
        for cells in rows:
            if not cells or not (cells[0] or "").strip():
                continue
            if "total" in str(cells[0]).lower():
                continue
            seen = True
            if "sale_amount" in idx and idx["sale_amount"] < len(cells):
                sale += num(cells[idx["sale_amount"]]) or 0.0
            for tcol in ("tip_amount", "wld_tip_amount"):
                if tcol in idx and idx[tcol] < len(cells):
                    tip += num(cells[idx[tcol]]) or 0.0
        if not seen:
            continue
        if sale_col:
            vals[sale_col] = round(sale, 2)
        if tip_col:
            vals[tip_col] = round(tip, 2)
    return vals


def deposits_and_payouts(conn, store, biz_date):
    """Bank deposit / payout totals, read back out of store_transactions so the
    figure is never stored twice from two scrapes.

    FALLBACK: the Bank Deposits detail rows are sometimes simply absent for a
    day. When that happens the "Register Audit (CID)" line on the same Store
    Sales report still shows the day's cash, so it is used instead and
    bank_deposit_source records that it was.

    Two things make this safe, both checked against the live report:
      * CID is a SECTION-HEADER SCALAR covering the whole requested range, so
        it is only equal to one day's cash when the report was pulled for a
        single day. The stored register_audit is written per store-day by the
        daily scrape, so reading it back per day is correct - but never sum it
        across days or re-derive it from a multi-day pull.
      * CID and the deposit total are NOT the same measure. On 1060 of 1132
        store-days that have both they agree exactly; the 72 that differ all
        have several deposits that day, where cash from earlier days is being
        banked. CID is what the day generated, a deposit is what was taken to
        the bank. So the fallback is a stand-in, and it is labelled as one."""
    r = conn.execute(
        """SELECT
             ROUND(COALESCE(SUM(CASE WHEN type LIKE '%eposit%' THEN amount END),0),2),
             ROUND(COALESCE(SUM(CASE WHEN type LIKE '%ayout%' THEN amount END),0),2),
             COALESCE(SUM(CASE WHEN type LIKE '%ayout%' THEN 1 END),0),
             COALESCE(SUM(CASE WHEN type LIKE '%eposit%' THEN 1 END),0)
           FROM store_transactions WHERE store=? AND biz_date=?""",
        (store, biz_date)).fetchone()
    deposit, source = r[0], ("transactions" if r[3] else None)

    if not r[3]:                       # no deposit rows at all for this day
        cid = conn.execute(
            "SELECT register_audit FROM sales_daily WHERE store=? AND biz_date=?",
            (store, biz_date)).fetchone()
        if cid and cid[0] is not None and round(float(cid[0]), 2) != 0.0:
            deposit, source = round(float(cid[0]), 2), "cid"

    return {"bank_deposit": deposit, "bank_deposit_source": source,
            "payout_amount": abs(r[1] or 0.0), "payout_count": r[2]}


def rebuild_deposits(conn, store=None, dry_run=False):
    """Recompute bank_deposit / payouts for store-days already in the DB.

    Needed because the CID fallback only fires while store_transactions is
    being ingested; days scraped before the fallback existed keep their empty
    deposit until this is run. No browser, no re-scrape - it only re-reads
    tables already present. Returns (changed, [(store, date, old, new, source)])."""
    q = "SELECT store, biz_date FROM sales_daily"
    args = []
    if store:
        q += " WHERE store=?"
        args.append(str(store))
    changed = []
    for st, day in conn.execute(q + " ORDER BY store, biz_date", args).fetchall():
        cur = conn.execute(
            "SELECT bank_deposit, bank_deposit_source FROM sales_daily "
            "WHERE store=? AND biz_date=?", (st, day)).fetchone()
        new = deposits_and_payouts(conn, st, day)
        old_v = None if cur[0] is None else round(float(cur[0]), 2)
        new_v = None if new["bank_deposit"] is None else round(float(new["bank_deposit"]), 2)
        if old_v != new_v or (cur[1] or None) != new["bank_deposit_source"]:
            changed.append((st, day, old_v, new_v, new["bank_deposit_source"]))
            if not dry_run:
                upsert(conn, st, day, new)
    return len(changed), changed


def upsert(conn, store, biz_date, values):
    """Write just these columns for this store-day, leaving the rest alone."""
    values = {k: v for k, v in values.items() if k is not None}
    if not values:
        return 0
    cols = list(values)
    now = datetime.now().isoformat(timespec="seconds")
    placeholders = ", ".join("?" * (len(cols) + 3))
    setters = ", ".join(f'"{c}"=excluded."{c}"' for c in cols)
    conn.execute(
        f'INSERT INTO sales_daily (store, biz_date, {", ".join(chr(34)+c+chr(34) for c in cols)}, scraped_at) '
        f'VALUES ({placeholders}) '
        f'ON CONFLICT(store, biz_date) DO UPDATE SET {setters}, scraped_at=excluded.scraped_at',
        [store, biz_date] + [values[c] for c in cols] + [now])
    conn.commit()
    return 1
