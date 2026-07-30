"""Gestione etichette di spedizione (GLS Web Labeling).

Fasi 1-3: estrazione dati dall'ordine Shopify, persistenza in tabella ``shipping``,
stati ``bozza`` -> ``validata`` -> ``stampata``.
La stampa automatizzata (Playwright sul portale GLS) è opzionale; il writeback tracking
su Shopify avviene in ``shipping_shopify`` dopo la creazione etichetta MU162.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from tiktok_shopify_reconcile.receipt_build import country_iso2, is_eu_country
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

GLS_ZONE_NATIONAL = "national"
GLS_ZONE_CEE = "cee"
GLS_ZONE_EXTRA_CEE = "extra_cee"

STATUS_DRAFT = "bozza"
STATUS_VALIDATED = "validata"
STATUS_PRINTED = "stampata"

# Default precaricati nella form (spec punto 12). Il BDA/DDT è preso dall'ordine.
DEFAULT_COLLI = 1
DEFAULT_PESO_REALE_KG = 1.0
DEFAULT_PESO_VOLUME = 1.0

# Campi editabili della form (oltre a stato/tracking gestiti a parte).
FORM_FIELDS: tuple[str, ...] = (
    "recipient_name",
    "recipient_email",
    "recipient_phone",
    "address",
    "city",
    "zip",
    "province",
    "country",
    "note",
    "colli",
    "bda_ddt",
    "peso_reale_kg",
    "peso_volume",
)


@dataclass(frozen=True)
class GlsConfig:
    """Credenziali e sede GLS Web Labeling (da .env, usate in fase 4)."""

    user: str
    password: str
    sede: str


def gls_config_from_env() -> GlsConfig:
    return GlsConfig(
        user=(os.environ.get("GLS_USER") or "").strip(),
        password=(os.environ.get("GLS_PASSWORD") or "").strip(),
        sede=(os.environ.get("GLS_SEDE") or "FS").strip() or "FS",
    )


@dataclass
class ShippingRow:
    id: int | None
    shopify_order_id: int
    order_name: str | None
    recipient_name: str | None
    recipient_email: str | None
    recipient_phone: str | None
    address: str | None
    city: str | None
    zip: str | None
    province: str | None
    country: str | None
    note: str | None
    colli: int
    bda_ddt: str | None
    peso_reale_kg: float
    peso_volume: float
    is_international: int
    status: str
    tracking_number: str | None
    pushed_to_shopify: int


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def is_international_country(country: str | None) -> bool:
    """True se il paese NON è Italia (spec punto 10/14)."""
    return gls_shipping_zone(country) != GLS_ZONE_NATIONAL


def gls_shipping_zone(country: str | None) -> str:
    """Zona GLS MU162: ``national`` (IT), ``cee`` (UE), ``extra_cee`` (fuori UE)."""
    iso = country_iso2(country)
    if not iso or iso == "IT":
        return GLS_ZONE_NATIONAL
    if is_eu_country(country):
        return GLS_ZONE_CEE
    return GLS_ZONE_EXTRA_CEE


def gls_zone_label(zone: str) -> str:
    labels = {
        GLS_ZONE_NATIONAL: "Italia",
        GLS_ZONE_CEE: "UE (CEE)",
        GLS_ZONE_EXTRA_CEE: "Extra-UE",
    }
    return labels.get(zone, zone)


def gls_country_code_for_provincia(country: str | None, province: str | None) -> str:
    """Codice stato per ``<Provincia>`` nelle spedizioni Parcel (CEE/extra-CEE)."""
    iso = country_iso2(country)
    if iso:
        return iso
    prov = (province or "").strip().upper()
    if len(prov) == 2:
        return prov
    return prov[:3]


def recipient_phone_from_order_fields(order: dict[str, object]) -> str | None:
    """Telefono destinatario: spedizione, poi fatturazione (GLS Parcel CEE/extra-CEE)."""
    for key in ("shipping_phone", "billing_phone"):
        v = order.get(key)
        if v is not None and str(v).strip():
            return str(v).strip()
    return None


def enrich_shipping_row_from_order(
    conn: sqlite3.Connection, row: dict[str, object]
) -> dict[str, object]:
    """Aggiunge total_sales, data ordine e telefono per etichette GLS internazionali."""
    out = dict(row)
    oid = out.get("shopify_order_id")
    if oid is None:
        return out
    cur = conn.execute(
        """
        SELECT total_sales, order_date, shipping_phone, billing_phone
        FROM shopify_orders WHERE shopify_order_id = ?
        """,
        (int(oid),),
    )
    order = cur.fetchone()
    if order is None:
        return out
    if out.get("total_sales") is None and order[0] is not None:
        out["total_sales"] = order[0]
    if not out.get("order_date") and order[1]:
        out["order_date"] = order[1]
    if not out.get("recipient_phone"):
        phone = recipient_phone_from_order_fields(
            {"shipping_phone": order[2], "billing_phone": order[3]}
        )
        if phone:
            out["recipient_phone"] = phone
    return out


def _compose_address(address1: object, address2: object) -> str:
    parts = [str(p).strip() for p in (address1, address2) if p and str(p).strip()]
    return ", ".join(parts)


def build_shipping_defaults(
    conn: sqlite3.Connection, shopify_order_id: int
) -> dict[str, object] | None:
    """Estrae i dati di spedizione dall'ordine Shopify e precarica i default."""
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'"
    )
    if cur.fetchone() is None:
        return None
    cur = conn.execute(
        "SELECT * FROM shopify_orders WHERE shopify_order_id = ?",
        (shopify_order_id,),
    )
    row = cur.fetchone()
    if row is None or cur.description is None:
        return None
    cols = [d[0] for d in cur.description]
    o = dict(zip(cols, row, strict=True))

    country = o.get("shipping_country")
    return {
        "shopify_order_id": shopify_order_id,
        "order_name": o.get("order_label") or o.get("order_name"),
        "order_date": o.get("order_date"),
        "total_sales": o.get("total_sales"),
        "recipient_name": o.get("shipping_name") or o.get("customer_name"),
        "recipient_email": o.get("customer_email"),
        "recipient_phone": recipient_phone_from_order_fields(o),
        "address": _compose_address(
            o.get("shipping_address1"), o.get("shipping_address2")
        ),
        "city": o.get("shipping_city"),
        "zip": o.get("shipping_zip"),
        "province": o.get("shipping_province"),
        "country": country,
        "note": o.get("customer_note"),
        "colli": DEFAULT_COLLI,
        "bda_ddt": o.get("order_label") or o.get("order_name"),
        "peso_reale_kg": DEFAULT_PESO_REALE_KG,
        "peso_volume": DEFAULT_PESO_VOLUME,
        "is_international": 1 if is_international_country(str(country) if country else None) else 0,
    }


