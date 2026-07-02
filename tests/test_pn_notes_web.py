import sqlite3
import tempfile
import unittest
from pathlib import Path

from starlette.requests import Request

from tiktok_shopify_reconcile.pn_notes import (
    create_pn_note,
    list_pn_notes,
    pn_note_ids_by_reg,
    update_pn_note,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.web.app import (
    _bulk_save_redirect_url,
    _pn_notes_dates,
    _redirect_after_form_save,
)
from tiktok_shopify_reconcile.work_year import WORK_YEAR_COOKIE_NAME


def _request(
    query: str = "",
    *,
    cookies: dict[str, str] | None = None,
) -> Request:
    headers: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1")]
    for name, val in (cookies or {}).items():
        headers.append((b"cookie", f"{name}={val}".encode()))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/note-pn",
        "query_string": query.encode(),
        "headers": headers,
        "server": ("127.0.0.1", 8765),
        "client": ("127.0.0.1", 1),
        "scheme": "http",
        "root_path": "",
    }
    return Request(scope)


class TestPnNotesDates(unittest.TestCase):
    def test_apply_filter_respects_note_year_over_work_year_cookie(self):
        req = _request(
            "apply_filter=1&from_date=2025-01-01&to_date=2025-12-31&status=all",
            cookies={WORK_YEAR_COOKIE_NAME: "2026"},
        )
        fd, td, custom = _pn_notes_dates(req)
        self.assertEqual(fd, "2025-01-01")
        self.assertEqual(td, "2025-12-31")
        self.assertTrue(custom)

    def test_without_apply_filter_uses_work_year(self):
        req = _request("", cookies={WORK_YEAR_COOKIE_NAME: "2026"})
        fd, td, _custom = _pn_notes_dates(req)
        self.assertEqual(fd, "2026-01-01")
        self.assertEqual(td, "2026-12-31")


class TestPnNotesCreateVisibility(unittest.TestCase):
    def test_note_visible_after_create_year_differs_from_filter(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            create_pn_note(
                conn,
                note_date="2025-05-10",
                notes="F24 maggio",
            )
            conn.commit()
            rows = list_pn_notes(
                conn,
                from_date="2025-01-01",
                to_date="2025-12-31",
                resolved="all",
            )
            conn.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["notes"], "F24 maggio")


class TestPnNoteIdsByReg(unittest.TestCase):
    def test_prefers_unresolved_and_newest_date(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            old_id = create_pn_note(
                conn,
                note_date="2025-01-10",
                reg_pn="PN-100",
                notes="vecchia",
            )
            new_id = create_pn_note(
                conn,
                note_date="2025-06-01",
                reg_pn="PN-100",
                notes="recente",
            )
            update_pn_note(conn, old_id, resolved=True)
            conn.commit()
            mapping = pn_note_ids_by_reg(conn, ["PN-100", "  PN-100  ", ""])
            conn.close()
            self.assertEqual(mapping["PN-100"], new_id)


class TestPnNoteTypoYear(unittest.TestCase):
    def test_create_normalizes_two_digit_century_year(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            note_id = create_pn_note(
                conn,
                note_date="0025-04-28",
                reg_pn="220",
                notes="Mailchimp",
            )
            conn.commit()
            row = conn.execute(
                "SELECT note_date FROM pn_notes WHERE id = ?", (note_id,)
            ).fetchone()
            conn.close()
            self.assertEqual(row[0], "2025-04-28")

    def test_repair_fixes_existing_typo_year(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO pn_notes (
                  note_date, reg_pn, notes, resolved, created_at, updated_at
                ) VALUES ('0025-04-28', '220', 'test', 0, 'x', 'x')
                """
            )
            conn.commit()
            from tiktok_shopify_reconcile.pn_notes import repair_pn_note_typo_years

            n = repair_pn_note_typo_years(conn)
            conn.commit()
            row = conn.execute(
                "SELECT note_date FROM pn_notes WHERE reg_pn = '220'"
            ).fetchone()
            conn.close()
            self.assertEqual(n, 1)
            self.assertEqual(row[0], "2025-04-28")


class TestBulkSaveRedirect(unittest.TestCase):
    def test_accepts_internal_routes_beyond_browse(self):
        req = _request("")
        form = {"next_url": "/note-pn?status=open"}
        out = _bulk_save_redirect_url(req, form, "/browse/bank_transactions")
        self.assertEqual(out, "/note-pn?status=open")

    def test_accepts_attivita_and_shipping(self):
        req = _request("")
        self.assertEqual(
            _bulk_save_redirect_url(req, {"next_url": "/attivita"}, "/"),
            "/attivita",
        )
        self.assertEqual(
            _bulk_save_redirect_url(req, {"next_url": "/shipping"}, "/"),
            "/shipping",
        )

    def test_rejects_external_host(self):
        req = _request("")
        form = {"next_url": "https://evil.example/phish"}
        out = _bulk_save_redirect_url(req, form, "/note-pn")
        self.assertEqual(out, "/note-pn")

    def test_redirect_after_form_save_appends_flash(self):
        req = _request("")
        form = {"next_url": "/attivita"}
        out = _redirect_after_form_save(req, form, "/note-pn", ok="Salvato.")
        self.assertEqual(out, "/attivita?ok=Salvato.")


class TestPnNotesBulkUpdate(unittest.TestCase):
    def test_update_bulk_from_form_fields(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            note_id = create_pn_note(
                conn,
                note_date="2025-05-10",
                reg_pn="100",
                notes="prima",
            )
            conn.commit()
            update_pn_note(
                conn,
                note_id,
                reg_pn="200",
                notes="dopo",
                resolved=True,
            )
            conn.commit()
            row = conn.execute(
                "SELECT reg_pn, notes, resolved FROM pn_notes WHERE id = ?",
                (note_id,),
            ).fetchone()
            conn.close()
            self.assertEqual(row[0], "200")
            self.assertEqual(row[1], "dopo")
            self.assertEqual(row[2], 1)


if __name__ == "__main__":
    unittest.main()
