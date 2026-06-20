"""Automazione stampa etichette su GLS Web Labeling (Playwright).

Selettori ricavati da una sessione ``playwright codegen`` sul portale
``https://weblabeling.gls-italy.com/``.

Struttura pagina:
- Login dentro iframe ``mainFrameLogin`` (#Sede, #UserName, #Password, bottone "Log In").
- Dopo il login, il menu e il form vivono in iframe annidati:
  ``mainFrameLogin`` -> ``mainFrame``.

La funzione principale :func:`create_gls_label` apre il browser, fa login,
compila una "Nuova spedizione nazionale" (o estero) e clicca "Inserisci".
Il numero spedizione (tracking) viene raccolto best-effort dai dialog/markup
e va verificato con un primo run reale (vedi :data:`TRACKING_PATTERNS`).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from tiktok_shopify_reconcile.shipping import GlsConfig

_log = logging.getLogger(__name__)

GLS_URL = "https://weblabeling.gls-italy.com/"

# Voci di menu (link) per tipo spedizione.
NAV_NATIONAL = "Nuova spedizione nazionale"
NAV_INTERNATIONAL = "Nuova spedizione internazionale"

# Mappa campo DB -> selettore CSS nel form (iframe mainFrame), flusso nazionale.
FORM_SELECTORS: dict[str, str] = {
    "recipient_name": "#txtDestNominativo",
    "province": "#txtDestProvincia",
    "city": "#txtDestLocalita",
    "address": "#txtDestIndirizzo",
    "bda_ddt": "#txtBDA",
    "colli": "#txtColli",
    "peso_reale_kg": "#txtPeso",
    "peso_volume": "#txtPesoVolume",
}

# Campi senza id stabile: individuati per ruolo/etichetta (accessible name parziale).
ZIP_FIELD_LABEL = "Codice di avviamento postale"
EMAIL_FIELD_LABEL = "Indirizzi Email separati da"
NOTE_FIELD_LABEL = "Note stampate sul segnacollo"

SUBMIT_BUTTON = "Inserisci"

# Pattern per estrarre il numero spedizione dal testo del popup finale.
TRACKING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"spedizione[^0-9]{0,20}(\d{8,})", re.IGNORECASE),
    re.compile(r"\b(\d{10,14})\b"),
)


@dataclass
class ShipmentResult:
    success: bool
    tracking_number: str | None = None
    raw_messages: list[str] = field(default_factory=list)
    error: str | None = None


def _extract_tracking(messages: list[str]) -> str | None:
    for msg in messages:
        for pat in TRACKING_PATTERNS:
            m = pat.search(msg or "")
            if m:
                return m.group(1)
    return None


def _login(page, login_frame, config: GlsConfig) -> None:
    # La sequenza replica il codegen: Sede + Tab (attiva il portale), poi utente/password.
    sede = login_frame.locator("#Sede")
    sede.wait_for(state="visible")
    sede.click()
    sede.fill(config.sede)
    sede.press("Tab")
    page.wait_for_timeout(600)

    user = login_frame.locator("#UserName")
    user.click()
    user.fill(config.user)
    page.wait_for_timeout(200)

    pwd = login_frame.locator("#Password")
    pwd.click()
    pwd.fill(config.password)
    page.wait_for_timeout(200)

    login_frame.get_by_role("button", name="Log In").click()
    page.wait_for_timeout(1500)


def _type_field(page, locator, value: str, *, tab: bool = True, pause_ms: int = 350) -> bool:
    """Click + fill + (Tab) + pausa, attendendo che il campo sia pronto."""
    try:
        locator.wait_for(state="visible", timeout=8000)
        locator.click()
        locator.fill("")
        locator.fill(value)
        if tab:
            locator.press("Tab")
        page.wait_for_timeout(pause_ms)
        return True
    except Exception:
        return False


def _fill_national_form(page, form_frame, row: dict[str, object]) -> list[str]:
    """Compila il form. Ritorna l'elenco dei campi non compilati (per diagnostica)."""

    def _val(key: str) -> str:
        v = row.get(key)
        return "" if v is None else str(v)

    # Attende che il form sia caricato (primo campo visibile).
    try:
        form_frame.locator("#txtDestNominativo").wait_for(state="visible", timeout=15000)
    except Exception:
        return ["__form_non_caricato__"]

    # Ordine importante: Provincia prima di Città/CAP (innesca i controlli del portale).
    ordered: list[tuple[str, str]] = [
        ("recipient_name", FORM_SELECTORS["recipient_name"]),
        ("province", FORM_SELECTORS["province"]),
        ("city", FORM_SELECTORS["city"]),
        ("address", FORM_SELECTORS["address"]),
        ("bda_ddt", FORM_SELECTORS["bda_ddt"]),
        ("colli", FORM_SELECTORS["colli"]),
        ("peso_reale_kg", FORM_SELECTORS["peso_reale_kg"]),
        ("peso_volume", FORM_SELECTORS["peso_volume"]),
    ]
    missing: list[str] = []
    for field_key, selector in ordered:
        value = _val(field_key)
        if value == "":
            continue
        if not _type_field(page, form_frame.locator(selector), value):
            missing.append(field_key)

    zip_val = _val("zip")
    if zip_val and not _type_field(
        page, form_frame.get_by_role("textbox", name=ZIP_FIELD_LABEL), zip_val
    ):
        missing.append("zip")

    email_val = _val("recipient_email")
    if email_val and not _type_field(
        page, form_frame.get_by_role("textbox", name=EMAIL_FIELD_LABEL), email_val, tab=False
    ):
        missing.append("recipient_email")

    note_val = _val("note")
    if note_val and not _type_field(
        page, form_frame.get_by_role("textbox", name=NOTE_FIELD_LABEL), note_val[:50], tab=False
    ):
        missing.append("note")

    if missing:
        _log.warning("Campi GLS non compilati: %s", ", ".join(missing))
    return missing


