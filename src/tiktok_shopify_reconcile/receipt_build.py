from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import date

# Codice prodotto tra parentesi nel nome export (es. «Maschera (HC-MCC-1)»).
_TRAILING_SKU_IN_NAME = re.compile(r"\s*\([A-Za-z0-9][A-Za-z0-9\-_/]{1,40}\)\s*$")

VAT_RATE_PCT = 22
VAT_FACTOR = 1.0 + VAT_RATE_PCT / 100.0
RECEIPT_FORMAT_FROM_YEAR = 2026

# Testo regime forfettario in calce alle ricevute/fatture (NIXXIS).
FORFETTARIO_FOOTER_IT = (
    "Operazione non soggetta ad IVA ai sensi dell'art. 1, commi da 54 a 89, "
    "della Legge n. 190/2014 così come modificato dalla Legge n. 208/2015. "
    "Si richiede la non applicazione della ritenuta alla fonte a titolo d'acconto "
    "ai sensi dell'art. 1 comma 67 della Legge n. 190/2014. "
    "Imposta di bollo da 2 euro assolta sull'originale per importi superiori a 77,47 euro. "
    "Operazione non costituisce cessione intracomunitaria"
)


@dataclass(frozen=True)
class IssuerInfo:
    legal_name: str
    address_line: str
    city_line: str
    email: str
    vat_number: str
    payment_term: str
    bank_name: str
    bank_account: str
    bank_branch: str
    bank_iban: str
    bank_bic: str
    footer_legal: str


DEFAULT_ISSUER = IssuerInfo(
    legal_name="NIXXIS S.r.l",
    address_line="Via degli Artificieri 41",
    city_line="00143 Roma",
    email="amministrazione@nixxis.it",
    vat_number="12197031003",
    payment_term="AVVENUTO",
    bank_name="BANCA SELLA",
    bank_account="F85285836675",
    bank_branch="VIALE JONIO 7, ROMA",
    bank_iban="IT58J0326803207052858366750",
    bank_bic="SELBIT2B",
    footer_legal=(
        "NIXXIS Società a responsabilità limitata s.r.l. - Capitale di 10000 Euro - R.E.A.: RM-1357236"
    ),
)


@dataclass(frozen=True)
class ReceiptText:
    """Etichette della ricevuta in una lingua (IT/EN)."""

    meta_receipt: str
    meta_date: str
    meta_paid_with: str
    meta_order: str
    meta_regiva_ref: str
    party_from: str
    party_billed_to: str
    issuer_email_label: str
    vat_label: str
    col_description: str
    col_vat_pct: str
    col_unit_price: str
    col_qty: str
    col_line_total: str
    col_net: str
    total_net: str
    total_vat: str
    total_gross: str
    payment_term_label: str
    payment_term_value: str
    due_date_label: str
    marketplace_note: str
    bank_intro: str
    bank_name_label: str
    bank_account_label: str
    bank_branch_label: str
    bank_iban_label: str
    bank_bic_label: str
    discount_word: str
    shipping_word: str
    order_total_word: str
    col_total: str


RECEIPT_TEXT_IT = ReceiptText(
    meta_receipt="Ricevuta :",
    meta_date="Data :",
    meta_paid_with="Pagato con :",
    meta_order="Ordine",
    meta_regiva_ref="Rif. ricevuta :",
    party_from="Da:",
    party_billed_to="Ricevuta a:",
    issuer_email_label="Email",
    vat_label="P.IVA",
    col_description="Descrizione",
    col_vat_pct="IVA %",
    col_unit_price="P.U. €",
    col_qty="QTA",
    col_line_total="Totale riga €",
    col_net="Imponibile €",
    total_net="Totale imponibile €",
    total_vat="Totale IVA",
    total_gross="Totale (IVA inclusa)",
    payment_term_label="Termine di pagamento:",
    payment_term_value="AVVENUTO",
    due_date_label="Data di scadenza:",
    marketplace_note="Incasso tramite piattaforma di pagamento (cliente finale).",
    bank_intro="Pagamento tramite bonifico sul seguente C. C. bancario:",
    bank_name_label="Banca",
    bank_account_label="Numero di conto",
    bank_branch_label="Domiciliazione",
    bank_iban_label="Codice IBAN",
    bank_bic_label="Codice BIC/SWIFT",
    discount_word="sconto",
    shipping_word="Spedizione",
    order_total_word="Ordine (totale)",
    col_total="Totale €",
)

