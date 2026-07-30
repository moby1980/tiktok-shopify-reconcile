"""Test parser località disagiate GLS."""

from pathlib import Path

from tiktok_shopify_reconcile.gls_disagiati import (
    lookup_disagiata,
    normalize_cap,
    parse_disagiati_text,
    import_gls_disagiati_pdf,
)
from tiktok_shopify_reconcile.gls_track import classify_track_text, parse_track_xml
from tiktok_shopify_reconcile.gls_monitor import (
    _compute_alerts,
    _prune_stale_monitor,
    fetch_monitor_page,
    remove_monitor_for_deleted_shipping,
    set_monitor_hidden,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
import sqlite3
import tempfile
import unittest

_SAMPLE = """
1 Abbasanta 9071 OR KS 2 120,12 74
24 Campitello Di Fassa 38031 TN TT 2 100,84 97
131 Santu Lussurgiu 9075 OR KS 2 124,91 78
"""


class TestGlsDisagiati(unittest.TestCase):
    def test_parse_lines(self):
        rows = parse_disagiati_text(_SAMPLE)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["cap"], "09071")
        self.assertEqual(rows[0]["delivery_days"], 2)
        self.assertEqual(rows[1]["comune"], "CAMPITELLO DI FASSA")

    def test_lookup_by_cap(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "t.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO gls_disagiati (comune, cap, province, gls_sede, delivery_days, source_file, imported_at)
                VALUES ('CAMPOBELLO DI FASSA', '38031', 'TN', 'TT', 2, 't.pdf', '2025-01-01')
                """
            )
            conn.commit()
            ok, days = lookup_disagiata(conn, cap="38031", city="X", province="TN")
            conn.close()
            self.assertTrue(ok)
            self.assertEqual(days, 2)

    def test_shipping_cost_alert(self):
        alerts = _compute_alerts(
            track_status="in_transit",
            days_in_transit=2,
            expected_days=3,
            is_disagiata=False,
            shipping_amount=12.0,
            gls_close_status="CHIUSA",
        )
        self.assertIn("costo_sped_anomalo", alerts)

    def test_track_classify(self):
        st, _ = classify_track_text("MERCE IN GIACENZA PRESSO FILIALE")
        self.assertEqual(st, "giacenza")

    def test_parse_track_xml_minimal(self):
        info = parse_track_xml("<Tracking><Stato>CONSEGNATA</Stato></Tracking>", num_spedizione="123")
        self.assertEqual(info.status, "delivered")

    def test_remove_monitor_when_shipping_deleted(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "t.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO gls_shipment_monitor (
                  num_spedizione, shipping_id, order_name, source, track_status, expected_days, synced_at
                ) VALUES ('660466682', 2, '#2534', 'hub', 'in_transit', 3, '2025-01-01')
                """
            )
            conn.commit()
            n = remove_monitor_for_deleted_shipping(conn, shipping_id=2, tracking_number="660466682")
            self.assertEqual(n, 1)
            left = conn.execute("SELECT COUNT(*) FROM gls_shipment_monitor").fetchone()[0]
            self.assertEqual(left, 0)
            conn.close()

    def test_prune_stale_monitor_rows(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "t.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO gls_shipment_monitor (
                  num_spedizione, source, track_status, expected_days, synced_at
                ) VALUES ('111', 'hub', 'in_transit', 3, '2025-01-01'),
                         ('222', 'hub', 'in_transit', 3, '2025-01-01')
                """
            )
            conn.commit()
            removed = _prune_stale_monitor(conn, {"111"})
            self.assertEqual(removed, 1)
            nums = [r[0] for r in conn.execute("SELECT num_spedizione FROM gls_shipment_monitor")]
            self.assertEqual(nums, ["111"])
            conn.close()

    def test_hide_from_monitor_list(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "t.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO gls_shipment_monitor (
                  num_spedizione, source, track_status, expected_days, synced_at
                ) VALUES ('111', 'hub', 'in_transit', 3, '2025-01-01'),
                         ('222', 'hub', 'in_transit', 3, '2025-01-01')
                """
            )
            conn.commit()
            _, total = fetch_monitor_page(conn, filter_kind="active")
            self.assertEqual(total, 2)
            mid = conn.execute(
                "SELECT id FROM gls_shipment_monitor WHERE num_spedizione = '111'"
            ).fetchone()[0]
            set_monitor_hidden(conn, int(mid), hidden=True)
            conn.commit()
            rows, total = fetch_monitor_page(conn, filter_kind="active")
            self.assertEqual(total, 1)
            self.assertEqual(rows[0]["num_spedizione"], "222")
            hidden_rows, hidden_total = fetch_monitor_page(conn, filter_kind="hidden")
            self.assertEqual(hidden_total, 1)
            self.assertEqual(hidden_rows[0]["num_spedizione"], "111")
            conn.close()


if __name__ == "__main__":
    unittest.main()
