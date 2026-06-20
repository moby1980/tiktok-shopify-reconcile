"""Test upload su reconcile.db reale (activity 1)."""
from __future__ import annotations

import os
import sqlite3
from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient

from tiktok_shopify_reconcile.web.app import app

db = Path("data/reconcile.db")
os.environ["TSR_DB"] = str(db)
client = TestClient(app)

before = sqlite3.connect(db).execute("SELECT COUNT(*) FROM activity_attachments").fetchone()[0]
files = [("attachments", ("borderaux.pdf", BytesIO(b"%PDF-test-data"), "application/pdf"))]
r = client.post(
    "/attivita/1/note",
    data={"body": "nota test allegato e2e", "remind_at": ""},
    files=files,
    follow_redirects=False,
)
print("status", r.status_code)
print("location", r.headers.get("location"))
after = sqlite3.connect(db).execute("SELECT COUNT(*) FROM activity_attachments").fetchone()[0]
rows = sqlite3.connect(db).execute(
    "SELECT id, event_id, original_name FROM activity_attachments ORDER BY id DESC LIMIT 3"
).fetchall()
print("attachments before/after", before, after)
print("rows", rows)
