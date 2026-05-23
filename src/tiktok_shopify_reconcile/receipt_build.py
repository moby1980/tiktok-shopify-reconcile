from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date

VAT_RATE_PCT = 22
VAT_FACTOR = 1.0 + VAT_RATE_PCT / 100.0
RECEIPT_FORMAT_FROM_YEAR = 2026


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


@dataclass
class ReceiptLine:
    description: str
    vat_pct: int
    unit_net: float
    quantity: float
    line_net: float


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
) -> list[ReceiptLine]:
    """Costruisce righe prodotto + sconto + spedizione (importi lordi → netti 22%)."""
    out: list[ReceiptLine] = []

    for qty_raw, name_raw, price_raw in line_items:
        name = (name_raw or "").strip() or "Articolo"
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
            )
        )

    disc_gross = discount_amount if discount_amount and discount_amount > 0 else 0.0
    if disc_gross > 0:
        disc_net, _ = gross_to_net_and_vat(disc_gross)
        label = "sconto"
        if discount_code and str(discount_code).strip():
            label = f"sconto ({discount_code.strip()})"
        out.append(
            ReceiptLine(
                description=label,
                vat_pct=VAT_RATE_PCT,
                unit_net=disc_net,
                quantity=1.0,
                line_net=-disc_net,
            )
        )

    ship_gross = shipping_amount if shipping_amount and shipping_amount > 0 else 0.0
    if ship_gross > 0:
        ship_net, _ = gross_to_net_and_vat(ship_gross)
        desc = (shipping_method or "").strip() or "Spedizione"
        out.append(
            ReceiptLine(
                description=desc,
                vat_pct=VAT_RATE_PCT,
                unit_net=ship_net,
                quantity=1.0,
                line_net=ship_net,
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
               billing_company, billing_address1, billing_address2,
               billing_city, billing_zip, billing_province, billing_country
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
        billing_company,
        billing_address1,
        billing_address2,
        billing_city,
        billing_zip,
        billing_province,
        billing_country,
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
    )

    y, iso = order_year_and_iso(order_date, paid_at, order_created_at)
    if regiva_year != y:
        y = regiva_year

    line_rows = conn.execute(
        """
        SELECT lineitem_quantity, lineitem_name, lineitem_price
        FROM shopify_order_line_items
        WHERE shopify_order_id = ?
        ORDER BY line_index
        """,
        (shopify_order_id,),
    ).fetchall()

    lines = build_receipt_lines(
        line_items=line_rows,
        discount_amount=_parse_float(discount_amount),
        discount_code=discount_code,
        shipping_amount=_parse_float(shipping_amount),
        shipping_method=shipping_method,
    )

    if not lines:
        gross = float(total_sales) if total_sales is not None else 0.0
        net, vat_part = gross_to_net_and_vat(gross)
        lines = [
            ReceiptLine(
                description="Ordine (totale)",
                vat_pct=VAT_RATE_PCT,
                unit_net=net,
                quantity=1.0,
                line_net=net,
            )
        ]
        total_net, total_vat, total_gross = net, vat_part, gross
    else:
        total_net, total_vat, total_gross = summarize_lines(lines)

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
    )


def uses_detailed_receipt_format(order_year: int) -> bool:
    return order_year >= RECEIPT_FORMAT_FROM_YEAR