RECEIPT_TEXT_EN = ReceiptText(
    meta_receipt="Receipt:",
    meta_date="Date:",
    meta_paid_with="Paid with:",
    meta_order="Order",
    meta_regiva_ref="Receipt ref. :",
    party_from="From:",
    party_billed_to="Billed to:",
    issuer_email_label="Email",
    vat_label="VAT No.",
    col_description="Description",
    col_vat_pct="VAT %",
    col_unit_price="Unit price €",
    col_qty="Qty",
    col_line_total="Line total €",
    col_net="Net €",
    total_net="Total net €",
    total_vat="Total VAT",
    total_gross="Total Value",
    payment_term_label="Payment term:",
    payment_term_value="PAID",
    due_date_label="Due date:",
    marketplace_note="Collected via payment platform (end customer).",
    bank_intro="Payment by bank transfer to the following bank account:",
    bank_name_label="Bank",
    bank_account_label="Account number",
    bank_branch_label="Branch",
    bank_iban_label="IBAN",
    bank_bic_label="BIC/SWIFT",
    discount_word="discount",
    shipping_word="Shipment",
    order_total_word="Order (total)",
    col_total="Total €",
)


# Stati membri UE (ISO2): per gli extra-UE la ricevuta è senza IVA (export).
_EU_ISO2 = {
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR",
    "HU", "IE", "IT", "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK",
    "SI", "ES", "SE",
}

# Nomi paese comuni (IT/EN) -> ISO2, per i valori non già in codice.
_COUNTRY_NAME_TO_ISO2 = {
    "italia": "IT", "italy": "IT",
    "austria": "AT",
    "belgio": "BE", "belgium": "BE",
    "bulgaria": "BG",
    "croazia": "HR", "croatia": "HR",
    "cipro": "CY", "cyprus": "CY",
    "repubblica ceca": "CZ", "czechia": "CZ", "czech republic": "CZ",
    "danimarca": "DK", "denmark": "DK",
    "estonia": "EE",
    "finlandia": "FI", "finland": "FI",
    "francia": "FR", "france": "FR",
    "germania": "DE", "germany": "DE", "deutschland": "DE",
    "grecia": "GR", "greece": "GR",
    "ungheria": "HU", "hungary": "HU",
    "irlanda": "IE", "ireland": "IE",
    "lettonia": "LV", "latvia": "LV",
    "lituania": "LT", "lithuania": "LT",
    "lussemburgo": "LU", "luxembourg": "LU",
    "malta": "MT",
    "paesi bassi": "NL", "olanda": "NL", "netherlands": "NL",
    "polonia": "PL", "poland": "PL",
    "portogallo": "PT", "portugal": "PT",
    "romania": "RO",
    "slovacchia": "SK", "slovakia": "SK",
    "slovenia": "SI",
    "spagna": "ES", "spain": "ES", "españa": "ES",
    "svezia": "SE", "sweden": "SE",
    "svizzera": "CH", "switzerland": "CH", "suisse": "CH",
    "regno unito": "GB", "united kingdom": "GB", "uk": "GB",
    "stati uniti": "US", "united states": "US", "usa": "US",
}


def _country_iso2(country: object) -> str:
    c = str(country or "").strip().lower()
    if not c:
        return ""
    if len(c) == 2:
        return c.upper()
    return _COUNTRY_NAME_TO_ISO2.get(c, "")


def country_iso2(country: object) -> str:
    """Codice paese ISO2 (es. ``CH``, ``IT``) da valore Shopify/export."""
    return _country_iso2(country)


def is_eu_country(country: object) -> bool:
    """True se il paese è uno stato membro UE.

    Paese vuoto/non indicato = Italia (UE). Un paese valorizzato ma non
    riconosciuto come UE è considerato extra-UE (ricevuta senza IVA).
    """
    if not str(country or "").strip():
        return True
    return _country_iso2(country) in _EU_ISO2


