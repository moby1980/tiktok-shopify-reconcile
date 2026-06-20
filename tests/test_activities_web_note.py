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


if __name__ == "__main__":
    unittest.main()
