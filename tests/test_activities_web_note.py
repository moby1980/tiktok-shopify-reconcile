import sqlite3
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient

from tiktok_shopify_reconcile.activities import create_activity
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.web.app import app


class TestActivitiesWebNote(unittest.TestCase):
    def test_note_with_attachment_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            aid = create_activity(conn, title="Upload test")
            conn.commit()
            conn.close()

            import os

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            resp = client.post(
                f"/attivita/{aid}/note",
                data={"body": "", "remind_at": ""},
                files=[("attachments", ("report.txt", BytesIO(b"hello file"), "text/plain"))],
            )
            self.assertEqual(resp.status_code, 303, resp.text)
            self.assertIn("allegat", resp.headers["location"].lower())

            conn = sqlite3.connect(db)
            notes = conn.execute(
                "SELECT COUNT(*) FROM activity_events WHERE activity_id = ? AND event_type = 'note'",
                (aid,),
            ).fetchone()[0]
            atts = conn.execute(
                "SELECT COUNT(*) FROM activity_attachments WHERE activity_id = ?",
                (aid,),
            ).fetchone()[0]
            conn.close()
            self.assertEqual(notes, 1)
            self.assertEqual(atts, 1)

    def test_delete_activity_from_board(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "test.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            aid = create_activity(conn, title="Vecchia attività")
            conn.commit()
            conn.close()

            import os

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            page = client.get("/attivita")
            self.assertEqual(page.status_code, 200)
            self.assertIn("Elimina", page.text)
            resp = client.post(
                f"/attivita/{aid}/delete",
                data={"next_url": "/attivita"},
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 303)
            self.assertIn("Attivit", resp.headers.get("location", ""))
            conn = sqlite3.connect(db)
            try:
                self.assertIsNone(
                    conn.execute(
                        "SELECT 1 FROM activities WHERE id = ?", (aid,)
                    ).fetchone()
                )
            finally:
                conn.close()
            board = client.get("/attivita")
            self.assertEqual(board.status_code, 200)
            self.assertNotIn("Vecchia attività", board.text)


if __name__ == "__main__":
    unittest.main()
