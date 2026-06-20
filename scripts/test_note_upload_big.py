"""Verifica upload file > 1 MB (limite Starlette default)."""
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
        VALUES ('big', 'nuovo', 'media', 'now', 'now')
        """
    )
    conn.commit()
    aid = conn.execute("SELECT id FROM activities").fetchone()[0]
    conn.close()

    os.environ["TSR_DB"] = str(db)
    big = b"x" * (2 * 1024 * 1024)
    client = TestClient(app)
    r = client.post(
        f"/attivita/{aid}/note",
        data={"body": "file grande", "remind_at": ""},
        files=[("attachments", ("big.bin", BytesIO(big), "application/octet-stream"))],
        follow_redirects=False,
    )
    print("status", r.status_code)
    print("location", r.headers.get("location"))
    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT size_bytes FROM activity_attachments WHERE activity_id = ?", (aid,)
    ).fetchone()
    conn.close()
    print("saved size", row[0] if row else None)


if __name__ == "__main__":
    main()