def receipt_language_for_country(country: object) -> str:
    """Lingua ricevuta dal paese di fatturazione: ``it`` per l'Italia, ``en`` altrove."""
    c = str(country or "").strip().lower()
    if not c:
        return "it"
    italy_aliases = {"it", "ita", "italia", "italy", "italie", "italien"}
    return "it" if c in italy_aliases else "en"


def is_switzerland(country: object) -> bool:
    """True se fatturazione verso Svizzera (ricevuta in inglese con etichetta Invoice)."""
    return country_iso2(country) == "CH"


def receipt_text(
    lang: str,
    *,
    country: object = None,
    document_kind: str = "receipt",
) -> ReceiptText:
    base = RECEIPT_TEXT_EN if str(lang).strip().lower() == "en" else RECEIPT_TEXT_IT
    if document_kind == "invoice":
        if str(lang).strip().lower() == "en":
            base = replace(base, meta_receipt="Invoice:", party_billed_to="Invoice to:")
        else:
            base = replace(base, meta_receipt="Fattura :", party_billed_to="Fattura a:")
    elif is_switzerland(country):
        return replace(base, meta_receipt="Invoice:")
    return base


@dataclass
class ReceiptLine:
    description: str
    vat_pct: int
    unit_net: float
    quantity: float
    line_net: float
    unit_gross: float = 0.0
    line_gross: float = 0.0


def format_customer_block(
    *,
    customer_name: str,
    billing_company: str | None = None,
    billing_address1: str | None = None,
    billing_address2: str | None = None,
    billing_city: str | None = None,
    billing_zip: str | None = None,
    billing_province: str | None = None,
    billing_country: str | None = None,
    billing_phone: str | None = None,
) -> list[str]:
    """Righe HTML/plain per blocco «Ricevuta a»."""
    lines: list[str] = []
    name = (customer_name or "").strip()
    if name:
        lines.append(name)
    company = (billing_company or "").strip()
    if company and company != name:
        lines.append(company)
    addr1 = (billing_address1 or "").strip()
    if addr1:
        lines.append(addr1)
    addr2 = (billing_address2 or "").strip()
    if addr2:
        lines.append(addr2)
    city = (billing_city or "").strip()
    prov = (billing_province or "").strip()
    zip_c = (billing_zip or "").strip()
    locality = " ".join(p for p in (zip_c, city, prov) if p)
    if locality:
        lines.append(locality)
    country = (billing_country or "").strip()
    if country:
        lines.append(country)
    phone = (billing_phone or "").strip()
    if phone:
        lines.append(f"Tel : {phone}")
    if not lines:
        lines.append("—")
    return lines


def format_invoice_customer_block(
    *,
    company_name: str,
    street: str,
    city: str,
    cap: str,
    province: str | None = None,
) -> list[str]:
    """Righe per blocco «Fattura a» (CAP città provincia, es. 00143 Roma RM)."""
    lines: list[str] = []
    name = (company_name or "").strip()
    if name:
        lines.append(name)
    addr = (street or "").strip()
    if addr:
        lines.append(addr)
    zip_c = (cap or "").strip()
    city_s = (city or "").strip()
    prov = (province or "").strip()
    locality = " ".join(p for p in (zip_c, city_s, prov) if p)
    if locality:
        lines.append(locality)
    if not lines:
        lines.append("—")
    return lines


@dataclass
class ReceiptDocument:
    shopify_order_id: int
    order_label: str
    order_date_iso: str
    order_date_display: str
    customer_name: str
    customer_lines: list[str]
    regiva_number: int
    regiva_year: int
    lines: list[ReceiptLine] = field(default_factory=list)
    total_net: float = 0.0
    total_vat: float = 0.0
    total_gross: float = 0.0
    payment_display: str = ""
    lang: str = "it"
    billing_country: str | None = None
    show_vat: bool = True
    document_kind: str = "receipt"
    customer_vat: str | None = None
    customer_pec: str | None = None
    customer_codice_univoco: str | None = None
    document_number_display: str | None = None
    issuer: IssuerInfo = field(default_factory=lambda: DEFAULT_ISSUER)


