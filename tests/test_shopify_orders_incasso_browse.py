"""Browse ordini Shopify: colonna Incasso, filtro e contatore senza incasso."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.shopify_order_incasso import (
    is_shopify_order_relevant_for_incasso,
    is_shopify_zero_virtual_no_shipping,
)
from tiktok_shopify_reconcile.web.app import app, _fetch_shopify_orders_browse


class TestShopifyOrderIncassoLogic(unittest.TestCase):
    def test_zero_virtual_detection(self) -> None:
        self.assertTrue(
            is_shopify_zero_virtual_no_shipping(
                total_sales=0.0,
                shipping_amount=None,
                shipping_method=None,
            )
        )
        self.assertFalse(
            is_shopify_zero_virtual_no_shipping(
                total_sales=10.0,
                shipping_amount=None,
                shipping_method=None,
            )
        )
        self.assertFalse(
            is_shopify_zero_virtual_no_shipping(
                total_sales=0.0,
                shipping_amount=5.0,
                shipping_method="Corriere",
            )
        )

    def test_relevant_for_incasso_excludes_zero_and_cancelled(self) -> None:
        self.assertFalse(
            is_shopify_order_relevant_for_incasso(
                {"financial_status": "paid", "total_sales": 0.0},
            )
        )
        self.assertFalse(
            is_shopify_order_relevant_for_incasso(
                {"financial_status": "cancelled", "total_sales": 50.0},
            )
        )
        self.assertTrue(
            is_shopify_order_relevant_for_incasso(
                {"financial_status": "paid", "total_sales": 50.0},
            )
        )

    def test_sh_bank_and_paypal_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                ensure_shopify_table(conn)
                conn.execute(
                    """
                    INSERT INTO shopify_orders (
                        shopify_order_id, order_name, order_label, order_date,
                        total_sales, financial_status, paid_at, payment_method, imported_at
                    ) VALUES
                    (100, '#100', '#100', '2026-06-01', 50.0, 'paid', '2026-06-01', 'manual', 'x'),
                    (200, '#200', '#200', '2026-06-02', 30.0, 'paid', '2026-06-02', 'PayPal', 'x')
                    """
                )
                conn.execute(
                    """
                    INSERT INTO bank_transactions (
                        row_hash, booking_date, credit, reconcile_ref, imported_at
                    ) VALUES ('bh-sh', '2026-06-05', 50.0, 'SH:100', 'x')
                    """
                )
                conn.execute(
                    """
                    INSERT INTO reconciliation_matches (
                        shopify_order_id, paypal_transaction_id, updated_at
                    ) VALUES (200, 999, datetime('now'))
                    """
                )
                conn.commit()
            finally:
                conn.close()

            cols, rows, has_next, count = _fetch_shopify_orders_browse(
                db,
                limit=50,
                offset=0,
                from_date=None,
                to_date=None,
                order_search=None,
                total_min=None,
                total_max=None,
                omit_columns=frozenset(),
            )
            self.assertIn("Incasso", cols)
            self.assertFalse(has_next)
            by_oid = {int(r[0]): r for r in rows}
            self.assertEqual(by_oid[100][5]["kind"], "sh_bank")
            self.assertIn("Banca", by_oid[100][5]["label"])
            self.assertTrue(by_oid[100][5]["has_full_trace"])
            self.assertFalse(by_oid[100][6])
            self.assertEqual(by_oid[200][5]["label"], "PayPal")
            self.assertFalse(by_oid[200][6])
            self.assertEqual(count, 0)

    def test_bonifico_reg_iva_on_order_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                ensure_shopify_table(conn)
                conn.execute(
                    """
                    INSERT INTO shopify_orders (
                        shopify_order_id, order_name, order_label, order_date,
                        total_sales, financial_status, paid_at,
                        payment_method, reg_iva, imported_at
                    ) VALUES (
                        801, '#801', '#801', '2026-07-01', 42.0,
                        'paid', '2026-07-01', 'manual', '1923', 'x'
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

            _cols, rows, _hn, count = _fetch_shopify_orders_browse(
                db,
                limit=50,
                offset=0,
                from_date=None,
                to_date=None,
                order_search=None,
                total_min=None,
                total_max=None,
                omit_columns=frozenset(),
            )
            self.assertEqual(count, 0)
            incasso = rows[0][5]
            self.assertEqual(incasso["kind"], "bonifico_confirmed")
            self.assertEqual(incasso["label"], "Confermato")
            self.assertFalse(rows[0][6])

    def test_non_bonifico_without_trace_not_senza_incasso(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                ensure_shopify_table(conn)
                conn.execute(
                    """
                    INSERT INTO shopify_orders (
                        shopify_order_id, order_name, order_label, order_date,
                        total_sales, financial_status, paid_at,
                        payment_method, imported_at
                    ) VALUES (
                        802, '#802', '#802', '2026-07-02', 55.0,
                        'paid', '2026-07-02', 'shopify_payments', 'x'
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

            _cols, rows, _hn, count = _fetch_shopify_orders_browse(
                db,
                limit=50,
                offset=0,
                from_date=None,
                to_date=None,
                order_search=None,
                total_min=None,
                total_max=None,
                omit_columns=frozenset(),
            )
            self.assertEqual(count, 0)
            self.assertFalse(rows[0][6])
            self.assertEqual(rows[0][5]["kind"], "none")

            _cols2, filtered, _hn2, filtered_count = _fetch_shopify_orders_browse(
                db,
                limit=50,
                offset=0,
                from_date=None,
                to_date=None,
                order_search=None,
                total_min=None,
                total_max=None,
                omit_columns=frozenset(),
                filter_senza_incasso=True,
            )
            self.assertEqual(filtered_count, 0)
            self.assertEqual(len(filtered), 0)

    def test_bonifico_hint_still_senza_incasso(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                ensure_shopify_table(conn)
                conn.execute(
                    """
                    INSERT INTO shopify_orders (
                        shopify_order_id, order_name, order_label, order_date,
                        total_sales, financial_status, paid_at,
                        payment_method, customer_name, imported_at
                    ) VALUES (
                        7016959148368, '#2097', '#2097', '2025-05-12', 39.9,
                        'paid', '2025-05-12', 'manual', 'Claudia Cuzzi', 'x'
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO bank_transactions (
                        row_hash, booking_date, credit, description, imported_at
                    ) VALUES (
                        'bh-bon', '2025-05-14', 39.9,
                        'BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI', 'x'
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

            _cols, rows, _has_next, count = _fetch_shopify_orders_browse(
                db,
                limit=50,
                offset=0,
                from_date="2025-01-01",
                to_date="2025-12-31",
                order_search=None,
                total_min=None,
                total_max=None,
                omit_columns=frozenset(),
            )
            self.assertEqual(count, 1)
            incasso = rows[0][5]
            self.assertEqual(incasso["kind"], "bonifico_hint")
            self.assertEqual(incasso["label"], "~ bonifico?")
            self.assertFalse(incasso["has_full_trace"])
            self.assertTrue(rows[0][6])

            _cols2, filtered, _hn, filtered_count = _fetch_shopify_orders_browse(
                db,
                limit=50,
                offset=0,
                from_date="2025-01-01",
                to_date="2025-12-31",
                order_search=None,
                total_min=None,
                total_max=None,
                omit_columns=frozenset(),
                filter_senza_incasso=True,
            )
            self.assertEqual(filtered_count, 1)
            self.assertEqual(len(filtered), 1)

    def test_zero_orders_hidden_by_default_and_excluded_from_senza_incasso(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                ensure_shopify_table(conn)
                conn.execute(
                    """
                    INSERT INTO shopify_orders (
                        shopify_order_id, order_name, order_label, order_date,
                        total_sales, financial_status, paid_at, payment_method,
                        shipping_amount, shipping_method, imported_at
                    ) VALUES
                    (400, '#400', '#400', '2026-04-01', 0.0, 'paid', '2026-04-01',
                     'manual', NULL, NULL, 'x'),
                    (401, '#401', '#401', '2026-04-02', 25.0, 'paid', '2026-04-02',
                     'Bank Deposit', NULL, NULL, 'x')
                    """
                )
                conn.commit()
            finally:
                conn.close()

            _cols, rows_default, _hn, count_default = _fetch_shopify_orders_browse(
                db,
                limit=50,
                offset=0,
                from_date=None,
                to_date=None,
                order_search=None,
                total_min=None,
                total_max=None,
                omit_columns=frozenset(),
            )
            self.assertEqual(len(rows_default), 1)
            self.assertEqual(int(rows_default[0][0]), 401)
            self.assertEqual(count_default, 1)
            self.assertTrue(rows_default[0][6])

            _cols2, rows_all, _hn2, count_all = _fetch_shopify_orders_browse(
                db,
                limit=50,
                offset=0,
                from_date=None,
                to_date=None,
                order_search=None,
                total_min=None,
                total_max=None,
                omit_columns=frozenset(),
                include_zero_total=True,
            )
            self.assertEqual(len(rows_all), 2)
            self.assertEqual(count_all, 1)
            by_oid = {int(r[0]): r for r in rows_all}
            self.assertFalse(by_oid[400][6])
            self.assertTrue(by_oid[401][6])

            _cols3, filtered, _hn3, filtered_count = _fetch_shopify_orders_browse(
                db,
                limit=50,
                offset=0,
                from_date=None,
                to_date=None,
                order_search=None,
                total_min=None,
                total_max=None,
                omit_columns=frozenset(),
                filter_senza_incasso=True,
            )
            self.assertEqual(filtered_count, 1)
            self.assertEqual(len(filtered), 1)
            self.assertEqual(int(filtered[0][0]), 401)

    def test_cancelled_visible_but_not_in_senza_incasso(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                ensure_shopify_table(conn)
                conn.execute(
                    """
                    INSERT INTO shopify_orders (
                        shopify_order_id, order_name, order_label, order_date,
                        total_sales, financial_status, paid_at, payment_method, imported_at
                    ) VALUES (
                        500, '#500', '#500', '2026-05-01', 45.0,
                        'cancelled', NULL, 'manual', 'x'
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

            _cols, rows, _hn, count = _fetch_shopify_orders_browse(
                db,
                limit=50,
                offset=0,
                from_date=None,
                to_date=None,
                order_search=None,
                total_min=None,
                total_max=None,
                omit_columns=frozenset(),
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(int(rows[0][0]), 500)
            self.assertFalse(rows[0][6])
            self.assertEqual(count, 0)

            _cols2, filtered, _hn2, filtered_count = _fetch_shopify_orders_browse(
                db,
                limit=50,
                offset=0,
                from_date=None,
                to_date=None,
                order_search=None,
                total_min=None,
                total_max=None,
                omit_columns=frozenset(),
                filter_senza_incasso=True,
            )
            self.assertEqual(filtered_count, 0)
            self.assertEqual(len(filtered), 0)


class TestShopifyOrdersIncassoBrowseUI(unittest.TestCase):
    def test_browse_shows_incasso_column_and_counter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                ensure_shopify_table(conn)
                conn.execute(
                    """
                    INSERT INTO shopify_orders (
                        shopify_order_id, order_name, order_label, order_date,
                        total_sales, financial_status, paid_at, payment_method, imported_at
                    ) VALUES (
                        300, '#300', '#300', '2026-03-01', 20.0,
                        'paid', '2026-03-01', 'Bank Deposit', 'x'
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            resp = client.get("/browse/shopify_orders?page=1&page_size=50")
            self.assertEqual(resp.status_code, 200, resp.text[:500])
            self.assertIn("Incasso", resp.text)
            self.assertIn("Solo senza incasso", resp.text)
            self.assertIn("shopify-no-incasso", resp.text)
            self.assertIn("ordini bonifico senza incasso banca", resp.text)
            self.assertIn("~ bonifico?", resp.text)

            resp_filter = client.get(
                "/browse/shopify_orders?page=1&page_size=50&senza_incasso=1"
            )
            self.assertEqual(resp_filter.status_code, 200)
            self.assertIn("#300", resp_filter.text)

    def test_zero_banner_and_vedi_tutti(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reconcile.db"
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                ensure_shopify_table(conn)
                conn.execute(
                    """
                    INSERT INTO shopify_orders (
                        shopify_order_id, order_name, order_label, order_date,
                        total_sales, financial_status, paid_at, payment_method, imported_at
                    ) VALUES (
                        600, '#600', '#600', '2026-06-01', 0.0,
                        'paid', '2026-06-01', 'manual', 'x'
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            resp = client.get("/browse/shopify_orders?page=1&page_size=50")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("Ordini a zero esclusi", resp.text)
            self.assertIn("Vedi tutti", resp.text)
            self.assertNotIn("#600", resp.text)

            resp_all = client.get(
                "/browse/shopify_orders?page=1&page_size=50&vedi_tutti=1"
            )
            self.assertEqual(resp_all.status_code, 200)
            self.assertIn("Mostra solo rilevanti", resp_all.text)
            self.assertIn("#600", resp_all.text)

            resp_include = client.get(
                "/browse/shopify_orders?page=1&page_size=50&include_zero=1"
            )
            self.assertEqual(resp_include.status_code, 200)
            self.assertIn("#600", resp_include.text)


if __name__ == "__main__":
    unittest.main()
