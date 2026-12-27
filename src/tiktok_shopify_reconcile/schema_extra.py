from __future__ import annotations

import sqlite3

from tiktok_shopify_reconcile.reconciliation_bookmark import ensure_reconciliation_bookmark_schema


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

        CREATE TABLE IF NOT EXISTS paypal_transactions (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          paypal_transaction_id TEXT NOT NULL UNIQUE,
          row_hash TEXT NOT NULL,
          booking_date TEXT NOT NULL,
          value_date TEXT,
          description TEXT,
          debit REAL,
          credit REAL,
          currency TEXT,
          transaction_event_code TEXT,
          transaction_status TEXT,
          fee_amount REAL,
          invoice_id TEXT,
          custom_field TEXT,
          payer_name TEXT,
          is_payout_transfer INTEGER NOT NULL DEFAULT 0,
          source_sync TEXT,
          imported_at TEXT NOT NULL,
          reconcile_ref TEXT,
          shopify_order_ids TEXT,
          shopify_order_labels TEXT,
          reg_iva TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_paypal_booking ON paypal_transactions(booking_date);
        CREATE INDEX IF NOT EXISTS idx_paypal_credit ON paypal_transactions(credit);

        CREATE TABLE IF NOT EXISTS credit_card_transactions (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          row_hash TEXT NOT NULL UNIQUE,
          card_reference TEXT NOT NULL UNIQUE,
          operation_date TEXT NOT NULL,
          booking_date TEXT,
          amount_eur REAL NOT NULL,
          description TEXT,
          currency_original TEXT,
          amount_original REAL,
          commission REAL,
          exchange_rate_eur REAL,
          exchange_rate_usd REAL,
          exchange_markup REAL,
          debit REAL,
          credit REAL,
          source_file TEXT,
          imported_at TEXT NOT NULL,
          reconcile_ref TEXT,
          reg_iva TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_cc_booking ON credit_card_transactions(booking_date);
        CREATE INDEX IF NOT EXISTS idx_cc_operation ON credit_card_transactions(operation_date);

        CREATE TABLE IF NOT EXISTS klarna_settlements (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          payment_reference TEXT NOT NULL UNIQUE,
          payout_date TEXT NOT NULL,
          merchant_id TEXT,
          settlement_currency TEXT DEFAULT 'EUR',
          merchant_settlement_type TEXT,
          total_sale_amount REAL,
          total_fee_amount REAL,
          total_return_amount REAL,
          total_reversal_amount REAL,
          total_commission_amount REAL,
          total_holdback_amount REAL,
          total_repay_amount REAL,
          total_release_amount REAL,
          total_fee_correction_amount REAL,
          total_settlement_amount REAL NOT NULL,
          total_tax_amount REAL,
          bank_transaction_id INTEGER REFERENCES bank_transactions(id),
          reconcile_ref TEXT,
          shopify_order_labels TEXT,
          source_file TEXT,
          row_hash TEXT NOT NULL,
          imported_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_klarna_settlement_payout ON klarna_settlements(payout_date);
        CREATE INDEX IF NOT EXISTS idx_klarna_settlement_bank ON klarna_settlements(bank_transaction_id);

        CREATE TABLE IF NOT EXISTS klarna_orders (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          settlement_id INTEGER NOT NULL REFERENCES klarna_settlements(id),
          klarna_order_id TEXT NOT NULL,
          short_order_id TEXT,
          capture_id TEXT,
          shopify_order_name TEXT,
          shopify_cart_token TEXT,
          shopify_order_id INTEGER REFERENCES shopify_orders(shopify_order_id),
          sale_amount REAL,
          fee_amount REAL,
          net_amount REAL,
          capture_date TEXT,
          sale_date TEXT,
          purchase_country TEXT,
          row_hash TEXT NOT NULL,
          imported_at TEXT NOT NULL,
          UNIQUE(settlement_id, klarna_order_id)
        );

        CREATE INDEX IF NOT EXISTS idx_klarna_orders_shopify ON klarna_orders(shopify_order_id);
        CREATE INDEX IF NOT EXISTS idx_klarna_orders_name ON klarna_orders(shopify_order_name);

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

        CREATE TABLE IF NOT EXISTS invoice_sequence (
          year INTEGER PRIMARY KEY,
          last_number INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS receipt_regiva_index (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          regiva_year INTEGER NOT NULL,
          regiva_number INTEGER NOT NULL,
          order_label TEXT NOT NULL,
          shopify_order_id INTEGER,
          receipt_date TEXT,
          source_filename TEXT,
          payment_channel TEXT,
          payment_prefix TEXT,
          imported_at TEXT NOT NULL,
          UNIQUE(regiva_year, regiva_number)
        );

        CREATE INDEX IF NOT EXISTS idx_receipt_regiva_index_shopify
          ON receipt_regiva_index(shopify_order_id);

        CREATE TABLE IF NOT EXISTS goodbarber_orders (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          goodbarber_order_id TEXT NOT NULL UNIQUE,
          order_num INTEGER NOT NULL,
          order_date TEXT NOT NULL,
          status TEXT,
          email TEXT,
          customer_first_name TEXT,
          customer_last_name TEXT,
          total_eur REAL NOT NULL,
          subtotal REAL,
          taxes REAL,
          shipping REAL,
          payment_mode TEXT,
          invoice_num TEXT,
          origin TEXT,
          source_file TEXT,
          imported_at TEXT NOT NULL,
          row_hash TEXT NOT NULL,
          regiva_year INTEGER,
          regiva_number INTEGER,
          regiva_display TEXT,
          regiva_match_method TEXT,
          payment_hint TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_goodbarber_order_date ON goodbarber_orders(order_date);
        CREATE INDEX IF NOT EXISTS idx_goodbarber_order_num ON goodbarber_orders(order_num);

        CREATE TABLE IF NOT EXISTS stripe_payouts (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          payout_id TEXT NOT NULL UNIQUE,
          amount_eur REAL NOT NULL,
          currency TEXT DEFAULT 'eur',
          created_date TEXT,
          arrival_date TEXT NOT NULL,
          status TEXT,
          source_type TEXT,
          payout_type TEXT,
          method TEXT,
          balance_transaction TEXT,
          destination_name TEXT,
          bank_transaction_id INTEGER REFERENCES bank_transactions(id),
          bank_matched INTEGER NOT NULL DEFAULT 0,
          goodbarber_order_id INTEGER REFERENCES goodbarber_orders(id),
          source_file TEXT,
          row_hash TEXT NOT NULL,
          imported_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_stripe_payout_arrival ON stripe_payouts(arrival_date);
        CREATE INDEX IF NOT EXISTS idx_stripe_payout_bank ON stripe_payouts(bank_transaction_id);

        CREATE TABLE IF NOT EXISTS accounting_entries (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          account_key TEXT NOT NULL,
          account_code TEXT,
          fiscal_year INTEGER NOT NULL,
          reg_date TEXT NOT NULL,
          reg_number INTEGER NOT NULL,
          doc_ref TEXT,
          causale TEXT,
          dare REAL NOT NULL DEFAULT 0,
          avere REAL NOT NULL DEFAULT 0,
          registro_iva TEXT,
          row_kind TEXT NOT NULL,
          rf_numbers TEXT,
          source_file TEXT NOT NULL,
          row_hash TEXT NOT NULL UNIQUE,
          imported_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_accounting_account ON accounting_entries(account_key);
        CREATE INDEX IF NOT EXISTS idx_accounting_reg ON accounting_entries(reg_number);
        CREATE INDEX IF NOT EXISTS idx_accounting_kind ON accounting_entries(row_kind);
        CREATE INDEX IF NOT EXISTS idx_accounting_date ON accounting_entries(reg_date);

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

        CREATE TABLE IF NOT EXISTS shipping (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          shopify_order_id INTEGER NOT NULL UNIQUE,
          order_name TEXT,
          recipient_name TEXT,
          recipient_email TEXT,
          address TEXT,
          city TEXT,
          zip TEXT,
          province TEXT,
          country TEXT,
          recipient_phone TEXT,
          note TEXT,
          colli INTEGER NOT NULL DEFAULT 1,
          bda_ddt TEXT,
          peso_reale_kg REAL NOT NULL DEFAULT 1,
          peso_volume REAL NOT NULL DEFAULT 1,
          is_international INTEGER NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'bozza',
          tracking_number TEXT,
          pushed_to_shopify INTEGER NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_shipping_status ON shipping(status);
        CREATE INDEX IF NOT EXISTS idx_shipping_order ON shipping(shopify_order_id);

        CREATE TABLE IF NOT EXISTS gls_disagiati (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          comune TEXT NOT NULL,
          cap TEXT NOT NULL,
          province TEXT,
          gls_sede TEXT,
          delivery_days INTEGER NOT NULL DEFAULT 3,
          source_file TEXT,
          imported_at TEXT NOT NULL,
          UNIQUE(cap, comune)
        );

        CREATE INDEX IF NOT EXISTS idx_gls_disagiati_cap ON gls_disagiati(cap);
        CREATE INDEX IF NOT EXISTS idx_gls_disagiati_comune ON gls_disagiati(comune);

        CREATE TABLE IF NOT EXISTS gls_shipment_monitor (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          num_spedizione TEXT NOT NULL UNIQUE,
          shipping_id INTEGER REFERENCES shipping(id),
          shopify_order_id INTEGER,
          order_name TEXT,
          source TEXT NOT NULL DEFAULT 'unknown',
          ship_date TEXT,
          gls_close_status TEXT,
          track_status TEXT,
          track_detail TEXT,
          last_track_at TEXT,
          expected_days INTEGER NOT NULL DEFAULT 3,
          days_in_transit INTEGER,
          is_disagiata INTEGER NOT NULL DEFAULT 0,
          shipping_amount_eur REAL,
          recipient_city TEXT,
          recipient_name TEXT,
          recipient_zip TEXT,
          recipient_province TEXT,
          alerts TEXT,
          synced_at TEXT NOT NULL,
          hidden INTEGER NOT NULL DEFAULT 0
        );

        CREATE INDEX IF NOT EXISTS idx_gls_monitor_ship_date ON gls_shipment_monitor(ship_date);
        CREATE INDEX IF NOT EXISTS idx_gls_monitor_shopify ON gls_shipment_monitor(shopify_order_id);

        CREATE TABLE IF NOT EXISTS pn_notes (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          note_date TEXT NOT NULL,
          amount REAL,
          statement_source TEXT,
          reg_pn TEXT,
          notes TEXT,
          resolved INTEGER NOT NULL DEFAULT 0,
          next_year_flag INTEGER NOT NULL DEFAULT 0,
          attachment_original_name TEXT,
          attachment_stored_name TEXT,
          attachment_mime_type TEXT,
          attachment_size_bytes INTEGER,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_pn_notes_date ON pn_notes(note_date);
        CREATE INDEX IF NOT EXISTS idx_pn_notes_resolved ON pn_notes(resolved);

        CREATE TABLE IF NOT EXISTS activities (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          title TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'nuovo',
          priority TEXT NOT NULL DEFAULT 'media',
          due_date TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          started_at TEXT,
          completed_at TEXT,
          work_minutes INTEGER,
          source_type TEXT,
          source_ref TEXT,
          email_message_id TEXT,
          description TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_activities_status ON activities(status);
        CREATE INDEX IF NOT EXISTS idx_activities_due ON activities(due_date);

        CREATE TABLE IF NOT EXISTS activity_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
          event_type TEXT NOT NULL,
          body TEXT NOT NULL,
          meta_json TEXT,
          created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_activity_events_activity ON activity_events(activity_id);

        CREATE TABLE IF NOT EXISTS activity_reminders (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
          event_id INTEGER REFERENCES activity_events(id) ON DELETE SET NULL,
          remind_at TEXT NOT NULL,
          message TEXT,
          status TEXT NOT NULL DEFAULT 'pending',
          source TEXT NOT NULL DEFAULT 'manual',
          created_at TEXT NOT NULL,
          completed_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_activity_reminders_due ON activity_reminders(remind_at);
        CREATE INDEX IF NOT EXISTS idx_activity_reminders_status ON activity_reminders(status);

        CREATE TABLE IF NOT EXISTS activity_attachments (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
          event_id INTEGER NOT NULL REFERENCES activity_events(id) ON DELETE CASCADE,
          stored_name TEXT NOT NULL,
          original_name TEXT NOT NULL,
          mime_type TEXT,
          size_bytes INTEGER NOT NULL,
          created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_activity_attachments_event ON activity_attachments(event_id);
        CREATE INDEX IF NOT EXISTS idx_activity_attachments_activity ON activity_attachments(activity_id);

        CREATE TABLE IF NOT EXISTS app_kv (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL,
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
    if "reg_iva" not in cols:
        conn.execute("ALTER TABLE bank_transactions ADD COLUMN reg_iva TEXT")
    if "order_label" not in cols:
        conn.execute("ALTER TABLE bank_transactions ADD COLUMN order_label TEXT")
    if "report_note" not in cols:
        conn.execute("ALTER TABLE bank_transactions ADD COLUMN report_note TEXT")

    receipt_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(receipts)").fetchall()
    }
    if receipt_cols:
        if "invoice_year" not in receipt_cols:
            conn.execute("ALTER TABLE receipts ADD COLUMN invoice_year INTEGER")
        if "invoice_number" not in receipt_cols:
            conn.execute("ALTER TABLE receipts ADD COLUMN invoice_number INTEGER")
        if "invoice_pdf_relpath" not in receipt_cols:
            conn.execute("ALTER TABLE receipts ADD COLUMN invoice_pdf_relpath TEXT")

    rri_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(receipt_regiva_index)").fetchall()
    }
    if rri_cols:
        if "payment_channel" not in rri_cols:
            conn.execute("ALTER TABLE receipt_regiva_index ADD COLUMN payment_channel TEXT")
        if "payment_prefix" not in rri_cols:
            conn.execute("ALTER TABLE receipt_regiva_index ADD COLUMN payment_prefix TEXT")

    cc_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(credit_card_transactions)").fetchall()
    }
    if cc_cols:
        if "reconcile_ref" not in cc_cols:
            conn.execute("ALTER TABLE credit_card_transactions ADD COLUMN reconcile_ref TEXT")
        if "reg_iva" not in cc_cols:
            conn.execute("ALTER TABLE credit_card_transactions ADD COLUMN reg_iva TEXT")
        if "report_note" not in cc_cols:
            conn.execute("ALTER TABLE credit_card_transactions ADD COLUMN report_note TEXT")

    pt_cols = {row[1] for row in conn.execute("PRAGMA table_info(paypal_transactions)").fetchall()}
    if pt_cols:
        if "reconcile_ref" not in pt_cols:
            conn.execute("ALTER TABLE paypal_transactions ADD COLUMN reconcile_ref TEXT")
        if "shopify_order_ids" not in pt_cols:
            conn.execute("ALTER TABLE paypal_transactions ADD COLUMN shopify_order_ids TEXT")
        if "shopify_order_labels" not in pt_cols:
            conn.execute("ALTER TABLE paypal_transactions ADD COLUMN shopify_order_labels TEXT")
        if "reg_iva" not in pt_cols:
            conn.execute("ALTER TABLE paypal_transactions ADD COLUMN reg_iva TEXT")
            for row in conn.execute(
                "SELECT id, reconcile_ref FROM paypal_transactions "
                "WHERE reconcile_ref IS NOT NULL AND TRIM(reconcile_ref) != ''"
            ):
                ref = str(row[1] or "").strip()
                parts = [p.strip() for p in ref.split("|") if p.strip()]
                auto_sh = bool(parts) and all(
                    p.startswith("SH:") and p[3:].isdigit() for p in parts
                )
                if not auto_sh:
                    conn.execute(
                        "UPDATE paypal_transactions SET reg_iva = ?, reconcile_ref = NULL WHERE id = ?",
                        (ref, row[0]),
                    )
        if "report_note" not in pt_cols:
            conn.execute("ALTER TABLE paypal_transactions ADD COLUMN report_note TEXT")

    rm_cols = {row[1] for row in conn.execute("PRAGMA table_info(reconciliation_matches)").fetchall()}
    if rm_cols and "paypal_transaction_id" not in rm_cols:
        conn.execute(
            "ALTER TABLE reconciliation_matches ADD COLUMN paypal_transaction_id INTEGER "
            "REFERENCES paypal_transactions(id)"
        )
    if rm_cols and "klarna_settlement_id" not in rm_cols:
        conn.execute(
            "ALTER TABLE reconciliation_matches ADD COLUMN klarna_settlement_id INTEGER "
            "REFERENCES klarna_settlements(id)"
        )

    ko_cols = {row[1] for row in conn.execute("PRAGMA table_info(klarna_orders)").fetchall()}
    if ko_cols:
        if "shopify_candidate_id" not in ko_cols:
            conn.execute(
                "ALTER TABLE klarna_orders ADD COLUMN shopify_candidate_id INTEGER "
                "REFERENCES shopify_orders(shopify_order_id)"
            )
        if "shopify_match_status" not in ko_cols:
            conn.execute("ALTER TABLE klarna_orders ADD COLUMN shopify_match_status TEXT")

    sh_cols = {row[1] for row in conn.execute("PRAGMA table_info(shipping)").fetchall()}
    if sh_cols:
        if "gls_contatore_progressivo" not in sh_cols:
            conn.execute("ALTER TABLE shipping ADD COLUMN gls_contatore_progressivo TEXT")
        if "recipient_phone" not in sh_cols:
            conn.execute("ALTER TABLE shipping ADD COLUMN recipient_phone TEXT")

    pn_cols = {row[1] for row in conn.execute("PRAGMA table_info(pn_notes)").fetchall()}
    if pn_cols and "next_year_flag" not in pn_cols:
        conn.execute(
            "ALTER TABLE pn_notes ADD COLUMN next_year_flag INTEGER NOT NULL DEFAULT 0"
        )

    act_cols = {row[1] for row in conn.execute("PRAGMA table_info(activities)").fetchall()}
    if act_cols and "description" not in act_cols:
        conn.execute("ALTER TABLE activities ADD COLUMN description TEXT")

    gb_cols = {row[1] for row in conn.execute("PRAGMA table_info(goodbarber_orders)").fetchall()}
    if gb_cols:
        if "stripe_payout_id" not in gb_cols:
            conn.execute(
                "ALTER TABLE goodbarber_orders ADD COLUMN stripe_payout_id INTEGER "
                "REFERENCES stripe_payouts(id)"
            )
        if "bank_transaction_id" not in gb_cols:
            conn.execute(
                "ALTER TABLE goodbarber_orders ADD COLUMN bank_transaction_id INTEGER "
                "REFERENCES bank_transactions(id)"
            )
        if "chain_status" not in gb_cols:
            conn.execute("ALTER TABLE goodbarber_orders ADD COLUMN chain_status TEXT")
        if "chain_note" not in gb_cols:
            conn.execute("ALTER TABLE goodbarber_orders ADD COLUMN chain_note TEXT")

    gm_cols = {row[1] for row in conn.execute("PRAGMA table_info(gls_shipment_monitor)").fetchall()}
    if gm_cols and "hidden" not in gm_cols:
        conn.execute(
            "ALTER TABLE gls_shipment_monitor ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0"
        )
    if gm_cols and "recipient_name" not in gm_cols:
        conn.execute("ALTER TABLE gls_shipment_monitor ADD COLUMN recipient_name TEXT")

    ensure_reconciliation_bookmark_schema(conn)

    from tiktok_shopify_reconcile.pn_notes import repair_pn_note_typo_years
    from tiktok_shopify_reconcile.paypal_import import repair_paypal_descriptions
    from tiktok_shopify_reconcile.tiktok import repair_tiktok_payment_dates

    repair_pn_note_typo_years(conn)
    repair_paypal_descriptions(conn)
    repair_tiktok_payment_dates(conn)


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
