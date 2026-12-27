import sqlite3
import tempfile
import unittest
from pathlib import Path

from tiktok_shopify_reconcile.bank_bonifico_suggest import (
    bonifico_suggestion_detail,
    confirm_bonifico_order_suggestion,
    extract_bonifico_payer_name,
    format_bonifico_order_suggestion,
    is_owner_payer,
    is_platform_incoming_bonifico,
    is_private_incoming_bonifico,
    merge_sh_into_reconcile_ref,
    names_compliant_with_bonifico,
    regiva_suggest_for_bonifico_candidates,
    suggest_shopify_orders_for_bonifico,
)
from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema


class TestBonificoParse(unittest.TestCase):
    def test_private_bonifico_detection(self):
        self.assertTrue(
            is_private_incoming_bonifico(
                "BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI"
            )
        )
        self.assertTrue(
            is_private_incoming_bonifico(
                "BONIFICODAORLANDOMARIA DABCITITMMXXX URI"
            )
        )
        self.assertFalse(
            is_private_incoming_bonifico(
                "BONIFICO DALL'ESTERO PAYPAL EUROPE S.A.R.L. ET CIE S.C.A DA PPL"
            )
        )
        self.assertFalse(is_private_incoming_bonifico("PAGAMENTO SHOPIFY"))

    def test_platform_incoming_bonifico_detection(self):
        self.assertTrue(
            is_platform_incoming_bonifico(
                "BONIFICO DALL'ESTERO PAYPAL EUROPE S.A.R.L. ET CIE S.C.A DA PPL"
            )
        )
        self.assertTrue(
            is_platform_incoming_bonifico("BONIFICO DALL'ESTERO STRIPE DA CITINL2X URI")
        )
        self.assertTrue(
            is_platform_incoming_bonifico(
                "BONIFICO DALL'ESTERO GOOGLE IRELAND LIMITED DA CIT"
            )
        )
        # Bonifico cliente privato: NON è un payout piattaforma.
        self.assertFalse(
            is_platform_incoming_bonifico(
                "BONIFICO DALL'ESTERO BIAGIO NARZISI DA HELADEF1DAS URI"
            )
        )

    def test_foreign_private_bonifico_is_recognized(self):
        # Cliente che paga da banca estera: bonifico privato valido.
        self.assertTrue(
            is_private_incoming_bonifico(
                "BONIFICO DALL'ESTERO BIAGIO NARZISI DA HELADEF1DAS URI"
            )
        )
        # Piattaforma estera (Stripe): NON privato.
        self.assertFalse(
            is_private_incoming_bonifico("BONIFICO DALL'ESTERO STRIPE DA CITINL2X URI")
        )

    def test_extract_payer_name(self):
        self.assertEqual(
            extract_bonifico_payer_name("BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI"),
            "CLAUDIA CUZZI",
        )
        self.assertEqual(
            extract_bonifico_payer_name("BONIFICODAORLANDOMARIA DABCITITMMXXX URI"),
            "ORLANDOMARIA",
        )

    def test_extract_payer_name_short_bank_code(self):
        # Codice banca corto (es. BPM) dopo il secondo "DA": va comunque estratto.
        self.assertEqual(
            extract_bonifico_payer_name("BONIFICO DA TARQUINIO VERONICA DA BPM"),
            "TARQUINIO VERONICA",
        )

    def test_extract_payer_name_with_da_surname(self):
        # Cognome che contiene "DA": il match greedy usa l'ultimo " DA " come separatore.
        self.assertEqual(
            extract_bonifico_payer_name("BONIFICO DA MARIA DA SILVA DA BPPIITRRXXX URI"),
            "MARIA DA SILVA",
        )

    def test_extract_payer_name_foreign_transfer(self):
        # Bonifico estero: «BONIFICO DALL'ESTERO <ordinante> DA <BIC> URI».
        # Il BIC HELADEF1DAS contiene "DAS" (DA+S) e non deve confondere il parser.
        self.assertEqual(
            extract_bonifico_payer_name(
                "BONIFICO DALL'ESTERO BIAGIO NARZISI DA HELADEF1DAS URI"
            ),
            "BIAGIO NARZISI",
        )
        self.assertEqual(
            extract_bonifico_payer_name(
                "BONIFICO DALL'ESTERO CINDY NARZISI DA HELADEF1DAS URI"
            ),
            "CINDY NARZISI",
        )

    def test_name_compliance(self):
        self.assertTrue(
            names_compliant_with_bonifico("CLAUDIA CUZZI", "Claudia Cuzzi")
        )
        self.assertTrue(
            names_compliant_with_bonifico("ORLANDO MARIA", "Maria Orlando")
        )
        self.assertTrue(
            names_compliant_with_bonifico("ORLANDOMARIA", "Maria Orlando")
        )
        self.assertFalse(
            names_compliant_with_bonifico("CLAUDIA CUZZI", "Mario Rossi")
        )

    def test_name_compliance_strong_shared_surname(self):
        # Un familiare paga: solo il cognome (token forte) combacia.
        self.assertTrue(
            names_compliant_with_bonifico("BIAGIO NARZISI", "Cindy Narzisi")
        )
        # Nessun token in comune: nessun match.
        self.assertFalse(
            names_compliant_with_bonifico("BIAGIO NARZISI", "Mario Rossi")
        )

    def test_owner_payer_detection(self):
        self.assertTrue(is_owner_payer("BIANCHI ENRICO"))
        self.assertTrue(is_owner_payer("ENRICO BIANCHI"))
        self.assertFalse(is_owner_payer("CLAUDIA CUZZI"))
        self.assertFalse(is_owner_payer("ENRICO"))