def create_gls_label(
    row: dict[str, object],
    config: GlsConfig,
    *,
    headless: bool = True,
    slow_mo_ms: int = 0,
    submit: bool = True,
    timeout_ms: int = 30000,
) -> ShipmentResult:
    """Crea una spedizione su GLS Web Labeling per una riga ``shipping``.

    ``submit=False`` compila il form senza cliccare "Inserisci" (test/anteprima).
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return ShipmentResult(
            success=False,
            error="Playwright non installato. Esegui: pip install -e \".[shipping]\" "
            "&& python -m playwright install chromium",
        )

    if not config.user or not config.password:
        return ShipmentResult(success=False, error="Credenziali GLS mancanti in .env (GLS_USER/GLS_PASSWORD).")

    is_international = bool(row.get("is_international"))
    messages: list[str] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless, slow_mo=slow_mo_ms)
        context = browser.new_context()
        page = context.new_page()
        page.set_default_timeout(timeout_ms)

        def _on_dialog(dialog):
            messages.append(dialog.message)
            try:
                dialog.accept()
            except Exception:
                try:
                    dialog.dismiss()
                except Exception:
                    pass

        page.on("dialog", _on_dialog)

        try:
            page.goto(GLS_URL)
            login_frame = page.frame_locator("iframe[name='mainFrameLogin']")
            _login(page, login_frame, config)

            nav_name = NAV_INTERNATIONAL if is_international else NAV_NATIONAL
            login_frame.get_by_role("link", name=nav_name).click()

            form_frame = login_frame.frame_locator("iframe[name='mainFrame']")
            missing = _fill_national_form(page, form_frame, row)
            if missing:
                messages.append("Campi non compilati: " + ", ".join(missing))

            if not submit:
                return ShipmentResult(
                    success=not missing,
                    raw_messages=messages,
                    error=("Campi non compilati: " + ", ".join(missing)) if missing else None,
                )

            form_frame.get_by_role("button", name=SUBMIT_BUTTON).click()
            page.wait_for_timeout(2500)

            # Raccoglie testo dei frame per cercare il numero spedizione.
            try:
                body_text = form_frame.locator("body").inner_text(timeout=5000)
                if body_text:
                    messages.append(body_text)
            except Exception:
                pass

            tracking = _extract_tracking(messages)
            return ShipmentResult(
                success=True,
                tracking_number=tracking,
                raw_messages=messages,
            )
        except Exception as e:
            _log.exception("create_gls_label failed")
            return ShipmentResult(success=False, raw_messages=messages, error=str(e))
        finally:
            context.close()
            browser.close()
