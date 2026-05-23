from __future__ import annotations

import sqlite3


def ensure_extended_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS bank_transactions (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          row_hash TEXT NOT NULL UNIQUE,
          statement_period TEXT,
          booking_date TEXT NOT NULL,
          value_date TEXT,
          description TEXT,
          debit REAL,
          credit REAL,
          source_pdf TEXT,
          imported_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_bank_booking ON bank_transactions(booking_date);
        CREATE INDEX IF NOT EXISTS idx_bank_credit ON bank_transactions(credit);

        CREATE TABLE IF NOT EXISTS regiva_sequence (
          year INTEGER PRIMARY KEY,
          last_number INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS receipts (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          shopify_order_id INTEGER NOT NULL UNIQUE,
          order_name TEXT,
          regiva_year INTEGER NOT NULL,
          regiva_number INTEGER NOT NULL,
          customer_name TEXT,
          vat_rate REAL NOT NULL DEFAULT 22,
          total_net REAL,
          total_vat REAL,
          total_gross REAL,
          pdf_relpath TEXT,
          created_at TEXT NOT NULL,
          UNIQUE(regiva_year, regiva_number)
        );

        CREATE INDEX IF NOT EXISTS idx_receipts_order ON receipts(shopify_order_id);

        CREATE TABLE IF NOT EXISTS reconciliation_matches (
          shopify_order_id INTEGER PRIMARY KEY,
          tiktok_order_id TEXT,
          tiktok_principal_amount REAL,
          tiktok_principal_date TEXT,
          bank_transaction_id INTEGER REFERENCES bank_transactions(id),
          bank_credit REAL,
          amount_diff_tiktok_minus_bank REAL,
          match_within_tolerance INTEGER NOT NULL DEFAULT 0,
          ambiguous INTEGER NOT NULL DEFAULT 0,
          plausible_bank_ids TEXT,
          receipt_id INTEGER REFERENCES receipts(id),
          notes TEXT,
          updated_at TEXT NOT NULL
        );
        """
    )
    cols = {row[1] for row in conn.execute("PRAGMA table_info(bank_transactions)").fetchall()}
    if "reconcile_ref" not in cols:
        conn.execute("ALTER TABLE bank_transactions ADD COLUMN reconcile_ref TEXT")
    if "tiktok_fee_amount" not in cols:
        conn.execute("ALTER TABLE bank_transactions ADD COLUMN tiktok_fee_amount REAL")
    if "tiktok_payment_ids" not in cols:
        conn.execute("ALTER TABLE bank_transactions ADD COLUMN tiktok_payment_ids TEXT")
    if "shopify_order_labels" not in cols:
        conn.execute("ALTER TABLE bank_transactions ADD COLUMN shopify_order_labels TEXT")
    if "shopify_payout_ids" not in cols:
        conn.execute("ALTER TABLE bank_transactions ADD COLUMN shopify_payout_ids TEXT")


def rebuild_reconciliation_detail_view(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        DROP VIEW IF EXISTS reconciliation_detail;
        CREATE VIEW reconciliation_detail AS
        SELECT
          r.shopify_order_id,
          r.shopify_order_name,
          r.shopify_total_sales,
          r.shopify_tiktok_tag_id,
          r.tiktok_principal_payment_date,
          r.tiktok_principal_payment_amount,
          r.match_status,
          m.bank_transaction_id,
          m.bank_credit,
          m.amount_diff_tiktok_minus_bank,
          m.match_within_tolerance,
          m.ambiguous,
          m.plausible_bank_ids,
          m.notes AS match_notes,
          b.booking_date AS bank_booking_date,
          b.value_date AS bank_value_date,
          b.description AS bank_description,
          b.debit AS bank_debit,
          b.credit AS bank_credit_raw,
          rec.id AS receipt_id,
          rec.regiva_year,
          rec.regiva_number,
          rec.pdf_relpath AS receipt_pdf_path
        FROM reconciliation_orders r
        LEFT JOIN reconciliation_matches m ON m.shopify_order_id = r.shopify_order_id
        LEFT JOIN bank_transactions b ON b.id = m.bank_transaction_id
        LEFT JOIN receipts rec ON rec.shopify_order_id = r.shopify_order_id;
        """
    )