class TestBonificoSuggestIntegration(unittest.TestCase):
    def test_suggest_by_amount_and_name(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (7016959148368, '#2097', '#2097', 'Claudia Cuzzi', 'Claudia Cuzzi',
                      39.9, '2025-05-12', 'manual', 'x')
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=39.9,
            booking_date="2025-05-14",
            description="BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI",
        )
        conn.close()
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["order_label"], "#2097")
        self.assertEqual(
            format_bonifico_order_suggestion(hits),
            "#2097",
        )

    def test_suggest_with_italian_booking_date(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (7016959148368, '#2097', '#2097', 'Claudia Cuzzi', 'Claudia Cuzzi',
                      39.9, '2025-05-12', 'manual', 'x')
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=39.9,
            booking_date="14/05/2025",
            description="BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI",
        )
        conn.close()
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["order_label"], "#2097")

    def test_regiva_suggest_from_bonifico_order(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (6804020429136, '#2031', '#2031', 'Maria Orlando', 'Maria Orlando',
                      128.52, '2025-04-01', 'manual', 'x')
            """
        )
        conn.execute(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              payment_prefix, imported_at
            ) VALUES (2025, 85, '#2031', 6804020429136, 'B', 'x')
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=128.52,
            booking_date="03/04/2025",
            description="BONIFICODAORLANDOMARIA DABCITITMMXXX URI",
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(
            regiva_suggest_for_bonifico_candidates(conn, hits),
            "B85",
        )
        conn.close()

    def test_no_regiva_when_order_not_in_index(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (7016959148368, '#2097', '#2097', 'Claudia Cuzzi', 'Claudia Cuzzi',
                      39.9, '2025-05-12', 'manual', 'x')
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=39.9,
            booking_date="14/05/2025",
            description="BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI",
        )
        self.assertEqual(hits[0]["order_label"], "#2097")
        self.assertIsNone(regiva_suggest_for_bonifico_candidates(conn, hits))
        conn.close()

    def test_suggest_matches_reversed_name_short_bank_code(self):
        # Bonifico « DA TARQUINIO VERONICA DA BPM » deve trovare l'ordine
        # intestato a « VERONICA TARQUINIO » (nome invertito, codice banca corto).
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (8438863823184, '#2745', '#2745', 'VERONICA TARQUINIO',
                      'VERONICA TARQUINIO', 31.8, '2026-06-28', 'Bank Deposit', 'x')
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=31.8,
            booking_date="30/06/2026",
            description="BONIFICO DA TARQUINIO VERONICA DA BPM",
        )
        conn.close()
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["order_label"], "#2745")

    def test_owner_forwarded_matches_order_ignoring_name(self):
        # Bonifico « DA BIANCHI ENRICO » (il titolare) = pagamento cliente girato:
        # deve proporre l'ordine per importo + data anche se il nome cliente differisce.
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (7125016674645, 'VS-1121', 'VS-1121', 'Laura Scarlatti',
                      'Laura Scarlatti', 210.0, '2025-12-10', 'manual', 'x')
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=210.0,
            booking_date="05/01/2026",
            description="BONIFICO DA BIANCHI ENRICO DA PPAYITR1 URI",
        )
        conn.close()
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["order_label"], "VS-1121")
        self.assertTrue(hits[0]["owner_forwarded"])
        self.assertIn("girato dal titolare", bonifico_suggestion_detail(hits))

    def test_foreign_bonifico_matches_shopify_payments_order(self):
        # Bonifico estero da un familiare (Biagio) → ordine intestato a Cindy
        # Narzisi pagato con shopify_payments: deve comunque essere suggerito.
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (8355454288208, '#2562', '#2562', 'Cindy Narzisi', 'Cindy Narzisi',
                      37.0, '2026-06-04', 'shopify_payments', 'x')
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=37.0,
            booking_date="15/06/2026",
            description="BONIFICO DALL'ESTERO BIAGIO NARZISI DA HELADEF1DAS URI",
        )
        conn.close()
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["order_label"], "#2562")

    def test_suggest_matches_billing_name_when_shipping_differs(self):
        # Cliente Claudia Carucci, spedizione a Claudio Scarponi (regalo):
        # il match deve avvenire sul nome cliente, non solo sulla spedizione.
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (1, '#2544', '#2544', 'Claudia Carucci', 'Claudio Scarponi',
                      111.41, '2026-05-31', 'shopify_payments', 'x')
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=111.41,
            booking_date="01/06/2026",
            description="BONIFICO DA CARUCCI CLAUDIA DA PASCITMM URI",
        )
        conn.close()
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["order_label"], "#2544")

    def test_bonifico_does_not_match_other_claudia_order(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.executemany(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (?, ?, ?, 'Claudia Cuzzi', 'Claudia Cuzzi', ?, '2025-05-12', ?, 'x')
            """,
            [
                (7003752300880, "#2094", "#2094", 23.9, "tiktok_shop"),
                (7016959148368, "#2097", "#2097", 39.9, "manual"),
            ],
        )
        conn.execute(
            """
            INSERT INTO receipt_regiva_index (
              regiva_year, regiva_number, order_label, shopify_order_id,
              payment_prefix, imported_at
            ) VALUES (2025, 151, '#2094Claudia', NULL, 'T', 'x')
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=39.9,
            booking_date="14/05/2025",
            description="BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI",
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["order_label"], "#2097")
        self.assertNotEqual(
            regiva_suggest_for_bonifico_candidates(conn, hits),
            "T151",
        )
        conn.close()


class TestBonificoUnmatchedFlag(unittest.TestCase):
    def _make_conn(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        return conn

    def test_flag_set_for_unreconciled_private_bonifico(self):
        from tiktok_shopify_reconcile.web.app import (
            _enrich_bank_rows_bonifico_suggest,
        )

        conn = self._make_conn()
        rows = [
            {
                "id": 1,
                "credit": 39.9,
                "description": "BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI",
                "booking_date": "2025-05-14",
                "reg_iva": "",
                "shopify_order_labels": "",
                "reconcile_ref": "",
            }
        ]
        _enrich_bank_rows_bonifico_suggest(conn, rows)
        conn.close()
        self.assertTrue(rows[0]["bonifico_unmatched"])

    def test_flag_cleared_when_reg_pn_assigned(self):
        from tiktok_shopify_reconcile.web.app import (
            _enrich_bank_rows_bonifico_suggest,
        )

        conn = self._make_conn()
        rows = [
            {
                "id": 1,
                "credit": 39.9,
                "description": "BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI",
                "booking_date": "2025-05-14",
                "reg_iva": "B85",
                "shopify_order_labels": "",
                "reconcile_ref": "",
            }
        ]
        _enrich_bank_rows_bonifico_suggest(conn, rows)
        conn.close()
        self.assertFalse(rows[0]["bonifico_unmatched"])

    def test_no_candidate_flag_when_no_order_matches(self):
        from tiktok_shopify_reconcile.web.app import (
            _enrich_bank_rows_bonifico_suggest,
        )

        conn = self._make_conn()
        # Nessun ordine in DB → nessun candidato: evidenza forte.
        rows = [
            {
                "id": 1,
                "credit": 120.0,
                "description": "BONIFICO DA BIANCHI ENRICO DA PPAYITR1 URI",
                "booking_date": "2026-05-08",
                "reg_iva": "",
                "shopify_order_labels": "",
                "reconcile_ref": "",
            }
        ]
        _enrich_bank_rows_bonifico_suggest(conn, rows)
        conn.close()
        self.assertTrue(rows[0]["bonifico_unmatched"])
        self.assertTrue(rows[0]["bonifico_no_candidate"])

    def test_no_candidate_flag_cleared_when_order_found(self):
        from tiktok_shopify_reconcile.web.app import (
            _enrich_bank_rows_bonifico_suggest,
        )

        conn = self._make_conn()
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (1, '#2097', '#2097', 'Claudia Cuzzi', 'Claudia Cuzzi',
                      39.9, '2025-05-12', 'manual', 'x')
            """
        )
        conn.commit()
        rows = [
            {
                "id": 1,
                "credit": 39.9,
                "description": "BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI",
                "booking_date": "2025-05-14",
                "reg_iva": "",
                "shopify_order_labels": "",
                "reconcile_ref": "",
            }
        ]
        _enrich_bank_rows_bonifico_suggest(conn, rows)
        conn.close()
        self.assertTrue(rows[0]["bonifico_unmatched"])
        self.assertFalse(rows[0]["bonifico_no_candidate"])
        self.assertEqual(rows[0]["bonifico_order_suggested"], "#2097")

    def test_flag_not_set_for_platform_transfer(self):
        from tiktok_shopify_reconcile.web.app import (
            _enrich_bank_rows_bonifico_suggest,
        )

        conn = self._make_conn()
        rows = [
            {
                "id": 1,
                "credit": 500.0,
                "description": "BONIFICO DALL'ESTERO PAYPAL EUROPE S.A.R.L. DA PPL",
                "booking_date": "2025-05-14",
                "reg_iva": "",
                "shopify_order_labels": "",
                "reconcile_ref": "",
            }
        ]
        _enrich_bank_rows_bonifico_suggest(conn, rows)
        conn.close()
        # Non è un bonifico privato, ma è un payout piattaforma non riconciliato.
        self.assertFalse(rows[0]["bonifico_unmatched"])
        self.assertTrue(rows[0]["platform_payout_unmatched"])

    def test_platform_payout_flag_cleared_when_reconciled(self):
        from tiktok_shopify_reconcile.web.app import (
            _enrich_bank_rows_bonifico_suggest,
        )

        conn = self._make_conn()
        rows = [
            {
                "id": 1,
                "credit": 500.0,
                "description": "BONIFICO DALL'ESTERO STRIPE DA CITINL2X URI",
                "booking_date": "2026-01-21",
                "reg_iva": "",
                "shopify_order_labels": "",
                "reconcile_ref": "SP:141140328784",
            }
        ]
        _enrich_bank_rows_bonifico_suggest(conn, rows)
        conn.close()
        self.assertFalse(rows[0]["platform_payout_unmatched"])


