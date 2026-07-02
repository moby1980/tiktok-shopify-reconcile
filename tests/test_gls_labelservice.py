import os
import unittest

from tiktok_shopify_reconcile.gls_labelservice import (
    GlsLabelServiceConfig,
    build_add_parcel_xml,
    build_close_work_day_xml,
    build_gls_send_preview,
    gls_labelservice_config_from_env,
)


class TestGlsLabelServiceXml(unittest.TestCase):
    def _cfg(self) -> GlsLabelServiceConfig:
        return GlsLabelServiceConfig(
            service_url="https://labelservice.gls-italy.com/ilswebservice.asmx",
            sede="FS",
            codice_cliente="74453",
            password="secret",
            codice_contratto="79",
        )

    def test_build_add_parcel_national(self):
        cfg = self._cfg()
        row = {
            "recipient_name": "Mario Rossi",
            "address": "Via Dante, 120",
            "city": "Piacenza",
            "zip": "29100",
            "province": "PC",
            "bda_ddt": "VS-1004",
            "colli": 2,
            "peso_reale_kg": 1.5,
            "peso_volume": 1.0,
            "country": "Italia",
            "recipient_phone": "+39 333 1234567",
        }
        xml = build_add_parcel_xml(row, cfg)
        self.assertIn("<Info>", xml)
        self.assertIn("<SedeGls>FS</SedeGls>", xml)
        self.assertIn("<AddParcelResult>S</AddParcelResult>", xml)
        self.assertEqual(xml.count("<Parcel>"), 2)
        self.assertIn("<RagioneSociale>Mario Rossi</RagioneSociale>", xml)
        self.assertIn("<TipoSpedizione>N</TipoSpedizione>", xml)
        self.assertIn("<PesoReale>1,5</PesoReale>", xml)
        self.assertIn("<Cellulare1>393331234567</Cellulare1>", xml)

    def test_build_add_parcel_cee_defaults_from_order_total(self):
        cfg = self._cfg()
        os.environ["GLS_RECIPIENT_PHONE"] = "00491796025367"
        try:
            row = {
                "recipient_name": "Fernanda Marzo",
                "address": "Hauptstrasse 1",
                "city": "Stockach",
                "zip": "78333",
                "province": "",
                "country": "DE",
                "bda_ddt": "#2428",
                "colli": 1,
                "peso_reale_kg": 1.0,
                "total_sales": 101.9,
            }
            xml = build_add_parcel_xml(row, cfg)
            self.assertIn("<PersonaRiferimento>Enrico Bianchi</PersonaRiferimento>", xml)
            self.assertIn("<ValoreDichiarato>101,90</ValoreDichiarato>", xml)
            self.assertIn("<Contenuto>cosmetici e gioielli</Contenuto>", xml)
        finally:
            os.environ.pop("GLS_RECIPIENT_PHONE", None)

    def test_build_add_parcel_extra_cee(self):
        cfg = self._cfg()
        os.environ["GLS_RECIPIENT_PHONE"] = "41791234567"
        os.environ["GLS_CATEGORIA_MERCEOLOGICA"] = "5"
        os.environ["GLS_NAZIONE_ORIGINE"] = "380"
        try:
            row = {
                "recipient_name": "Hans Muster",
                "address": "Bahnhofstrasse 1",
                "city": "Volketswil",
                "zip": "8604",
                "province": "",
                "country": "Switzerland",
                "bda_ddt": "VS-2536",
                "colli": 1,
                "peso_reale_kg": 1.0,
                "declared_value": 45.50,
                "order_date": "2026-05-15",
            }
            xml = build_add_parcel_xml(row, cfg)
            self.assertIn("<TipoSpedizione>P</TipoSpedizione>", xml)
            self.assertIn("<Provincia>CH</Provincia>", xml)
            self.assertIn("<Zipcode>8604</Zipcode>", xml)
            self.assertIn("<Incoterm>20</Incoterm>", xml)
            self.assertIn("<NoteIncoterm>DAP</NoteIncoterm>", xml)
            self.assertIn("<ValoreDichiarato>45,50</ValoreDichiarato>", xml)
            self.assertIn("<TelefonoDestinatario>41791234567</TelefonoDestinatario>", xml)
            self.assertIn("<CategoriaMerceologica>5</CategoriaMerceologica>", xml)
            self.assertIn("<NazioneOrigine>380</NazioneOrigine>", xml)
        finally:
            for k in (
                "GLS_RECIPIENT_PHONE",
                "GLS_CATEGORIA_MERCEOLOGICA",
                "GLS_NAZIONE_ORIGINE",
            ):
                os.environ.pop(k, None)

    def test_extra_cee_missing_phone_rejected(self):
        cfg = self._cfg()
        os.environ.pop("GLS_RECIPIENT_PHONE", None)
        with self.assertRaises(ValueError) as ctx:
            build_add_parcel_xml(
                {
                    "country": "CH",
                    "zip": "8604",
                    "recipient_name": "Test",
                    "address": "A",
                    "city": "Zurich",
                    "bda_ddt": "X",
                    "declared_value": 10,
                    "incoterm": "10",
                    "categoria_merceologica": "3",
                    "nazione_origine": "380",
                    "customs_invoice": "X",
                    "customs_invoice_date": "260501",
                    "declared_pieces": 1,
                },
                cfg,
            )
        self.assertIn("Telefono", str(ctx.exception))

    def test_build_gls_send_preview_redacts_password(self):
        cfg = self._cfg()
        row = {
            "id": 7,
            "shopify_order_id": 99,
            "order_name": "#2741",
            "recipient_name": "Cindy Narzisi",
            "address": "Bahnhofstrasse 59",
            "city": "pfungstadt",
            "zip": "64319",
            "country": "DE",
            "bda_ddt": "#2741",
            "colli": 1,
            "peso_reale_kg": 1.0,
            "total_sales": 50.0,
            "recipient_phone": "+4917624090295",
        }
        os.environ["GLS_RECIPIENT_PHONE"] = "004917624090295"
        try:
            preview = build_gls_send_preview(row, cfg)
        finally:
            os.environ.pop("GLS_RECIPIENT_PHONE", None)
        self.assertIsNone(preview["error"])
        self.assertEqual(preview["order_name"], "#2741")
        self.assertIn("AddParcel", preview["fields"][0]["value"])
        assert preview["xml_preview"] is not None
        self.assertNotIn("secret", preview["xml_preview"])
        self.assertIn("********", preview["xml_preview"])
        self.assertIn("Cindy Narzisi", preview["xml_preview"])

    def test_close_work_day_xml(self):
        cfg = self._cfg()
        xml = build_close_work_day_xml(
            [
                {
                    "recipient_name": "Test",
                    "address": "A",
                    "city": "Roma",
                    "zip": "00100",
                    "province": "RM",
                    "country": "Italia",
                    "colli": 1,
                    "peso_reale_kg": 2,
                }
            ],
            cfg,
        )
        self.assertIn("<CloseWorkDayResult>S</CloseWorkDayResult>", xml)
        self.assertIn("<Colli>1</Colli>", xml)
        self.assertIn("<TipoSpedizione>N</TipoSpedizione>", xml)


if __name__ == "__main__":
    unittest.main()
