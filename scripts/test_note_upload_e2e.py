"""Test end-to-end upload nota con allegato."""
from __future__ import annotations

import os
import sqlite3
import tempfile
from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.web.app import app


def main() -> None:
    td = tempfile.mkdtemp()
    db = Path(td) / "t.db"
    conn = sqlite3.connect(db)
    ensure_extended_schema(conn)
    conn.execute(
        """
        INSERT INTO activities (title, status, priority, created_at, updated_at)
        VALUES ('t', 'nuovo', 'media', 'now', 'now')
        """
    )
    conn.commit()
    aid = conn.execute("SELECT id FROM activities").fetchone()[0]
    conn.close()

    os.environ["TSR_DB"] = str(db)
    client = TestClient(app)
    files = [("attachments", ("test.pdf", BytesIO(b"%PDF-1.4"), "application/pdf"))]
    r = client.post(
        f"/attivita/{aid}/note",
        data={"body": "con file", "remind_at": ""},
        files=files,
        follow_redirects=False,
    )
    print("status", r.status_code)
    print("location", r.headers.get("location"))

    conn = sqlite3.connect(db)
    atts = conn.execute("SELECT original_name, size_bytes FROM activity_attachments").fetchall()
    notes = conn.execute(
        "SELECT body FROM activity_events WHERE event_type='note'"
    ).fetchall()
    print("notes", notes)
    print("atts", atts)
    conn.close()


if __name__ == "__main__":
    main()