class TestBonificoSuggestSkipsAssigned(unittest.TestCase):
    def test_suggest_excludes_order_already_on_other_bank(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (7016959148368, '#2097', '#2097', 'Claudia Cuzzi', 'Claudia Cuzzi',
                      39.9, '2025-05-12', 'manual', 'x')
            """
        )
        conn.execute(
            """
            INSERT INTO bank_transactions (
              id, booking_date, value_date, description, credit, debit,
              reconcile_ref, shopify_order_labels, imported_at, row_hash
            ) VALUES (
              10, '2025-05-14', '2025-05-14', 'BONIFICO DA ALTRO',
              39.9, NULL, 'SH:7016959148368', '#2097', 'x', 'h10'
            )
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=39.9,
            booking_date="2025-05-14",
            description="BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI",
            exclude_bank_id=99,
        )
        conn.close()
        self.assertEqual(hits, [])

    def test_suggest_keeps_order_on_same_bank_row(self):
        conn = sqlite3.connect(":memory:")
        ensure_extended_schema(conn)
        ensure_shopify_table(conn)
        conn.execute(
            """
            INSERT INTO shopify_orders (
              shopify_order_id, order_name, order_label, customer_name, shipping_name,
              total_sales, order_date, payment_method, imported_at
            ) VALUES (7016959148368, '#2097', '#2097', 'Claudia Cuzzi', 'Claudia Cuzzi',
                      39.9, '2025-05-12', 'manual', 'x')
            """
        )
        conn.execute(
            """
            INSERT INTO bank_transactions (
              id, booking_date, value_date, description, credit, debit,
              reconcile_ref, shopify_order_labels, imported_at, row_hash
            ) VALUES (
              10, '2025-05-14', '2025-05-14',
              'BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI',
              39.9, NULL, 'SH:7016959148368', '#2097', 'x', 'h10'
            )
            """
        )
        conn.commit()
        hits = suggest_shopify_orders_for_bonifico(
            conn,
            credit=39.9,
            booking_date="2025-05-14",
            description="BONIFICO DA CLAUDIA CUZZI DA BPPIITRRXXX URI",
            exclude_bank_id=10,
        )
        conn.close()
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["shopify_order_id"], 7016959148368)

    def test_merge_sh_preserves_pn_ref(self):
        self.assertEqual(
            merge_sh_into_reconcile_ref("PN:68", [8326996066640]),
            "PN:68|SH:8326996066640",
        )
        self.assertEqual(
            merge_sh_into_reconcile_ref("PN:68|SH:8326996066640", [8326996066640]),
            "PN:68|SH:8326996066640",
        )

    def test_confirm_bonifico_accepts_suggest_and_traces_order(self):
        """Caso #2513: PN già presente, Accetta scrive SH: + labels e propaga reg."""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "t.db"
            conn = sqlite3.connect(db)
            ensure_extended_schema(conn)
            ensure_shopify_table(conn)
            conn.execute(
                """
                INSERT INTO shopify_orders (
                  shopify_order_id, order_name, order_label, customer_name, shipping_name,
                  total_sales, order_date, paid_at, payment_method, financial_status,
                  imported_at
                ) VALUES (
                  8326996066640, '#2513', NULL, 'Cristina Foresti', 'Cristina Foresti',
                  76.8, '2026-05-27', '2026-05-27', 'manual', 'paid', 'x'
                )
                """
            )
            conn.execute(
                """
                INSERT INTO bank_transactions (
                  id, booking_date, value_date, description, credit, debit,
                  reconcile_ref, shopify_order_labels, reg_iva, imported_at, row_hash
                ) VALUES (
                  835, '2026-05-29', '2026-05-29',
                  'BONIFICO DA FORESTI CRISTINA DA CCRTIT2T20A URI',
                  76.8, NULL, 'PN:68', NULL, '70', 'x', 'h835'
                )
                """
            )
            conn.commit()
            conn.close()

            label = confirm_bonifico_order_suggestion(db, 835, 8326996066640)
            self.assertEqual(label, "#2513")

            conn = sqlite3.connect(db)
            bank = conn.execute(
                """
                SELECT reconcile_ref, shopify_order_labels, reg_iva
                FROM bank_transactions WHERE id = 835
                """
            ).fetchone()
            order_reg = conn.execute(
                "SELECT reg_iva FROM shopify_orders WHERE shopify_order_id = 8326996066640"
            ).fetchone()[0]
            conn.close()
            self.assertEqual(bank[0], "PN:68|SH:8326996066640")
            self.assertEqual(bank[1], "#2513")
            self.assertEqual(str(bank[2]), "70")
            self.assertEqual(str(order_reg), "70")


if __name__ == "__main__":
    unittest.main()