def gross_to_net_and_vat(gross: float) -> tuple[float, float]:
    """Importo lordo (IVA inclusa) → imponibile e IVA al 22%."""
    if gross == 0:
        return 0.0, 0.0
    net = round(gross / VAT_FACTOR, 2)
    vat = round(gross - net, 2)
    return net, vat


def _parse_float(val: object) -> float | None:
    if val is None:
        return None
    s = str(val).strip().replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_qty(val: object) -> float:
    q = _parse_float(val)
    if q is None or q <= 0:
        return 1.0
    return q


def _iso_to_display(iso: str) -> str:
    """YYYY-MM-DD → DD/MM/YYYY."""
    if len(iso) >= 10 and iso[4] == "-" and iso[7] == "-":
        y, m, d = iso[:10].split("-")
        return f"{d}/{m}/{y}"
    return iso


def format_payment_channel(
    payment_method: object,
    *,
    tiktok_order_id: object = None,
) -> str:
    """
    Canale di pagamento per la ricevuta (Shopify, TikTok, Klarna, PayPal, …).
    Più metodi nel CSV/API sono uniti con « + ».
    """
    raw = str(payment_method or "").strip()
    low = raw.lower()
    tid = str(tiktok_order_id or "").strip()
    found: list[str] = []

    def add(label: str) -> None:
        if label not in found:
            found.append(label)

    if tid or "tiktok" in low:
        add("TikTok Shop")
    if "klarna" in low:
        add("Klarna")
    if "paypal" in low:
        add("PayPal")
    if "shopify payments" in low or low == "shopify_payments" or "shopify payments" in raw:
        add("Shopify Payments")
    if low in ("manual",) or low.strip() == "manual":
        add("Shopify")
    if "cod" in low or "cash on delivery" in low:
        add("Contrassegno")
    if "bank deposit" in low:
        add("Bonifico")
    if "gift_card" in low or "gift card" in low:
        add("Gift card")

    if not found and raw:
        return raw
    return " + ".join(found) if found else "—"


def clean_product_name(name: object) -> str:
    """Nome articolo senza codice tra parentesi finale."""
    n = " ".join(str(name or "").split())
    while n:
        m = _TRAILING_SKU_IN_NAME.search(n)
        if not m:
            break
        n = n[: m.start()].strip()
    return n or "Articolo"


def dedupe_line_rows_by_index(
    rows: list[tuple[object, ...]],
) -> list[tuple[str | None, str | None, str | None]]:
    """
    Import CSV/API duplica spesso ogni riga articolo (es. 18.9 e 18.90).
    Una voce per ``line_index`` (o nome+prezzo se indice assente).
    """
    by_key: dict[str, tuple[str | None, str | None, str | None]] = {}
    seq = 0
    for row in rows:
        if len(row) >= 4:
            idx_raw, qty, name, price = row[0], row[1], row[2], row[3]
            try:
                key = f"idx:{int(idx_raw)}"  # type: ignore[arg-type]
            except (TypeError, ValueError):
                key = f"seq:{seq}"
        else:
            qty, name, price = row[0], row[1], row[2]
            key = f"seq:{seq}"
        seq += 1
        candidate = (qty, name, price)
        prev = by_key.get(key)
        if prev is None:
            by_key[key] = candidate
            continue
        prev_p = _parse_float(prev[2])
        new_p = _parse_float(price)
        if prev_p is not None and new_p is not None and abs(prev_p - new_p) < 0.02:
            continue
        if len(str(price or "")) > len(str(prev[2] or "")):
            by_key[key] = candidate
    order_keys = sorted(
        by_key,
        key=lambda k: (0, int(k.split(":")[1])) if k.startswith("idx:") else (1, k),
    )
    return [by_key[k] for k in order_keys]


def count_order_line_items(conn: sqlite3.Connection, shopify_order_id: int) -> int:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_order_line_items'",
    )
    if cur.fetchone() is None:
        return 0
    row = conn.execute(
        """
        SELECT COUNT(DISTINCT line_index)
        FROM shopify_order_line_items
        WHERE shopify_order_id = ?
        """,
        (shopify_order_id,),
    ).fetchone()
    return int(row[0]) if row else 0