def get_shipping_by_order(
    conn: sqlite3.Connection, shopify_order_id: int
) -> dict[str, object] | None:
    ensure_extended_schema(conn)
    cur = conn.execute(
        "SELECT * FROM shipping WHERE shopify_order_id = ?", (shopify_order_id,)
    )
    row = cur.fetchone()
    if row is None or cur.description is None:
        return None
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row, strict=True))


def get_shipping_by_id(conn: sqlite3.Connection, shipping_id: int) -> dict[str, object] | None:
    ensure_extended_schema(conn)
    cur = conn.execute("SELECT * FROM shipping WHERE id = ?", (shipping_id,))
    row = cur.fetchone()
    if row is None or cur.description is None:
        return None
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row, strict=True))


def list_shopify_orders_pending_shipping(
    conn: sqlite3.Connection,
    *,
    limit: int = 100,
    unfulfilled_only: bool = True,
    from_date: str | None = None,
    to_date: str | None = None,
) -> list[dict[str, object]]:
    """Ordini Shopify senza riga in ``shipping`` (punto 1 della spec etichette)."""
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'"
    )
    if cur.fetchone() is None:
        return []
    ensure_extended_schema(conn)
    where: list[str] = ["s.id IS NULL"]
    params: list[object] = []
    where.append(
        "TRIM(COALESCE(o.shipping_name, o.shipping_address1, '')) != ''"
    )
    if unfulfilled_only:
        where.append(
            "COALESCE(o.fulfillment_status, '') IN ('', 'unfulfilled', 'partial')"
        )
    if from_date and from_date.strip():
        where.append("o.order_date >= ?")
        params.append(from_date.strip()[:10])
    if to_date and to_date.strip():
        where.append("o.order_date <= ?")
        params.append(to_date.strip()[:10])
    sql = f"""
        SELECT o.shopify_order_id,
               COALESCE(o.order_label, o.order_name) AS order_name,
               o.order_date,
               COALESCE(o.shipping_name, o.customer_name) AS recipient_name,
               o.shipping_city AS city,
               o.shipping_province AS province,
               o.shipping_country AS country,
               o.fulfillment_status,
               o.total_sales
        FROM shopify_orders o
        LEFT JOIN shipping s ON s.shopify_order_id = o.shopify_order_id
        WHERE {" AND ".join(where)}
        ORDER BY (o.order_date IS NULL), o.order_date DESC, o.shopify_order_id DESC
        LIMIT ?
    """
    params.append(limit)
    cur = conn.execute(sql, params)
    cols = [d[0] for d in cur.description] if cur.description else []
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def list_shipping(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[str], list[tuple]]:
    ensure_extended_schema(conn)
    where = ""
    params: list[object] = []
    if status:
        where = "WHERE status = ?"
        params.append(status)
    cur = conn.execute(
        f"""
        SELECT id, shopify_order_id, order_name, recipient_name, city, province,
               country, colli, is_international, status, tracking_number,
               pushed_to_shopify, updated_at
        FROM shipping
        {where}
        ORDER BY updated_at DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, limit, offset],
    )
    cols = [d[0] for d in cur.description] if cur.description else []
    return cols, cur.fetchall()


def _coerce_int(value: object, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _coerce_float(value: object, default: float) -> float:
    try:
        return float(str(value).replace(",", ".").strip())
    except (TypeError, ValueError):
        return default


def save_shipping(
    conn: sqlite3.Connection,
    shopify_order_id: int,
    data: dict[str, object],
    *,
    order_name: str | None = None,
) -> int:
    """Inserisce o aggiorna l'etichetta per un ordine. Riporta lo stato a ``bozza``
    sui dati modificati (la validazione va rifatta). Ritorna l'id riga."""
    ensure_extended_schema(conn)
    now = _now_iso()
    colli = _coerce_int(data.get("colli"), DEFAULT_COLLI)
    peso_reale = _coerce_float(data.get("peso_reale_kg"), DEFAULT_PESO_REALE_KG)
    peso_vol = _coerce_float(data.get("peso_volume"), DEFAULT_PESO_VOLUME)
    country = str(data.get("country") or "").strip() or None
    is_intl = 1 if is_international_country(country) else 0

    def _s(key: str) -> str | None:
        v = data.get(key)
        return str(v).strip() if v is not None and str(v).strip() else None

    existing = get_shipping_by_order(conn, shopify_order_id)
    if existing is None:
        cur = conn.execute(
            """
            INSERT INTO shipping (
              shopify_order_id, order_name, recipient_name, recipient_email,
              recipient_phone, address, city, zip, province, country, note,
              colli, bda_ddt, peso_reale_kg, peso_volume, is_international,
              status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                shopify_order_id,
                order_name or _s("order_name"),
                _s("recipient_name"),
                _s("recipient_email"),
                _s("recipient_phone"),
                _s("address"),
                _s("city"),
                _s("zip"),
                _s("province"),
                country,
                _s("note"),
                colli,
                _s("bda_ddt"),
                peso_reale,
                peso_vol,
                is_intl,
                STATUS_DRAFT,
                now,
                now,
            ),
        )
        return int(cur.lastrowid)

    conn.execute(
        """
        UPDATE shipping SET
          order_name = ?, recipient_name = ?, recipient_email = ?,
          recipient_phone = ?, address = ?, city = ?, zip = ?, province = ?, country = ?, note = ?,
          colli = ?, bda_ddt = ?, peso_reale_kg = ?, peso_volume = ?,
          is_international = ?, status = ?, updated_at = ?
        WHERE shopify_order_id = ?
        """,
        (
            order_name or _s("order_name") or existing.get("order_name"),
            _s("recipient_name"),
            _s("recipient_email"),
            _s("recipient_phone"),
            _s("address"),
            _s("city"),
            _s("zip"),
            _s("province"),
            country,
            _s("note"),
            colli,
            _s("bda_ddt"),
            peso_reale,
            peso_vol,
            is_intl,
            STATUS_DRAFT,
            now,
            shopify_order_id,
        ),
    )
    return int(existing["id"])


def validate_shipping(conn: sqlite3.Connection, shipping_id: int) -> bool:
    """Marca l'etichetta come ``validata`` (pronta per la stampa)."""
    ensure_extended_schema(conn)
    cur = conn.execute(
        "UPDATE shipping SET status = ?, updated_at = ? WHERE id = ? AND status != ?",
        (STATUS_VALIDATED, _now_iso(), shipping_id, STATUS_PRINTED),
    )
    return cur.rowcount > 0


def set_tracking(
    conn: sqlite3.Connection,
    shipping_id: int,
    tracking_number: str,
    *,
    gls_contatore_progressivo: str | None = None,
) -> bool:
    """Salva il tracking dopo la stampa e marca ``stampata``."""
    ensure_extended_schema(conn)
    cur = conn.execute(
        """
        UPDATE shipping SET tracking_number = ?, gls_contatore_progressivo = ?,
          status = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            tracking_number.strip(),
            (gls_contatore_progressivo or "").strip() or None,
            STATUS_PRINTED,
            _now_iso(),
            shipping_id,
        ),
    )
    return cur.rowcount > 0


def list_printable(conn: sqlite3.Connection) -> list[dict[str, object]]:
    """Etichette validate ma non ancora stampate (spec punto 13, fase 4)."""
    ensure_extended_schema(conn)
    cur = conn.execute(
        "SELECT * FROM shipping WHERE status = ? ORDER BY id ASC",
        (STATUS_VALIDATED,),
    )
    cols = [d[0] for d in cur.description] if cur.description else []
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def delete_shipping(
    conn: sqlite3.Connection,
    shipping_id: int,
    *,
    try_gls_cancel: bool = True,
) -> tuple[bool, str]:
    """Elimina riga ``shipping``, PDF locale e (se possibile) annulla su GLS."""
    from tiktok_shopify_reconcile.gls_labelservice import (
        delete_sped,
        gls_labelservice_config_from_env,
        shipping_labels_dir,
    )

    ensure_extended_schema(conn)
    row = get_shipping_by_id(conn, shipping_id)
    if not row:
        return False, "Spedizione non trovata."

    notes: list[str] = []
    tracking = str(row.get("tracking_number") or "").strip()
    if try_gls_cancel and tracking:
        cfg = gls_labelservice_config_from_env()
        if cfg.is_ready:
            ok, msg = delete_sped(cfg, tracking)
            if ok:
                notes.append("Annullata su GLS.")
            else:
                notes.append(f"GLS non annullata: {msg}")

    pdf_path = shipping_labels_dir() / f"shipping_{shipping_id}.pdf"
    if pdf_path.is_file():
        try:
            pdf_path.unlink()
        except OSError as e:
            notes.append(f"PDF non rimosso: {e}")

    conn.execute("DELETE FROM shipping WHERE id = ?", (shipping_id,))
    from tiktok_shopify_reconcile.gls_monitor import remove_monitor_for_deleted_shipping

    remove_monitor_for_deleted_shipping(
        conn, shipping_id=shipping_id, tracking_number=tracking
    )
    label = row.get("order_name") or shipping_id
    base = f"Spedizione {label} eliminata dall'Hub."
    if notes:
        return True, base + " " + " ".join(notes)
    return True, base
