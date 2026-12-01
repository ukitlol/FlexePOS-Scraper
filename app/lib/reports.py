"""
reports.py
---------------------------------------------------------------------------
Declarative specification of every Flexepos report we scrape.

Each Section maps a table on the rendered report page to a SQLite table.
`headers` are matched (exactly, in order) against a table's header row so the
right nested table is found. `columns` describe how each cell becomes a DB
column. Column source is either an int (index into the row's cells) or a
("const", value) tuple for a literal (used to tag electronic-payment rows).
---------------------------------------------------------------------------
"""
from dataclasses import dataclass, field
from typing import List, Optional, Tuple, Union

BASE = "https://fms.flexepos.com/FlexeposWeb/"

Source = Union[int, Tuple[str, object]]


@dataclass
class Column:
    name: str
    src: Source
    kind: str = "num"          # "num" (parse to float) or "text"


@dataclass
class Section:
    key: str                    # matches the key returned by the JS extractor
    table: str                  # destination SQLite table
    headers: List[str]          # header row to anchor on
    columns: List[Column]       # cell -> column mapping
    anchor: Optional[str] = None    # section-title keyword (sales report only)
    drop_totals: bool = True    # drop the TOTAL / Total summary row
    transform: Optional[str] = None  # special handling flag (e.g. "timecard")


@dataclass
class Scalar:
    key: str
    anchor: str
    column: str


@dataclass
class Report:
    key: str
    url: str
    flow: str                   # "submit" or "select_all"
    sections: List[Section] = field(default_factory=list)
    scalars: List[Scalar] = field(default_factory=list)
    summary_table: Optional[str] = None   # table that holds the scalars row
    group_by: Optional[str] = None        # set the "Group By" dropdown, e.g. "Daily"
    # Reports that contribute columns to the single sales_daily row rather than
    # rows of their own. Both of these upsert into the same store-day.
    flatten: Optional[str] = None
    # Payroll is pulled live by verify.py but never stored here; the time card
    # (with payroll's corrections in hours_override) is what gets stored.
    persist: bool = True
    # A page that RENDERED with no rows is a genuine answer for some reports -
    # a store-day with no deposits or payouts, or no delivery orders. For
    # those, rendered-and-empty is logged "ok" instead of "empty", so it is not
    # re-pulled every run and does not raise a warning. A page that never
    # rendered is still a failure either way. See empty_is_genuine().
    may_be_empty: bool = False


# --- helpers to keep the spec compact --------------------------------------
def C(name, src, kind="num"):
    return Column(name, src, kind)


DAY = 0  # column 0 is almost always the "Day"/"Date" label