def should_use_detailed_receipt(
    conn: sqlite3.Connection,
    shopify_order_id: int,
    order_year: int,
) -> bool:
    """PDF tabellare con righe se anno >= 2026 oppure ci sono righe articolo in DB."""
    if order_year >= RECEIPT_FORMAT_FROM_YEAR:
        return True
    return count_order_line_items(conn, shopify_order_id) > 0


def order_year_and_iso(
    order_date: object,
    paid_at: object,
    order_created_at: object,
) -> tuple[int, str]:
    for raw in (order_date, paid_at, order_created_at):
        if raw is None:
            continue
        s = str(raw).strip()
        if len(s) >= 10 and s[4] == "-" and s[7] == "-":
            iso = s[:10]
            return int(iso[:4]), iso
    today = date.today()
    return today.year, today.isoformat()


def build_receipt_lines(
    *,
    line_items: list[tuple[str | None, str | None, str | None]],
    discount_amount: float | None,
    discount_code: str | None,
    shipping_amount: float | None,
    shipping_method: str | None,
    lang: str = "it",
) -> list[ReceiptLine]:
    """Costruisce righe prodotto + sconto + spedizione (importi lordi → netti 22%)."""
    text = receipt_text(lang)
    out: list[ReceiptLine] = []

    for qty_raw, name_raw, price_raw in line_items:
        name = clean_product_name(name_raw)
        qty = _parse_qty(qty_raw)
        unit_gross = _parse_float(price_raw)
        if unit_gross is None:
            continue
        line_gross = round(unit_gross * qty, 2)
        line_net, _ = gross_to_net_and_vat(line_gross)
        unit_net = round(line_net / qty, 2) if qty else line_net
        out.append(
            ReceiptLine(
                description=name,
                vat_pct=VAT_RATE_PCT,
                unit_net=unit_net,
                quantity=qty,
                line_net=line_net,
                unit_gross=unit_gross,
                line_gross=line_gross,
            )
        )

    disc_gross = discount_amount if discount_amount and discount_amount > 0 else 0.0
    if disc_gross > 0:
        disc_net, _ = gross_to_net_and_vat(disc_gross)
        label = text.discount_word
        if discount_code and str(discount_code).strip():
            label = f"{text.discount_word} ({discount_code.strip()})"
        out.append(
            ReceiptLine(
                description=label,
                vat_pct=VAT_RATE_PCT,
                unit_net=disc_net,
                quantity=1.0,
                line_net=-disc_net,
                unit_gross=disc_gross,
                line_gross=-disc_gross,
            )
        )

    ship_gross = shipping_amount if shipping_amount and shipping_amount > 0 else 0.0
    if ship_gross > 0:
        ship_net, _ = gross_to_net_and_vat(ship_gross)
        method = (shipping_method or "").strip()
        # Shopify "Economy" → etichetta documento generica (Shipment / Spedizione).
        if not method or method.casefold() == "economy":
            desc = text.shipping_word
        else:
            desc = method
        out.append(
            ReceiptLine(
                description=desc,
                vat_pct=VAT_RATE_PCT,
                unit_net=ship_net,
                quantity=1.0,
                line_net=ship_net,
                unit_gross=ship_gross,
                line_gross=ship_gross,
            )
        )

    return out


def summarize_lines(lines: list[ReceiptLine]) -> tuple[float, float, float]:
    total_net = round(sum(ln.line_net for ln in lines), 2)
    total_gross = round(sum(ln.line_net * VAT_FACTOR for ln in lines), 2)
    total_vat = round(total_gross - total_net, 2)
    return total_net, total_vat, total_gross


