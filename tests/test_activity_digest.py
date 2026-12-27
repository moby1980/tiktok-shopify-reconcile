"""Test riepilogo email attività."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from tiktok_shopify_reconcile.activities import (
    STATUS_TERMINATO,
    add_note,
    create_activity,
    set_activity_status,
)
from tiktok_shopify_reconcile.activity_digest import (
    DIGEST_LAST_SENT_KEY,
    SmtpConfig,
    app_kv_get,
    build_digest_messages,
    collect_activity_digest,
    send_activity_digest,
    smtp_config_from_env,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


class TestActivityDigest(unittest.TestCase):
    def _conn(self, td: str) -> sqlite3.Connection:
        conn = sqlite3.connect(Path(td) / "test.db")
        ensure_extended_schema(conn)
        return conn

    def _cfg(self) -> SmtpConfig:
        return SmtpConfig(
            host="smtp.test",
            port=587,
            user="u",
            password="p",
            mail_to="me@test.it",
            mail_from="me@test.it",
            use_tls=True,
            use_ssl=False,
            base_url="http://127.0.0.1:8765",
        )

    def test_collect_overdue_and_reminders(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            overdue_id = create_activity(
                conn, title="Scaduta", priority="alta", due_date="2020-01-01"
            )
            create_activity(conn, title="Futura", priority="media", due_date="2099-01-01")
            done_id = create_activity(
                conn, title="Chiusa scaduta", priority="bassa", due_date="2020-01-01"
            )
            set_activity_status(conn, done_id, STATUS_TERMINATO)
            add_note(
                conn,
                overdue_id,
                "ricordami",
                remind_at="2020-06-01T10:00",
            )
            conn.commit()

            digest = collect_activity_digest(conn, as_of="2026-07-30")
            self.assertEqual(len(digest.overdue), 1)
            self.assertEqual(digest.overdue[0].title, "Scaduta")
            self.assertEqual(len(digest.reminders), 1)
            self.assertIn("ricordami", digest.reminders[0].reminder_message or "")
            conn.close()

    def test_build_messages_include_links(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            aid = create_activity(
                conn, title="Pago fornitore", priority="alta", due_date="2020-02-02"
            )
            conn.commit()
            digest = collect_activity_digest(conn, as_of="2026-07-30")
            subject, text, html = build_digest_messages(
                digest, base_url="http://127.0.0.1:8765"
            )
            self.assertIn("in ritardo", subject)
            self.assertIn("Pago fornitore", text)
            self.assertIn(f"/attivita/{aid}", text)
            self.assertIn(f"/attivita/{aid}", html)
            self.assertIn("Apri board", text)
            conn.close()

    def test_send_once_per_day_unless_force(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            create_activity(conn, title="Late", priority="media", due_date="2020-01-01")
            conn.commit()
            sent: list[str] = []

            def fake_send(cfg, *, subject, text_body, html_body):
                sent.append(subject)

            r1 = send_activity_digest(
                conn, force=True, cfg=self._cfg(), send_fn=fake_send
            )
            conn.commit()
            self.assertTrue(r1.sent)
            self.assertEqual(len(sent), 1)
            self.assertIsNotNone(app_kv_get(conn, DIGEST_LAST_SENT_KEY))

            r2 = send_activity_digest(conn, cfg=self._cfg(), send_fn=fake_send)
            self.assertFalse(r2.sent)
            self.assertIn("già inviato", r2.skipped_reason or "")
            self.assertEqual(len(sent), 1)

            r3 = send_activity_digest(
                conn, force=True, cfg=self._cfg(), send_fn=fake_send
            )
            conn.commit()
            self.assertTrue(r3.sent)
            self.assertEqual(len(sent), 2)
            conn.close()

    def test_dry_run_does_not_mark_sent(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            create_activity(conn, title="Late", priority="media", due_date="2020-01-01")
            conn.commit()
            r = send_activity_digest(conn, dry_run=True, cfg=self._cfg())
            self.assertFalse(r.sent)
            self.assertEqual(r.skipped_reason, "dry-run")
            self.assertTrue(r.dry_run_body)
            self.assertIsNone(app_kv_get(conn, DIGEST_LAST_SENT_KEY))
            conn.close()

    def test_empty_digest_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            conn = self._conn(td)
            r = send_activity_digest(conn, force=True, cfg=self._cfg(), send_fn=MagicMock())
            self.assertFalse(r.sent)
            self.assertIn("Nessuna", r.skipped_reason or "")
            conn.close()

    def test_smtp_config_from_env(self):
        import os

        old = {
            k: os.environ.get(k)
            for k in (
                "SMTP_HOST",
                "SMTP_PORT",
                "ACTIVITIES_DIGEST_TO",
                "SMTP_SSL",
                "SMTP_TLS",
                "TSR_PUBLIC_BASE_URL",
            )
        }
        try:
            os.environ["SMTP_HOST"] = "smtp.example.com"
            os.environ["SMTP_PORT"] = "465"
            os.environ["ACTIVITIES_DIGEST_TO"] = "a@b.it"
            os.environ["SMTP_SSL"] = "true"
            os.environ.pop("SMTP_TLS", None)
            os.environ["TSR_PUBLIC_BASE_URL"] = "https://hub.local/"
            cfg = smtp_config_from_env()
            self.assertTrue(cfg.configured)
            self.assertEqual(cfg.port, 465)
            self.assertTrue(cfg.use_ssl)
            self.assertFalse(cfg.use_tls)
            self.assertEqual(cfg.base_url, "https://hub.local")
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
