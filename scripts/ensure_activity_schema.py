"""Applica schema attività/allegati su reconcile.db."""
import sqlite3
from pathlib import Path

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

db = Path("data/reconcile.db")
conn = sqlite3.connect(db)
ensure_extended_schema(conn)
conn.commit()
conn.close()
print(f"Schema attività aggiornato su {db}")
