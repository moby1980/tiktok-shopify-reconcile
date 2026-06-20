import sqlite3
from pathlib import Path

db = Path("data/reconcile.db")
conn = sqlite3.connect(db)
conn.row_factory = sqlite3.Row
try:
    conn.execute("SELECT 1 FROM activity_attachments LIMIT 1")
    print("table activity_attachments: OK")
except Exception as e:
    print("table activity_attachments:", e)

notes = conn.execute(
    """
    SELECT e.id, e.activity_id, e.body, e.created_at,
           (SELECT COUNT(*) FROM activity_attachments a WHERE a.event_id = e.id) AS att_count
    FROM activity_events e
    WHERE e.event_type = 'note'
    ORDER BY e.id DESC
    LIMIT 10
    """
).fetchall()
print(f"note recenti: {len(notes)}")
for n in notes:
    print(dict(n))

atts = conn.execute(
    "SELECT id, activity_id, event_id, original_name, size_bytes, stored_name FROM activity_attachments ORDER BY id DESC LIMIT 10"
).fetchall()
print(f"allegati: {len(atts)}")
for a in atts:
    print(dict(a))
    p = Path("data/activity_attachments") / str(a["activity_id"]) / a["stored_name"]
    print("  file exists:", p.is_file(), p)

conn.close()
