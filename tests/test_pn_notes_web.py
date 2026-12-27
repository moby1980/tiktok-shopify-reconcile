import sqlite3
import tempfile
import unittest
from pathlib import Path

from starlette.requests import Request

from tiktok_shopify_reconcile.pn_notes import (
    STATEMENT_BANK,
    STATEMENT_CARD,
    STATEMENT_PAYPAL,
    create_pn_note,
    create_pn_note_from_bank,
    ensure_pn_note_for_anomaly_reg,
    ensure_pn_note_for_anomaly_statement_reg,
    list_pn_notes,
    pn_note_ids_by_reg,
    search_statement_rows_by_reg,
    statement_context_for_pn_note,
    sync_pn_note_reg_from_statement_reg,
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


class TestNextRegPnYearly(unittest.TestCase):
    def test_auto_assigns_and_restarts_each_year(self):
        from tiktok_shopify_reconcile.pn_notes import next_reg_pn_number

        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            self.assertEqual(next_reg_pn_number(conn, 2026), 1)
            id1 = create_pn_note(conn, note_date="2026-03-01", notes="a")
            id2 = create_pn_note(conn, note_date="2026-04-01", notes="b")
            r1 = conn.execute(
                "SELECT reg_pn FROM pn_notes WHERE id=?", (id1,)
            ).fetchone()[0]
            r2 = conn.execute(
                "SELECT reg_pn FROM pn_notes WHERE id=?", (id2,)
            ).fetchone()[0]
            self.assertEqual(r1, "1")
            self.assertEqual(r2, "2")
            self.assertEqual(next_reg_pn_number(conn, 2026), 3)
            # Nuovo anno riparte da 1
            self.assertEqual(next_reg_pn_number(conn, 2027), 1)
            id3 = create_pn_note(conn, note_date="2027-01-15", notes="c")
            r3 = conn.execute(
                "SELECT reg_pn FROM pn_notes WHERE id=?", (id3,)
            ).fetchone()[0]
            self.assertEqual(r3, "1")
            # Campo lasciato libero: valore esplicito non viene sovrascritto
            id4 = create_pn_note(
                conn, note_date="2027-02-01", reg_pn="99", notes="manual"
            )
            r4 = conn.execute(
                "SELECT reg_pn FROM pn_notes WHERE id=?", (id4,)
            ).fetchone()[0]
            self.assertEqual(r4, "99")
            self.assertEqual(next_reg_pn_number(conn, 2027), 100)
            conn.close()

    def test_next_reg_pn_excludes_note_being_reassigned(self):
        from tiktok_shopify_reconcile.pn_notes import next_reg_pn_number

        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            id66 = create_pn_note(
                conn, note_date="2026-01-01", reg_pn="66", notes="a", auto_reg_pn=False
            )
            id100 = create_pn_note(
                conn, note_date="2026-02-01", reg_pn="100", notes="b", auto_reg_pn=False
            )
            # Con 100 ancora presente il prossimo globale è 101…
            self.assertEqual(next_reg_pn_number(conn, 2026), 101)
            # …ma riassegnando la nota 100 si esclude e si ottiene 67.
            self.assertEqual(
                next_reg_pn_number(conn, 2026, exclude_note_id=id100), 67
            )
            self.assertEqual(
                next_reg_pn_number(conn, 2026, exclude_note_id=id66), 101
            )
            conn.close()
            conn.close()

    def test_pn_note_ids_by_reg_prefers_year(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            old = create_pn_note(
                conn, note_date="2025-06-01", reg_pn="1", notes="2025"
            )
            new = create_pn_note(
                conn, note_date="2026-06-01", reg_pn="1", notes="2026"
            )
            conn.commit()
            self.assertEqual(
                pn_note_ids_by_reg(conn, ["1"], preferred_year=2026)["1"], new
            )
            self.assertEqual(
                pn_note_ids_by_reg(conn, ["1"], preferred_year=2025)["1"], old
            )
            conn.close()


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


class TestPnNoteCreateRedirect(unittest.TestCase):
    def test_redirect_uses_normalized_year_after_typo(self):
        import os

        from fastapi.testclient import TestClient

        from tiktok_shopify_reconcile.web.app import app

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "reconcile.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            conn.close()

            prev = os.environ.get("TSR_DB")
            os.environ["TSR_DB"] = str(db)
            try:
                client = TestClient(app)
                resp = client.post(
                    "/note-pn/create",
                    data={"note_date": "0025-12-31", "notes": "F24"},
                    follow_redirects=False,
                )
            finally:
                if prev is None:
                    os.environ.pop("TSR_DB", None)
                else:
                    os.environ["TSR_DB"] = prev

            self.assertEqual(resp.status_code, 303)
            location = resp.headers["location"]
            self.assertIn("from_date=2025-01-01", location)
            self.assertIn("to_date=2025-12-31", location)
            self.assertNotIn("0025", location)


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


class TestPnNoteRegSync(unittest.TestCase):
    def test_sync_by_note_id(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            note_id = create_pn_note(conn, note_date="2025-06-01", reg_pn="100", notes="F24")
            conn.commit()
            ok = sync_pn_note_reg_from_statement_reg(
                conn, note_id=note_id, old_reg="100", new_reg="200"
            )
            conn.commit()
            row = conn.execute(
                "SELECT reg_pn FROM pn_notes WHERE id = ?", (note_id,)
            ).fetchone()
            conn.close()
            self.assertTrue(ok)
            self.assertEqual(row[0], "200")

    def test_sync_by_old_reg_lookup(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            note_id = create_pn_note(conn, note_date="2025-06-01", reg_pn="?1")
            conn.commit()
            ok = sync_pn_note_reg_from_statement_reg(
                conn, old_reg="?1", new_reg="300"
            )
            conn.commit()
            row = conn.execute(
                "SELECT reg_pn, resolved FROM pn_notes WHERE id = ?", (note_id,)
            ).fetchone()
            conn.close()
            self.assertTrue(ok)
            self.assertEqual(row[0], "300")
            self.assertEqual(row[1], 1)

    def test_alfa_to_numeric_marks_resolved_by_note_id(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            note_id = create_pn_note(conn, note_date="2025-06-01", reg_pn="?1")
            conn.commit()
            ok = sync_pn_note_reg_from_statement_reg(
                conn, note_id=note_id, old_reg="?1", new_reg="S227"
            )
            conn.commit()
            row = conn.execute(
                "SELECT reg_pn, resolved FROM pn_notes WHERE id = ?", (note_id,)
            ).fetchone()
            conn.close()
            self.assertTrue(ok)
            self.assertEqual(row[0], "S227")
            self.assertEqual(row[1], 1)

    def test_numeric_to_numeric_does_not_mark_resolved(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            note_id = create_pn_note(conn, note_date="2025-06-01", reg_pn="100")
            conn.commit()
            sync_pn_note_reg_from_statement_reg(
                conn, note_id=note_id, old_reg="100", new_reg="200"
            )
            conn.commit()
            row = conn.execute(
                "SELECT reg_pn, resolved FROM pn_notes WHERE id = ?", (note_id,)
            ).fetchone()
            conn.close()
            self.assertEqual(row[0], "200")
            self.assertEqual(row[1], 0)

    def test_ensure_creates_anomaly_note(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            note_id = ensure_pn_note_for_anomaly_reg(
                conn,
                reg_pn="?1",
                note_date="2025-06-06",
                statement_source=STATEMENT_BANK,
                amount=164.02,
            )
            conn.commit()
            row = conn.execute(
                """
                SELECT reg_pn, amount, statement_source, resolved
                FROM pn_notes WHERE id = ?
                """,
                (note_id,),
            ).fetchone()
            conn.close()
            self.assertIsNotNone(note_id)
            assert note_id is not None
            self.assertEqual(row[0], "?1")
            self.assertAlmostEqual(row[1], 164.02)
            self.assertEqual(row[2], "B")
            self.assertEqual(row[3], 0)

    def test_ensure_skips_standard_reg_pn(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            note_id = ensure_pn_note_for_anomaly_reg(
                conn,
                reg_pn="300",
                note_date="2025-06-06",
                statement_source=STATEMENT_BANK,
            )
            conn.commit()
            count = conn.execute("SELECT COUNT(*) FROM pn_notes").fetchone()[0]
            conn.close()
            self.assertIsNone(note_id)
            self.assertEqual(count, 0)

    def test_statement_context_bank_paypal_card(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, imported_at, booking_date, credit, debit
                ) VALUES ('b1', 'x', '2025-06-06', 164.02, 0)
                """
            )
            conn.execute(
                """
                INSERT INTO paypal_transactions (
                  paypal_transaction_id, row_hash, booking_date, credit, debit, imported_at
                ) VALUES ('pp1', 'p1', '2025-07-01', 50.0, 0, 'x')
                """
            )
            conn.execute(
                """
                INSERT INTO credit_card_transactions (
                  row_hash, card_reference, operation_date, booking_date,
                  amount_eur, debit, credit, source_file, imported_at
                ) VALUES ('c1', 'card1', '2025-08-15', NULL, 99.5, 99.5, 0, 'f.csv', 'x')
                """
            )
            conn.commit()
            bank_id = conn.execute("SELECT id FROM bank_transactions").fetchone()[0]
            pp_id = conn.execute("SELECT id FROM paypal_transactions").fetchone()[0]
            cc_id = conn.execute("SELECT id FROM credit_card_transactions").fetchone()[0]
            bank_ctx = statement_context_for_pn_note(
                conn, table="bank_transactions", tx_id=bank_id
            )
            pp_ctx = statement_context_for_pn_note(
                conn, table="paypal_transactions", tx_id=pp_id
            )
            cc_ctx = statement_context_for_pn_note(
                conn, table="credit_card_transactions", tx_id=cc_id
            )
            conn.close()
            self.assertEqual(bank_ctx, ("2025-06-06", 164.02, STATEMENT_BANK))
            self.assertEqual(pp_ctx, ("2025-07-01", 50.0, STATEMENT_PAYPAL))
            self.assertEqual(cc_ctx, ("2025-08-15", 99.5, STATEMENT_CARD))

    def test_ensure_from_paypal_statement_row(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO paypal_transactions (
                  paypal_transaction_id, row_hash, booking_date, credit, debit, imported_at
                ) VALUES ('pp1', 'p1', '2025-07-01', 50.0, 0, 'x')
                """
            )
            conn.commit()
            tx_id = conn.execute("SELECT id FROM paypal_transactions").fetchone()[0]
            note_id = ensure_pn_note_for_anomaly_statement_reg(
                conn, table="paypal_transactions", tx_id=tx_id, reg_pn="?2"
            )
            conn.commit()
            row = conn.execute(
                """
                SELECT note_date, amount, statement_source, reg_pn
                FROM pn_notes WHERE id = ?
                """,
                (note_id,),
            ).fetchone()
            conn.close()
            self.assertIsNotNone(note_id)
            self.assertEqual(row[0], "2025-07-01")
            self.assertAlmostEqual(row[1], 50.0)
            self.assertEqual(row[2], STATEMENT_PAYPAL)
            self.assertEqual(row[3], "?2")

    def test_no_sync_when_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            note_id = create_pn_note(conn, note_date="2025-06-01", reg_pn="100")
            conn.commit()
            ok = sync_pn_note_reg_from_statement_reg(
                conn, note_id=note_id, old_reg="100", new_reg="100"
            )
            conn.close()
            self.assertFalse(ok)


class TestPnNoteNextYearFlag(unittest.TestCase):
    def test_create_and_update_flag(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            note_id = create_pn_note(
                conn,
                note_date="2025-12-20",
                notes="Ratei da girare",
                next_year_flag=True,
            )
            conn.commit()
            row = conn.execute(
                "SELECT next_year_flag FROM pn_notes WHERE id = ?", (note_id,)
            ).fetchone()
            self.assertEqual(row[0], 1)

            update_pn_note(conn, note_id, next_year_flag=False)
            conn.commit()
            row = conn.execute(
                "SELECT next_year_flag FROM pn_notes WHERE id = ?", (note_id,)
            ).fetchone()
            conn.close()
            self.assertEqual(row[0], 0)

    def test_default_flag_is_zero(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            note_id = create_pn_note(conn, note_date="2025-05-10", notes="F24")
            conn.commit()
            rows = list_pn_notes(conn, resolved="all")
            conn.close()
            self.assertEqual(rows[0]["next_year_flag"], 0)


class TestSearchStatementByReg(unittest.TestCase):
    def _seed(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            INSERT INTO bank_transactions (
              row_hash, imported_at, booking_date, description, credit, debit, reg_iva
            ) VALUES ('b1', 'x', '2025-06-06', 'Bonifico fornitore', 0, 164.02, '186')
            """
        )
        conn.execute(
            """
            INSERT INTO paypal_transactions (
              paypal_transaction_id, row_hash, booking_date, description,
              credit, debit, imported_at, reg_iva
            ) VALUES ('pp1', 'p1', '2025-07-01', 'PayPal fornitore', 0, 50.0, 'x', 'P186')
            """
        )
        conn.execute(
            """
            INSERT INTO credit_card_transactions (
              row_hash, card_reference, operation_date, booking_date,
              amount_eur, debit, credit, source_file, imported_at, reg_iva
            ) VALUES ('c1', 'card1', '2025-08-15', NULL, 99.5, 99.5, 0, 'f.csv', 'x', '999')
            """
        )
        conn.commit()

    def test_matches_plain_number_across_channels_ignoring_prefix(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            self._seed(conn)
            rows = search_statement_rows_by_reg(conn, "186")
            conn.close()
            # trova sia banca (186) sia PayPal (P186), non la carta (999)
            sources = sorted(r["source"] for r in rows)
            self.assertEqual(sources, [STATEMENT_BANK, STATEMENT_PAYPAL])
            bank = next(r for r in rows if r["source"] == STATEMENT_BANK)
            self.assertEqual(bank["date_it"], "06/06/2025")
            self.assertEqual(bank["amount_display"], "164,02 €")
            self.assertIn("/browse/bank_transactions", bank["url"])
            self.assertIn("bank_id=", bank["url"])
            paypal = next(r for r in rows if r["source"] == STATEMENT_PAYPAL)
            self.assertIn("resume_id=", paypal["url"])

    def test_prefixed_query_finds_plain_reg(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            self._seed(conn)
            rows = search_statement_rows_by_reg(conn, "P186")
            conn.close()
            self.assertEqual(len(rows), 2)

    def test_no_match_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            self._seed(conn)
            self.assertEqual(search_statement_rows_by_reg(conn, "12345"), [])
            self.assertEqual(search_statement_rows_by_reg(conn, ""), [])
            conn.close()


class TestCreatePnNoteFromBank(unittest.TestCase):
    def test_creates_note_and_sets_reg_iva(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, imported_at, booking_date, description, credit, debit, reg_iva
                ) VALUES (
                  'b-pn1', 'x', '2026-03-15',
                  'BONIFICO DA MARIO ROSSI DA BPM', 84.90, NULL, NULL
                )
                """
            )
            bank_id = int(conn.execute("SELECT id FROM bank_transactions").fetchone()[0])
            note_id, progressive, created = create_pn_note_from_bank(
                conn,
                bank_id,
                notes="Cliente non trovato in Shopify; verificare F24.",
            )
            self.assertTrue(created)
            conn.commit()
            note = conn.execute(
                "SELECT note_date, amount, statement_source, reg_pn, notes FROM pn_notes WHERE id = ?",
                (note_id,),
            ).fetchone()
            bank = conn.execute(
                "SELECT reg_iva, reconcile_ref, report_note FROM bank_transactions WHERE id = ?",
                (bank_id,),
            ).fetchone()
            conn.close()
            self.assertEqual(note[0], "2026-03-15")
            self.assertAlmostEqual(float(note[1]), 84.90, places=2)
            self.assertEqual(note[2], STATEMENT_BANK)
            self.assertEqual(str(note[3]), progressive)
            self.assertIn("Cliente non trovato", note[4])
            self.assertEqual(str(bank[0]), progressive)
            self.assertEqual(str(bank[1]), f"PN:{note_id}")
            self.assertEqual(str(bank[2]), f"Nota PN {progressive}")

    def test_upserts_when_note_already_linked(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, imported_at, booking_date, description, credit, debit, reg_iva
                ) VALUES (
                  'b-pn2', 'x', '2026-03-15',
                  'BONIFICO DA MARIO ROSSI DA BPM', 10.0, NULL, '42'
                )
                """
            )
            bank_id = int(conn.execute("SELECT id FROM bank_transactions").fetchone()[0])
            # Reg già presente ma senza nota: crea la nota riusando 42.
            note_id, progressive, created = create_pn_note_from_bank(
                conn, bank_id, notes="collegata a reg esistente"
            )
            conn.commit()
            self.assertTrue(created)
            self.assertEqual(progressive, "42")
            bank = conn.execute(
                "SELECT reg_iva FROM bank_transactions WHERE id = ?", (bank_id,)
            ).fetchone()
            self.assertEqual(str(bank[0]), "42")
            # Seconda volta: aggiorna la stessa nota.
            note_id2, progressive2, created2 = create_pn_note_from_bank(
                conn, bank_id, notes="aggiornata", amount=12.5, amount_set=True
            )
            conn.commit()
            self.assertFalse(created2)
            self.assertEqual(note_id2, note_id)
            self.assertEqual(progressive2, "42")
            note = conn.execute(
                "SELECT notes, amount FROM pn_notes WHERE id = ?", (note_id,)
            ).fetchone()
            self.assertEqual(note[0], "aggiornata")
            self.assertAlmostEqual(float(note[1]), 12.5, places=2)
            count = conn.execute("SELECT COUNT(*) FROM pn_notes").fetchone()[0]
            self.assertEqual(count, 1)
            conn.close()

    def test_creates_from_paypal_and_card(self):
        from tiktok_shopify_reconcile.pn_notes import (
            STATEMENT_CARD,
            STATEMENT_PAYPAL,
            create_pn_note_from_statement,
        )

        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO paypal_transactions (
                  paypal_transaction_id, row_hash, booking_date, description,
                  credit, debit, imported_at
                ) VALUES ('pp-pn1', 'pp1', '2026-04-01', 'Incasso ordine', 55.0, 0, 'x')
                """
            )
            conn.execute(
                """
                INSERT INTO credit_card_transactions (
                  row_hash, card_reference, operation_date, booking_date,
                  amount_eur, debit, credit, source_file, imported_at
                ) VALUES ('cc1', 'card1', '2026-05-10', '2026-05-11', 12.5, 12.5, 0, 'f.csv', 'x')
                """
            )
            pp_id = int(conn.execute("SELECT id FROM paypal_transactions").fetchone()[0])
            cc_id = int(
                conn.execute("SELECT id FROM credit_card_transactions").fetchone()[0]
            )
            n1, p1, _c1 = create_pn_note_from_statement(
                conn, "paypal", pp_id, notes="PayPal check"
            )
            n2, p2, _c2 = create_pn_note_from_statement(
                conn, "card", cc_id, notes="Carta check"
            )
            conn.commit()
            pp = conn.execute(
                "SELECT reg_iva FROM paypal_transactions WHERE id = ?", (pp_id,)
            ).fetchone()
            cc = conn.execute(
                "SELECT reg_iva FROM credit_card_transactions WHERE id = ?", (cc_id,)
            ).fetchone()
            notes = {
                r[0]: r[1]
                for r in conn.execute(
                    "SELECT id, statement_source FROM pn_notes"
                ).fetchall()
            }
            conn.close()
            self.assertEqual(str(pp[0]), p1)
            self.assertEqual(str(cc[0]), p2)
            self.assertEqual(notes[n1], STATEMENT_PAYPAL)
            self.assertEqual(notes[n2], STATEMENT_CARD)

    def test_delete_clears_statement_links(self):
        from tiktok_shopify_reconcile.pn_notes import delete_pn_note

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conn = sqlite3.connect(root / "test.db")
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, imported_at, booking_date, description, credit, debit
                ) VALUES (
                  'b-del', 'x', '2026-06-01',
                  'BONIFICO DA TEST DA BPM', 20.0, NULL
                )
                """
            )
            bank_id = int(conn.execute("SELECT id FROM bank_transactions").fetchone()[0])
            note_id, progressive, _created = create_pn_note_from_bank(
                conn, bank_id, notes="da cancellare"
            )
            conn.commit()
            self.assertTrue(delete_pn_note(conn, note_id, root))
            conn.commit()
            bank = conn.execute(
                "SELECT reg_iva, reconcile_ref, report_note FROM bank_transactions WHERE id = ?",
                (bank_id,),
            ).fetchone()
            left = conn.execute(
                "SELECT COUNT(*) FROM pn_notes WHERE id = ?", (note_id,)
            ).fetchone()[0]
            conn.close()
            self.assertEqual(left, 0)
            self.assertFalse(str(bank[0] or "").strip())
            self.assertFalse(str(bank[1] or "").strip())
            self.assertFalse(str(bank[2] or "").strip())

    def test_create_from_shopify_order_and_delete(self):
        from tiktok_shopify_reconcile.database import ensure_shopify_table
        from tiktok_shopify_reconcile.pn_notes import (
            create_pn_note_from_shopify_order,
            delete_pn_note,
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conn = sqlite3.connect(root / "test.db")
            ensure_extended_schema(conn)
            ensure_shopify_table(conn)
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, total_sales,
                  financial_status, payment_method, paid_at, order_date, imported_at
                ) VALUES (
                  9991, '#9991', '#9991', 122.0,
                  'paid', 'manual', '2026-07-01', '2026-07-01', 'x'
                )
                """
            )
            note_id, progressive, _created = create_pn_note_from_shopify_order(
                conn, 9991, notes="non trovato in banca"
            )
            conn.commit()
            reg = conn.execute(
                "SELECT reg_iva FROM shopify_orders WHERE shopify_order_id = 9991"
            ).fetchone()[0]
            self.assertEqual(str(reg), progressive)
            notes = conn.execute(
                "SELECT notes FROM pn_notes WHERE id = ?", (note_id,)
            ).fetchone()[0]
            self.assertIn("shopify:9991", notes)
            self.assertTrue(delete_pn_note(conn, note_id, root))
            conn.commit()
            reg2 = conn.execute(
                "SELECT reg_iva FROM shopify_orders WHERE shopify_order_id = 9991"
            ).fetchone()[0]
            self.assertFalse(str(reg2 or "").strip())
            conn.close()

    def test_edit_empty_reg_pn_reassigns_and_updates_bank(self):
        """Reg PN testuale (es. carla) + salva vuoto → progressivo su nota e banca."""
        from tiktok_shopify_reconcile.pn_notes import create_pn_note_from_statement

        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "test.db")
            ensure_extended_schema(conn)
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, imported_at, booking_date, description, credit, debit, reg_iva
                ) VALUES (
                  'b-carla', 'x', '2026-07-15',
                  'BONIFICO DA CARLA', 99.0, NULL, 'carla'
                )
                """
            )
            bank_id = int(conn.execute("SELECT id FROM bank_transactions").fetchone()[0])
            note_id, prog1, created = create_pn_note_from_statement(
                conn, "bank", bank_id, reg_pn="carla", notes="placeholder"
            )
            self.assertTrue(created)
            self.assertEqual(prog1, "carla")
            bank_reg = conn.execute(
                "SELECT reg_iva, reconcile_ref FROM bank_transactions WHERE id = ?",
                (bank_id,),
            ).fetchone()
            self.assertEqual(str(bank_reg[0]), "carla")
            self.assertEqual(str(bank_reg[1]), f"PN:{note_id}")

            note_id2, prog2, created2 = create_pn_note_from_statement(
                conn, "bank", bank_id, reg_pn="", notes="ok ora numerico"
            )
            self.assertFalse(created2)
            self.assertEqual(note_id2, note_id)
            self.assertTrue(str(prog2).isdigit(), prog2)
            self.assertNotEqual(prog2, "carla")

            note_reg = conn.execute(
                "SELECT reg_pn FROM pn_notes WHERE id = ?", (note_id,)
            ).fetchone()[0]
            bank2 = conn.execute(
                "SELECT reg_iva, report_note, reconcile_ref FROM bank_transactions WHERE id = ?",
                (bank_id,),
            ).fetchone()
            conn.close()
            self.assertEqual(str(note_reg), prog2)
            self.assertEqual(str(bank2[0]), prog2)
            self.assertEqual(str(bank2[1]), f"Nota PN {prog2}")
            self.assertEqual(str(bank2[2]), f"PN:{note_id}")

    def test_edit_page_empty_reg_pn_propagates_to_bank(self):
        import os

        from fastapi.testclient import TestClient

        from tiktok_shopify_reconcile.web.app import app

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "reconcile.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            note_id = create_pn_note(
                conn,
                note_date="2026-08-01",
                reg_pn="carla",
                notes="tmp",
                statement_source="B",
                auto_reg_pn=False,
            )
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  row_hash, imported_at, booking_date, description, credit,
                  reg_iva, reconcile_ref, report_note
                ) VALUES (
                  'b-edit', 'x', '2026-08-01', 'X', 10.0,
                  'carla', ?, 'Nota PN carla'
                )
                """,
                (f"PN:{note_id}",),
            )
            conn.commit()
            conn.close()

            os.environ["TSR_DB"] = str(db)
            client = TestClient(app)
            resp = client.post(
                f"/note-pn/{note_id}/update",
                data={
                    "note_date": "2026-08-01",
                    "amount": "10",
                    "statement_source": "B",
                    "reg_pn": "",
                    "notes": "tmp",
                },
                follow_redirects=False,
            )
            self.assertIn(resp.status_code, (302, 303), resp.text[:300])

            conn = sqlite3.connect(db)
            note_reg = conn.execute(
                "SELECT reg_pn FROM pn_notes WHERE id = ?", (note_id,)
            ).fetchone()[0]
            bank_reg = conn.execute(
                "SELECT reg_iva, report_note FROM bank_transactions WHERE reconcile_ref = ?",
                (f"PN:{note_id}",),
            ).fetchone()
            conn.close()
            self.assertTrue(str(note_reg).isdigit(), note_reg)
            self.assertEqual(str(bank_reg[0]), str(note_reg))
            self.assertEqual(str(bank_reg[1]), f"Nota PN {note_reg}")


if __name__ == "__main__":
    unittest.main()