REPORTS: List[Report] = [
    # =====================================================================
    # 1. Detail Store Sales Report  (all 15 sections via "Select All")
    # =====================================================================
    Report(
        key="store_sales",
        url=BASE + "reports/sales.seam",
        flow="select_all",
        flatten="sales_daily",
        sections=[
            Section("net", "store_sales_net",
                    ["Day", "Net Sales", "Surcharge Sales", "Royalty Sales",
                     "Total Discounts and Coupons", "Pre-Discount Sales",
                     "Donations", "Ticket Count", "Average Check"],
                    [C("net_sales", 1), C("surcharge_sales", 2),
                     C("royalty_sales", 3), C("total_discounts_coupons", 4),
                     C("pre_discount_sales", 5), C("donations", 6),
                     C("ticket_count", 7), C("average_check", 8)],
                    anchor="Net Sales:"),
            Section("bread", "store_sales_bread",
                    ["Day", "Register", "Manager", "Over/Short",
                     "Average Sales per Loaf"],
                    [C("register", 1), C("manager", 2), C("over_short", 3),
                     C("avg_sales_per_loaf", 4)],
                    anchor="Bread:"),
            Section("discounts", "store_sales_discounts",
                    ["Day", "Number", "Amount", "% of Sales"],
                    [C("number", 1), C("amount", 2), C("pct_of_sales", 3)],
                    anchor="Discounts:"),
            Section("coupons", "store_sales_coupons",
                    ["Day", "Number", "Amount", "% of Sales"],
                    [C("number", 1), C("amount", 2), C("pct_of_sales", 3)],
                    anchor="Coupons:"),
            Section("voids", "store_sales_voids",
                    ["Day", "Voided Items", "Amount"],
                    [C("voided_items", 1), C("amount", 2)],
                    anchor="Voids:"),
            Section("refunds", "store_sales_refunds",
                    ["Day", "Tickets", "Amount"],
                    [C("tickets", 1), C("amount", 2)],
                    anchor="Refunds:"),
            Section("canceled", "store_sales_canceled",
                    ["Day", "Count", "Amount"],
                    [C("count", 1), C("amount", 2)],
                    anchor="Canceled Tickets:"),
            Section("payments", "store_sales_payments",
                    ["Day", "Cash", "Check", "InStore Credit Card",
                     "Online Credit Card", "Gift Card", "Online Gift Card",
                     "House Account", "Remote Payment", "Third Party"],
                    [C("cash", 1), C("check_amt", 2), C("instore_cc", 3),
                     C("online_cc", 4), C("gift_card", 5),
                     C("online_gift_card", 6), C("house_account", 7),
                     C("remote_payment", 8), C("third_party", 9)],
                    anchor="Payment Breakdown"),
            Section("labor", "store_sales_labor",
                    ["Day", "Labor Hours", "Labor Avg. Rate", "Labor Wages"],
                    [C("labor_hours", 1), C("labor_avg_rate", 2),
                     C("labor_wages", 3)],
                    anchor="Labor:"),
            Section("tax", "store_sales_tax",
                    ["Day", "Gross Receipts", "Non-Taxable Sales", "Tax Exempt",
                     "3rd Party Tax Exempt", "Total Deductions",
                     "Subject to Tax", "Sales Tax", "ST-14 Tax",
                     "?Tax Remitted by 3rd Party"],          # '?' = optional
                    [C("gross_receipts", 1), C("non_taxable_sales", 2),
                     C("tax_exempt", 3), C("third_party_tax_exempt", 4),
                     C("total_deductions", 5), C("subject_to_tax", 6),
                     C("sales_tax", 7), C("st14_tax", 8),
                     C("tax_remitted_3rd_party", 9)],
                    anchor="Collected Tax"),
            # Gift Cards Sold and Catering are full tables (count + amount /
            # pre-discount sales + ticket count), not just the scalar shown in
            # the collapsed section header.  Anchored so they aren't confused
            # with other "Day, Count, Amount" tables (e.g. Canceled Tickets).
            Section("gift_cards_sold", "store_sales_gift_cards_sold",
                    ["Day", "Count", "Amount"],
                    [C("count", 1), C("amount", 2)],
                    anchor="Gift Cards Sold:"),
            Section("catering", "store_sales_catering",
                    ["Day", "Pre-Discount Sales", "Ticket Count"],
                    [C("pre_discount_sales", 1), C("ticket_count", 2)],
                    anchor="Catering:"),
        ],
        scalars=[
            Scalar("register_audit_cid", "Register Audit", "register_audit_cid"),
        ],
    ),

    # =====================================================================
    # 2. Product Mix Report  (PLU-level + PLU-group level)
    # =====================================================================
    Report(
        key="product_mix",
        url=BASE + "PLU_mix.seam",
        flow="submit",
        sections=[
            Section("plu", "product_mix",
                    ["PLU", "Button Name", "Size", "Quantity", "Revenue",
                     "Avg Price", "Discounts", "% of Sales"],
                    [C("plu", 0, "text"), C("button_name", 1, "text"),
                     C("size", 2, "text"), C("quantity", 3), C("revenue", 4),
                     C("avg_price", 5), C("discounts", 6), C("pct_of_sales", 7)],
                    drop_totals=True),
        ],
    ),

    # =====================================================================
    # 3. Store Time Card  (per-employee hours; week grid -> single day)
    # =====================================================================
    Report(
        key="time_card",
        url=BASE + "time_card.seam",
        flow="submit",
        sections=[
            Section("hours", "time_card",
                    ["Employee Name", "Monday", "Tuesday", "Wednesday",
                     "Thursday", "Friday", "Saturday", "Sunday"],
                    [C("employee_name", 0, "text"), C("hours", -1)],
                    drop_totals=True, transform="timecard"),
        ],
    ),

    # =====================================================================
    # 4. Store Payroll  (per-employee wages)
    # =====================================================================
    Report(
        key="payroll",
        url=BASE + "tools/payroll.seam",
        flow="submit",
        persist=False,          # pulled live for verification; not stored
        sections=[
            Section("payroll", "payroll",
                    ["Employee Name", "Employee Number", "Regular Hours",
                     "Overtime Hours", "Pay Rate", "Wages", "Incomplete"],
                    [C("employee_name", 0, "text"),
                     C("employee_number", 1, "text"),
                     C("regular_hours", 2), C("overtime_hours", 3),
                     C("pay_rate", 4), C("wages", 5),
                     C("incomplete", 6, "text")],
                    drop_totals=True),
        ],
    ),

    # =====================================================================
    # 5. Store Transactions  (deposits / payouts / payins)
    # =====================================================================
    Report(
        key="store_transactions",
        may_be_empty=True,
        url=BASE + "transaction.seam",
        flow="submit",
        sections=[
            Section("txns", "store_transactions",
                    ["Date", "Time", "Type", "Company", "Reference #",
                     "Amount", "Comments"],
                    [C("txn_time", 1, "text"), C("type", 2, "text"),
                     C("company", 3, "text"), C("reference_num", 4, "text"),
                     C("amount", 5), C("comments", 6, "text")],
                    drop_totals=True),
        ],
    ),

    # =====================================================================
    # 6. Electronic Payment Report  (card-type breakdown, 3 sub-tables)
    # =====================================================================
    Report(
        key="electronic_payment",
        url=BASE + "reports/cards_detail.seam",
        flow="submit",
        flatten="sales_daily",
        sections=[
            Section("instore", "card_payments",
                    ["", "Sale Amount", "Tip Amount", "Payment Total"],
                    [C("section", ("const", "in_store"), "text"),
                     C("card_type", 0, "text"),
                     C("sale_amount", 1), C("tip_amount", 2),
                     C("wld_tip_amount", ("const", None)),
                     C("payment_total", 3)],
                    drop_totals=True),
            Section("online", "card_payments",
                    ["", "Sale Amount", "Tip Amount (Excluding WLD)",
                     "WLD Tip Amount", "Payment Total"],
                    [C("section", ("const", "online"), "text"),
                     C("card_type", 0, "text"),
                     C("sale_amount", 1), C("tip_amount", 2),
                     C("wld_tip_amount", 3), C("payment_total", 4)],
                    drop_totals=True),
            Section("giftcard", "card_payments",
                    ["", "Sale Amount", "Tip Amount (Excluding WLD)",
                     "WLD Tip Amount", "Total"],
                    [C("section", ("const", "gift_card"), "text"),
                     C("card_type", 0, "text"),
                     C("sale_amount", 1), C("tip_amount", 2),
                     C("wld_tip_amount", 3), C("payment_total", 4)],
                    drop_totals=True),
        ],
    ),

    # =====================================================================
    # 7. Third Party Transaction Report  (individual delivery orders)
    # =====================================================================
    Report(
        key="third_party",
        may_be_empty=True,
        url=BASE + "remote_trans.seam",
        flow="submit",
        sections=[
            Section("orders", "third_party_txn",
                    ["Date", "Time", "Sales Ticket", "Net Sales",
                     "Surcharge Sales", "Sales Tax", "Tip", "Total",
                     "Payment Name", "Reference Number"],
                    [C("txn_time", 1, "text"), C("sales_ticket", 2, "text"),
                     C("net_sales", 3), C("surcharge_sales", 4),
                     C("sales_tax", 5), C("tip", 6), C("total", 7),
                     C("payment_name", 8, "text"),
                     C("reference_number", 9, "text")],
                    drop_totals=True),
        ],
    ),

    # =====================================================================
    # 8. Tip Breakdown Report  (store-level daily tips by channel)
    # =====================================================================
    Report(
        key="tip_breakdown",
        url=BASE + "reports/tipBreakdown.seam",
        flow="submit",
        group_by="Daily",
        sections=[
            # The full 12-column header is used only to locate the table; we
            # keep just the daily Total (the only value the payroll report
            # uses). Store, biz_date and total are all that's stored.
            Section("tips", "tip_breakdown",
                    ["In Store Date", "In Store Dine In", "In Store Take Out",
                     "In Store Take Out Catering", "In Store Delivery",
                     "In Store Delivery Catering", "Online Take Out",
                     "Online Take Out Catering", "Online Delivery",
                     "Online Delivery Catering", "Pay-Ins", "Total"],
                    [C("total", 11)],
                    drop_totals=True),
        ],
    ),
]


def report_by_key(k: str) -> Report:
    for r in REPORTS:
        if r.key == k:
            return r
    raise KeyError(k)
