import sqlite3

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.web.app import (
    _enrich_bank_rows_bonifico_suggest,
    _enrich_bank_rows_regiva_suggest,
    _shopify_order_links_for_bank_row,
)
from tiktok_shopify_reconcile.goodbarber_suggest import enrich_payment_rows_goodbarber_suggest

db = "data/reconcile.db"
conn = sqlite3.connect(db)
conn.row_factory = sqlite3.Row
ensure_extended_schema(conn)

row = conn.execute("SELECT * FROM bank_transactions WHERE id=370").fetchone()
print("DB row:", dict(row))

print("\nindex for shopify id:")
for r in conn.execute(
    "SELECT * FROM receipt_regiva_index WHERE shopify_order_id = 6676394180949"
):
    print(dict(r))

print("\nreceipts for shopify id:")
for r in conn.execute(
    "SELECT regiva_year, regiva_number, order_name FROM receipts WHERE shopify_order_id = 6676394180949"
):
    print(dict(r))

ref = str(row["reconcile_ref"] or "")
links = _shopify_order_links_for_bank_row(
    db,
    reconcile_ref=ref,
    shopify_payout_ids=row["shopify_payout_ids"],
    shopify_order_labels=row["shopify_order_labels"],
)
print("\norder links:", links)

# Simulate app.py bank_rows WITHOUT order_label (current bug?)
bank_row = {
    "id": row["id"],
    "credit": row["credit"],
    "booking_date": row["booking_date"],
    "data_contabile": row["booking_date"],
    "description": row["description"],
    "shopify_order_labels": row["shopify_order_labels"],
    "shopify_payout_ids": row["shopify_payout_ids"],
    "reconcile_ref": ref,
    "reg_iva": str(row["reg_iva"] or ""),
    "reg_iva_suggested": "",
    "bonifico_order_suggested": "",
    "shopify_order_links": links,
}
_enrich_bank_rows_regiva_suggest(conn, [bank_row])
_enrich_bank_rows_bonifico_suggest(conn, [bank_row])
enrich_payment_rows_goodbarber_suggest(conn, [bank_row], channel="bank")
print("\nEnriched WITHOUT order_label in dict:", bank_row)

# With order_label (fix)
bank_row2 = dict(bank_row)
bank_row2["order_label"] = row["order_label"]
bank_row2["reg_iva_suggested"] = ""
bank_row2["bonifico_order_suggested"] = ""
_enrich_bank_rows_regiva_suggest(conn, [bank_row2])
print("\nEnriched WITH order_label:", bank_row2)

print("\n=== VS-10xx in index ===")
for r in conn.execute(
    """
    SELECT order_label, regiva_number, payment_prefix
    FROM receipt_regiva_index
    WHERE order_label LIKE 'VS-10%'
    ORDER BY regiva_number
    LIMIT 15
    """
):
    print(dict(r))

from tiktok_shopify_reconcile.receipt_regiva import regiva_number_for_order

print("\n=== VS-1022..1030 in index ===")
for r in conn.execute(
    """
    SELECT order_label, regiva_number, payment_prefix
    FROM receipt_regiva_index
    WHERE order_label >= 'VS-1022' AND order_label <= 'VS-1030'
    ORDER BY order_label
    """
):
    print(dict(r))

conn.close()