def load_receipt_document(
    conn: sqlite3.Connection,
    shopify_order_id: int,
    *,
    regiva_number: int,
    regiva_year: int,
) -> ReceiptDocument:
    row = conn.execute(
        """
        SELECT shopify_order_id, order_name, customer_name, total_sales,
               order_date, paid_at, order_created_at,
               discount_amount, discount_code, shipping_amount, shipping_method,
               payment_method, tiktok_order_id,
               billing_company, billing_address1, billing_address2,
               billing_city, billing_zip, billing_province, billing_country,
               billing_phone
        FROM shopify_orders
        WHERE shopify_order_id = ?
        """,
        (shopify_order_id,),
    ).fetchone()
    if not row:
        raise ValueError(f"Ordine Shopify {shopify_order_id} non trovato")

    (
        _oid,
        order_name,
        customer_name,
        total_sales,
        order_date,
        paid_at,
        order_created_at,
        discount_amount,
        discount_code,
        shipping_amount,
        shipping_method,
        payment_method,
        tiktok_order_id,
        billing_company,
        billing_address1,
        billing_address2,
        billing_city,
        billing_zip,
        billing_province,
        billing_country,
        billing_phone,
    ) = row

    cust_lines = format_customer_block(
        customer_name=str(customer_name or ""),
        billing_company=billing_company,
        billing_address1=billing_address1,
        billing_address2=billing_address2,
        billing_city=billing_city,
        billing_zip=billing_zip,
        billing_province=billing_province,
        billing_country=billing_country,
        billing_phone=billing_phone,
    )

    lang = receipt_language_for_country(billing_country)
    show_vat = is_eu_country(billing_country)

    y, iso = order_year_and_iso(order_date, paid_at, order_created_at)
    if regiva_year != y:
        y = regiva_year

    li_cols = {
        r[1] for r in conn.execute("PRAGMA table_info(shopify_order_line_items)").fetchall()
    }
    idx_sel = "line_index, " if "line_index" in li_cols else ""
    line_rows = conn.execute(
        f"""
        SELECT {idx_sel}lineitem_quantity, lineitem_name, lineitem_price
        FROM shopify_order_line_items
        WHERE shopify_order_id = ?
        ORDER BY line_index, lineitem_price
        """,
        (shopify_order_id,),
    ).fetchall()
    line_items = dedupe_line_rows_by_index(line_rows)

    lines = build_receipt_lines(
        line_items=line_items,
        discount_amount=_parse_float(discount_amount),
        discount_code=discount_code,
        shipping_amount=_parse_float(shipping_amount),
        shipping_method=shipping_method,
        lang=lang,
    )

    if not lines:
        gross = float(total_sales) if total_sales is not None else 0.0
        net, vat_part = gross_to_net_and_vat(gross)
        lines = [
            ReceiptLine(
                description=receipt_text(lang).order_total_word,
                vat_pct=VAT_RATE_PCT,
                unit_net=net,
                quantity=1.0,
                line_net=net,
            )
        ]
        total_net, total_vat, total_gross = net, vat_part, gross
    else:
        total_net, total_vat, total_gross = summarize_lines(lines)

    order_gross = _parse_float(total_sales)
    if order_gross is not None and order_gross > 0:
        if abs(total_gross - order_gross) > 0.05:
            total_gross = round(order_gross, 2)
            total_net, total_vat = gross_to_net_and_vat(total_gross)

    payment_display = format_payment_channel(
        payment_method, tiktok_order_id=tiktok_order_id
    )

    on = str(order_name) if order_name else f"#{shopify_order_id}"

    return ReceiptDocument(
        shopify_order_id=shopify_order_id,
        order_label=on,
        order_date_iso=iso,
        order_date_display=_iso_to_display(iso),
        customer_name=str(customer_name or "").strip(),
        customer_lines=cust_lines,
        regiva_number=regiva_number,
        regiva_year=y,
        lines=lines,
        total_net=total_net,
        total_vat=total_vat,
        total_gross=total_gross,
        payment_display=payment_display,
        lang=lang,
        billing_country=str(billing_country).strip() if billing_country else None,
        show_vat=show_vat,
    )


def uses_detailed_receipt_format(order_year: int) -> bool:
    return order_year >= RECEIPT_FORMAT_FROM_YEAR


def format_invoice_regiva_reference(regiva_number: int, regiva_year: int) -> str:
    """Riferimento ricevuta REGIVA su fattura (es. ``608/2026``)."""
    return f"{regiva_number}/{regiva_year}"
