import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.database import ensure_shopify_table, ensure_tiktok_stub_tables
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.receipt_archive_import import suggest_regiva_for_bank_row
from tiktok_shopify_reconcile.web.app import (
    _enrich_bank_rows_match_validation,
    _enrich_bank_rows_regiva_suggest,
    _shopify_order_links_for_bank_row,
)


class TestBankTiktokRegivaSuggest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        self.conn = sqlite3.connect(self.db_path)
        ensure_extended_schema(self.conn)
        ensure_shopify_table(self.conn)
        ensure_tiktok_stub_tables(self.conn)
        self.conn.execute("ALTER TABLE tiktok_order_details ADD COLUMN payment_id TEXT")
        self.conn.execute(
            "ALTER TABLE tiktok_order_details ADD COLUMN total_settlement_amount TEXT"
        )
        self.conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, tiktok_order_id, imported_at
            ) VALUES (6676394180949, 'VS-1027', 'VS-1027', 'Test', 'Test',
                      20.8, '2025-05-14', 'tiktok_shop', '576747380583667815', 'x')
            """
        )
        self.conn.execute(
            """
            INSERT INTO tiktok_order_details (
              row_hash, imported_at, tiktok_order_id, payment_id, total_settlement_amount
            ) VALUES ('od1', 'x', '576747380583667815', '3460229986429671950', '24.76')
            """
        )
        self.conn.execute(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              payment_prefix, imported_at
            ) VALUES (2025, 186, 'VS-1027', 6676394180949, 'T', 'x')
            """
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_tiktok_payment_resolves_order_links(self) -> None:
        links = _shopify_order_links_for_bank_row(
            self.db_path,
            reconcile_ref="TT:3460229986429671950",
            shopify_payout_ids=None,
            shopify_order_labels=None,
            tiktok_payment_ids="3460229986429671950",
        )
        self.assertEqual(links, [(6676394180949, "VS-1027")])

    def test_shopify_payout_does_not_set_amount_delta(self) -> None:
        """Delta: solo TikTok; payout SP/SH resta vuoto anche con mismatch importo."""
        from tiktok_shopify_reconcile.database import ensure_shopify_payout_transactions_table

        ensure_shopify_payout_transactions_table(self.conn)
        self.conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, total_sales, imported_at
            ) VALUES (7089554358608, '#2119', '#2119', 60.0, 'x')
            """
        )
        self.conn.execute(
            """
            INSERT INTO shopify_payout_transactions (
              balance_transaction_id, row_hash, imported_at, shopify_payout_id,
              shopify_order_id, order_name, net_amount
            ) VALUES ('tx1', 'h', 'x', '127971885392', '7089554358608', '#2119', 52.53)
            """
        )
        self.conn.commit()
        links = _shopify_order_links_for_bank_row(
            self.db_path,
            reconcile_ref="SP:127971885392",
            shopify_payout_ids="127971885392",
            shopify_order_labels="#2119",
        )
        row: dict[str, object] = {
            "credit": 52.53,
            "reconcile_ref": "SP:127971885392",
            "shopify_payout_ids": "127971885392",
            "shopify_order_labels": "#2119",
            "shopify_order_links": links,
        }
        _enrich_bank_rows_match_validation(self.conn, [row], archive_dir=Path("."))
        self.assertFalse(str(row.get("amount_delta") or "").strip())

    def test_regiva_suggest_survives_tiktok_amount_mismatch(self) -> None:
        links = _shopify_order_links_for_bank_row(
            self.db_path,
            reconcile_ref="TT:3460229986429671950",
            shopify_payout_ids=None,
            shopify_order_labels=None,
            tiktok_payment_ids="3460229986429671950",
        )
        row: dict[str, object] = {
            "credit": 24.76,
            "reconcile_ref": "TT:3460229986429671950",
            "tiktok_payment_ids": "3460229986429671950",
            "shopify_order_labels": None,
            "order_label": None,
            "reg_iva": "",
            "reg_iva_suggested": "",
            "match_warning": "",
            "shopify_order_links": links,
        }
        _enrich_bank_rows_regiva_suggest(self.conn, [row])
        self.assertEqual(row["reg_iva_suggested"], "T186")
        _enrich_bank_rows_match_validation(self.conn, [row], archive_dir=Path("."))
        self.assertEqual(row["reg_iva_suggested"], "T186")
        delta = str(row.get("amount_delta") or "")
        self.assertIn("Importo banca", delta)
        self.assertIn("Δ", delta)
        self.assertFalse(str(row.get("match_warning") or "").strip())

    def test_regiva_suggest_shown_when_reg_iva_wrong(self) -> None:
        links = _shopify_order_links_for_bank_row(
            self.db_path,
            reconcile_ref="TT:3460229986429671950",
            shopify_payout_ids=None,
            shopify_order_labels=None,
            tiktok_payment_ids="3460229986429671950",
        )
        row: dict[str, object] = {
            "credit": 24.76,
            "reconcile_ref": "TT:3460229986429671950",
            "tiktok_payment_ids": "3460229986429671950",
            "shopify_order_labels": None,
            "order_label": None,
            "reg_iva": "300",
            "reg_iva_suggested": "",
            "match_warning": "",
            "shopify_order_links": links,
        }
        _enrich_bank_rows_regiva_suggest(self.conn, [row])
        self.assertEqual(row["reg_iva_suggested"], "T186")

    def test_regiva_suggest_from_tiktok_ref_without_labels(self) -> None:
        suggested = suggest_regiva_for_bank_row(
            self.conn,
            reconcile_ref="TT:3460229986429671950",
            shopify_order_labels=None,
            tiktok_payment_ids="3460229986429671950",
        )
        self.assertEqual(suggested, "T186")

    def test_regiva_suggest_multi_order_payout_ignores_single_order_label(self) -> None:
        from tiktok_shopify_reconcile.database import ensure_shopify_payout_transactions_table

        ensure_shopify_payout_transactions_table(self.conn)
        self.conn.executemany(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, imported_at
            ) VALUES (?, ?, ?, 'x')
            """,
            [
                (7089554358608, "#2119", "#2119"),
                (7092301726032, "#2120", "#2120"),
            ],
        )
        self.conn.executemany(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              payment_prefix, imported_at
            ) VALUES (2025, ?, ?, ?, 'S', 'x')
            """,
            [(226, "#2119", 7089554358608), (227, "#2120", 7092301726032)],
        )
        self.conn.executemany(
            """
            INSERT INTO shopify_payout_transactions (
              balance_transaction_id, row_hash, imported_at, shopify_payout_id,
              shopify_order_id, order_name, net_amount
            ) VALUES (?, 'h', 'x', '127971885392', ?, ?, ?)
            """,
            [
                ("tx1", "7089554358608", "#2119", 52.53),
                ("tx2", "7092301726032", "#2120", 111.49),
            ],
        )
        self.conn.commit()
        links = _shopify_order_links_for_bank_row(
            self.db_path,
            reconcile_ref="SP:127971885392",
            shopify_payout_ids="127971885392",
            shopify_order_labels="#2119",
        )
        row: dict[str, object] = {
            "credit": 164.02,
            "reconcile_ref": "SP:127971885392",
            "shopify_payout_ids": "127971885392",
            "shopify_order_labels": "#2119",
            "order_label": "#2119",
            "reg_iva": "",
            "reg_iva_suggested": "",
            "shopify_order_links": links,
        }
        _enrich_bank_rows_regiva_suggest(self.conn, [row])
        self.assertEqual(row["reg_iva_suggested"], "S226|S227")
        self.assertEqual(row["shopify_order_labels"], "#2119|#2120")

    def test_regiva_suggest_sp_payout_without_order_labels(self) -> None:
        from tiktok_shopify_reconcile.database import ensure_shopify_payout_transactions_table

        ensure_shopify_payout_transactions_table(self.conn)
        self.conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, imported_at
            ) VALUES (7089554358608, '#2119', '#2119', 'x')
            """
        )
        self.conn.execute(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              payment_prefix, imported_at
            ) VALUES (2025, 226, '#2119', 7089554358608, 'S', 'x')
            """
        )
        self.conn.execute(
            """
            INSERT INTO shopify_payout_transactions (
              balance_transaction_id, row_hash, imported_at, shopify_payout_id,
              shopify_order_id, order_name, net_amount
            ) VALUES ('tx1', 'h', 'x', '127971885392', '7089554358608', '#2119', 52.53)
            """
        )
        self.conn.commit()
        suggested = suggest_regiva_for_bank_row(
            self.conn,
            reconcile_ref="SP:127971885392",
            shopify_order_labels=None,
            shopify_payout_ids="127971885392",
        )
        self.assertEqual(suggested, "S226")

    def test_regiva_suggest_2026_bank_row_with_2025_order_index(self) -> None:
        """Incasso 2026 collegato a ordine 2025: REGIVA dall'indice anno 2025."""
        from tiktok_shopify_reconcile.database import ensure_shopify_payout_transactions_table

        ensure_shopify_payout_transactions_table(self.conn)
        self.conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, order_date, imported_at
            ) VALUES (7760497017168, '#2259', '#2259', '2025-12-24', 'x')
            """
        )
        self.conn.execute(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              payment_prefix, imported_at
            ) VALUES (2025, 393, '#2259', 7760497017168, 'S', 'x')
            """
        )
        self.conn.execute(
            """
            INSERT INTO shopify_payout_transactions (
              balance_transaction_id, row_hash, imported_at, shopify_payout_id,
              shopify_order_id, order_name, net_amount
            ) VALUES ('tx2259', 'h', 'x', '135469138256', '7760497017168', '#2259', 50.0)
            """
        )
        self.conn.execute(
            """
            INSERT INTO bank_transactions (
              row_hash, booking_date, credit, reconcile_ref, shopify_payout_ids, imported_at
            ) VALUES ('bh2259', '2026-01-06', 50.0, 'SP:135469138256', '135469138256', 'x')
            """
        )
        self.conn.commit()
        suggested = suggest_regiva_for_bank_row(
            self.conn,
            reconcile_ref="SP:135469138256",
            shopify_order_labels=None,
            shopify_payout_ids="135469138256",
        )
        self.assertEqual(suggested, "S393")
        row: dict[str, object] = {
            "credit": 50.0,
            "reconcile_ref": "SP:135469138256",
            "shopify_payout_ids": "135469138256",
            "shopify_order_labels": None,
            "order_label": None,
            "reg_iva": "",
            "reg_iva_suggested": "",
            "shopify_order_links": _shopify_order_links_for_bank_row(
                self.db_path,
                reconcile_ref="SP:135469138256",
                shopify_payout_ids="135469138256",
                shopify_order_labels=None,
            ),
        }
        _enrich_bank_rows_regiva_suggest(self.conn, [row])
        self.assertEqual(row["reg_iva_suggested"], "S393")

    def test_regiva_suggest_from_receipts_when_index_missing(self) -> None:
        """Fallback su ``receipts`` (2025) anche con incasso banca 2026."""
        self.conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, order_date, imported_at
            ) VALUES (7784353005904, '#2267', '#2267', '2025-12-31', 'x')
            """
        )
        self.conn.execute(
            """
            INSERT INTO receipts (
              shopify_order_id, order_name, regiva_year, regiva_number, created_at
            ) VALUES (7784353005904, '#2267', 2025, 469, 'x')
            """
        )
        self.conn.commit()
        suggested = suggest_regiva_for_bank_row(
            self.conn,
            reconcile_ref="SH:7784353005904",
            shopify_order_labels="#2267",
        )
        self.assertEqual(suggested, "469")
        idx = self.conn.execute(
            "SELECT regiva_year, regiva_number FROM receipt_regiva_index "
            "WHERE shopify_order_id = 7784353005904"
        ).fetchone()
        self.assertIsNotNone(idx)
        self.assertEqual(idx, (2025, 469))


if __name__ == "__main__":
    unittest.main()
