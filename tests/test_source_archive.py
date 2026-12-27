import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.source_archive import (
    archive_bytes,
    list_source_files,
    missing_bank_source_files,
    resolve_archive_file,
    safe_filename,
)


class TestSourceArchive(unittest.TestCase):
    def test_safe_filename_strips_paths(self) -> None:
        self.assertEqual(safe_filename(r"..\estratto.pdf"), "estratto.pdf")
        self.assertEqual(safe_filename("a/b.csv"), "b.csv")

    def test_archive_and_list_by_kind(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data = Path(td)
            bank = archive_bytes(data, "bank", "doc_conti_EC_EURO.pdf", b"%PDF-bank")
            archive_bytes(data, "bank", "Paypal2025.PDF", b"%PDF-pp")
            archive_bytes(data, "credit_card", "ListaMovimentiCarta2025.xlsx", b"xlsx")
            (data / "estratti_ba").mkdir(exist_ok=True)
            (data / "estratti_ba" / "ListaMovimentiCarta.pdf").write_bytes(b"%PDF-cc")
            (data / "estratti_ba" / "Paypal2025.PDF").write_bytes(b"%PDF-pp")

            bank_files = [f["name"] for f in list_source_files(data, "bank")]
            self.assertEqual(bank_files, ["doc_conti_EC_EURO.pdf"])
            self.assertTrue(bank.is_file())

            paypal_files = [f["name"] for f in list_source_files(data, "paypal")]
            self.assertIn("Paypal2025.PDF", paypal_files)

            cc_files = [f["name"] for f in list_source_files(data, "credit_card")]
            self.assertIn("ListaMovimentiCarta2025.xlsx", cc_files)
            self.assertIn("ListaMovimentiCarta.pdf", cc_files)

    def test_resolve_rejects_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data = Path(td)
            archive_bytes(data, "bank", "ok.pdf", b"%PDF")
            self.assertIsNotNone(resolve_archive_file(data, "estratti_ba/ok.pdf"))
            self.assertIsNone(resolve_archive_file(data, "../ok.pdf"))
            self.assertIsNone(resolve_archive_file(data, "estratti_ba/../../ok.pdf"))
            (data / "reconcile.db").write_bytes(b"db")
            self.assertIsNone(resolve_archive_file(data, "reconcile.db"))

    def test_missing_bank_source_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "t.db"
            kept = Path(td) / "kept.pdf"
            kept.write_bytes(b"%PDF")
            conn = sqlite3.connect(db)
            try:
                ensure_extended_schema(conn)
                conn.execute(
                    """
                    INSERT INTO bank_transactions (
                      row_hash, statement_period, booking_date, description,
                      debit, credit, source_pdf, imported_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    ("h1", "2025-01", "2025-01-02", "A", 1, None, str(kept), "now"),
                )
                conn.execute(
                    """
                    INSERT INTO bank_transactions (
                      row_hash, statement_period, booking_date, description,
                      debit, credit, source_pdf, imported_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "h2",
                        "2026-01",
                        "2026-01-02",
                        "B",
                        1,
                        None,
                        str(Path(td) / "gone" / "bank.pdf"),
                        "now",
                    ),
                )
                conn.commit()
            finally:
                conn.close()
            missing = missing_bank_source_files(db)
            self.assertEqual(len(missing), 1)
            self.assertEqual(missing[0]["period"], "2026-01")
            self.assertEqual(missing[0]["movements"], 1)


if __name__ == "__main__":
    unittest.main()
