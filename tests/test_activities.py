import asyncio
import sqlite3
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from starlette.datastructures import UploadFile

from tiktok_shopify_reconcile.activities import (
    STATUS_IN_CORSO,
    STATUS_NUOVO,
    STATUS_TERMINATO,
    AttachmentUpload,
    add_attachments_to_event,
    add_note,
    add_standalone_attachments,
    board_counts,
    collect_attachment_uploads,
    complete_reminder,
    create_activity,
    delete_activity,
    delete_attachment,
    delete_note,
    list_board_activities,
    list_events,
    set_activity_status,
    split_timeline,
    update_note,
    update_activity_fields,
    get_activity,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


class TestActivities(unittest.TestCase):
    def _conn(self, td: str) -> sqlite3.Connection:
        conn = sqlite3.connect(Path(td) / "test.db")
        ensure_extended_schema(conn)
        return conn

    def test_create_and_status_flow(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            aid = create_activity(conn, title="Verifica reso", priority="alta", due_date="2099-01-15")
            conn.commit()
            self.assertGreater(aid, 0)
            rows = list_board_activities(conn, status=STATUS_NUOVO)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["title"], "Verifica reso")
            self.assertFalse(rows[0]["overdue"])

            set_activity_status(conn, aid, STATUS_IN_CORSO)
            conn.commit()
            act = conn.execute("SELECT status, started_at FROM activities WHERE id = ?", (aid,)).fetchone()
            self.assertEqual(act[0], STATUS_IN_CORSO)
            self.assertTrue(act[1])

            set_activity_status(conn, aid, STATUS_TERMINATO)
            conn.commit()
            act2 = conn.execute("SELECT status, completed_at FROM activities WHERE id = ?", (aid,)).fetchone()
            self.assertEqual(act2[0], STATUS_TERMINATO)
            self.assertTrue(act2[1])

            events = list_events(conn, aid)
            self.assertGreaterEqual(len(events), 3)
            conn.close()

    def test_delete_activity_removes_related_rows_and_files(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            try:
                root = Path(td) / "data"
                root.mkdir()
                aid = create_activity(conn, title="Da cancellare", priority="bassa")
                note_id, _ = add_note(conn, aid, "nota di prova")
                add_attachments_to_event(
                    conn,
                    activity_id=aid,
                    event_id=note_id,
                    storage_root=root,
                    uploads=[
                        AttachmentUpload(
                            original_name="x.txt",
                            mime_type="text/plain",
                            content=b"ciao",
                        )
                    ],
                )
                conn.commit()
                att_dir = root / "activity_attachments" / str(aid)
                self.assertTrue(att_dir.exists())
                self.assertTrue(delete_activity(conn, aid, root))
                conn.commit()
                self.assertIsNone(get_activity(conn, aid))
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM activity_events WHERE activity_id = ?",
                        (aid,),
                    ).fetchone()[0],
                    0,
                )
                self.assertFalse(att_dir.exists())
                self.assertFalse(delete_activity(conn, aid, root))
            finally:
                conn.close()

    def test_activity_description_detail_only_field(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            aid = create_activity(
                conn,
                title="Reso cliente",
                description="Verificare tracking GLS e contattare assistenza.",
            )
            conn.commit()
            act = get_activity(conn, aid)
            self.assertEqual(act["description"], "Verificare tracking GLS e contattare assistenza.")
            update_activity_fields(conn, aid, description="Aggiornato: pacco arrivato in hub.")
            conn.commit()
            act2 = get_activity(conn, aid)
            self.assertEqual(act2["description"], "Aggiornato: pacco arrivato in hub.")
            board = list_board_activities(conn, status=STATUS_NUOVO)
            self.assertEqual(board[0]["title"], "Reso cliente")
            self.assertIn("description", board[0])
            conn.close()

    def test_note_with_reminder(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            aid = create_activity(conn, title="Chiamare corriere")
            conn.commit()
            add_note(conn, aid, "Da richiamare domani", remind_at="2099-06-01 10:00:00")
            conn.commit()
            reminders = conn.execute(
                "SELECT status, remind_at FROM activity_reminders WHERE activity_id = ?",
                (aid,),
            ).fetchall()
            self.assertEqual(len(reminders), 1)
            self.assertEqual(reminders[0][0], "pending")
            rid = conn.execute("SELECT id FROM activity_reminders WHERE activity_id = ?", (aid,)).fetchone()[0]
            self.assertTrue(complete_reminder(conn, rid))
            conn.commit()
            st = conn.execute("SELECT status FROM activity_reminders WHERE id = ?", (rid,)).fetchone()[0]
            self.assertEqual(st, "done")
            conn.close()

    def test_board_counts(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            create_activity(conn, title="A", due_date="2000-01-01")
            create_activity(conn, title="B")
            conn.commit()
            counts = board_counts(conn)
            self.assertEqual(counts[STATUS_NUOVO], 2)
            self.assertEqual(counts["overdue"], 1)
            conn.close()

    def test_split_timeline_descending(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            aid = create_activity(conn, title="Task")
            conn.commit()
            set_activity_status(conn, aid, STATUS_IN_CORSO)
            add_note(conn, aid, "Prima nota")
            set_activity_status(conn, aid, STATUS_NUOVO)
            add_note(conn, aid, "Seconda nota")
            conn.commit()
            events = list_events(conn, aid, descending=True)
            content, workflow = split_timeline(events)
            self.assertEqual(len(content), 2)
            self.assertEqual(content[0]["body"], "Seconda nota")
            self.assertEqual(workflow[0]["event_type"], "status")
            conn.close()

    def test_attachments_on_note(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conn = self._conn(td)
            aid = create_activity(conn, title="Con file")
            conn.commit()
            event_id, _ = add_note(conn, aid, "Vedi allegato", has_attachments=True)
            add_attachments_to_event(
                conn,
                activity_id=aid,
                event_id=event_id,
                storage_root=root,
                uploads=[AttachmentUpload("doc.txt", "text/plain", b"ciao")],
            )
            conn.commit()
            from tiktok_shopify_reconcile.activities import list_attachments_by_activity

            by_event = list_attachments_by_activity(conn, aid)
            self.assertEqual(len(by_event[event_id]), 1)
            self.assertEqual(by_event[event_id][0]["original_name"], "doc.txt")
            conn.close()

    def test_update_note(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            aid = create_activity(conn, title="Edit me")
            conn.commit()
            event_id, _ = add_note(conn, aid, "Testo originale")
            conn.commit()
            update_note(conn, aid, event_id, "Testo aggiornato")
            conn.commit()
            body = conn.execute(
                "SELECT body FROM activity_events WHERE id = ?", (event_id,)
            ).fetchone()[0]
            self.assertEqual(body, "Testo aggiornato")
            with self.assertRaises(ValueError):
                update_note(conn, aid, event_id, "")
            conn.close()

    def test_delete_note(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            aid = create_activity(conn, title="Delete me")
            conn.commit()
            event_id, _ = add_note(conn, aid, "Da eliminare")
            conn.commit()
            delete_note(conn, aid, event_id, Path(td))
            conn.commit()
            row = conn.execute(
                "SELECT 1 FROM activity_events WHERE id = ?", (event_id,)
            ).fetchone()
            self.assertIsNone(row)
            conn.close()

    def test_collect_attachment_uploads(self):
        class MockForm:
            def __init__(self, files):
                self._files = files

            def multi_items(self):
                return [("attachments", f) for f in self._files]

            def getlist(self, key):
                return list(self._files) if key == "attachments" else []

            def get(self, key):
                return self._files[0] if key == "attachments" and self._files else None

        async def run():
            f = UploadFile(file=BytesIO(b"hello"), filename="doc.pdf", headers={"content-type": "application/pdf"})
            form = MockForm([f])
            uploads = await collect_attachment_uploads(form)
            self.assertEqual(len(uploads), 1)
            self.assertEqual(uploads[0].original_name, "doc.pdf")
            self.assertEqual(uploads[0].content, b"hello")

        asyncio.run(run())

    def test_standalone_attachments_and_delete(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conn = self._conn(td)
            aid = create_activity(conn, title="Files")
            conn.commit()
            saved = add_standalone_attachments(
                conn,
                activity_id=aid,
                storage_root=root,
                uploads=[AttachmentUpload("doc.pdf", "application/pdf", b"%PDF")],
            )
            conn.commit()
            self.assertEqual(len(saved), 1)
            att_id = saved[0]["id"]
            path = root / "activity_attachments" / str(aid)
            self.assertTrue(any(path.iterdir()))
            deleted_aid = delete_attachment(conn, att_id, root)
            conn.commit()
            self.assertEqual(deleted_aid, aid)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM activity_attachments").fetchone()[0],
                0,
            )
            conn.close()


if __name__ == "__main__":
    unittest.main()
