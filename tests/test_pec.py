"""Collegamento PEC: mai la casella vera, sempre un server finto."""
import imaplib
import os
import unittest
from unittest import mock

from tiktok_shopify_reconcile import pec

ENV = {"PEC_IMAP_HOST": "imap.test", "PEC_IMAP_PORT": "993", "PEC_USER": "a@pec.test", "PEC_PASSWORD": "se#gr=eta"}


class TestPec(unittest.TestCase):
    def prova(self, server=None, **env):
        with mock.patch.dict(os.environ, {**ENV, **env}), \
                mock.patch.object(pec.imaplib, "IMAP4_SSL", **(server or {})) as cls:
            return pec.prova(), cls.return_value

    def test_conta_in_sola_lettura(self):
        casella = mock.Mock()
        casella.select.return_value = ("OK", [b"3"])
        casella.search.side_effect = lambda _, *c: ("OK", [b"1 2 3" if c == ("ALL",) else b"2"])
        r, _ = self.prova({"return_value": casella})
        self.assertEqual(r, {"messaggi": 3, "da_sdi": 1})
        casella.login.assert_called_once_with("a@pec.test", "se#gr=eta")
        casella.select.assert_called_once_with("INBOX", readonly=True)
        casella.logout.assert_called_once()
        for vietato in ("store", "expunge", "copy", "append", "fetch"):
            getattr(casella, vietato).assert_not_called()

    def test_password_rifiutata_senza_mostrarla(self):
        casella = mock.Mock()
        casella.login.side_effect = imaplib.IMAP4.error("LOGIN se#gr=eta failed")
        with self.assertRaises(pec.ErrorePec) as e:
            self.prova({"return_value": casella})
        self.assertIn("rifiuta", str(e.exception))
        self.assertNotIn("se#gr=eta", str(e.exception))
        self.assertIn("LOGIN [password] failed", str(e.exception))

    def test_errori_di_copiatura(self):
        self.assertEqual(pec._sospetti("a@pec.test", "abcd1234!"), [])
        testo = " ".join(pec._sospetti("a b@pec", "ab c"))
        for atteso in ("PEC_USER contiene uno spazio", "indirizzo completo", "PEC_PASSWORD contiene uno spazio", "corta"):
            self.assertIn(atteso, testo)

    def test_dati_mancanti_e_rete(self):
        for kw, atteso in (({"PEC_PASSWORD": ""}, "manca PEC_PASSWORD"), ({"PEC_USER": "nome"}, "con la @"),
                           ({"server": {"side_effect": TimeoutError()}}, "non raggiungibile")):
            with self.assertRaises(pec.ErrorePec) as e:
                self.prova(**kw)
            self.assertIn(atteso, str(e.exception))


if __name__ == "__main__":
    unittest.main()
