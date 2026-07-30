"""Sincronizza spedizioni GLS e calcola alert (ritardo, giacenza, costo spedizione)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from tiktok_shopify_reconcile.gls_disagiati import (
    SHIPPING_COST_TOL,
    STANDARD_SHIPPING_EUR,
    lookup_disagiata,
)
from tiktok_shopify_reconcile.gls_labelservice import (
    GlsLabelServiceConfig,
    gls_labelservice_config_from_env,
    list_sped_on_gls,
)
from tiktok_shopify_reconcile.gls_track import fetch_track_by_numsped
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.shipping import STATUS_PRINTED

DEFAULT_EXPECTED_DAYS = 3


@dataclass
class GlsMonitorSyncSummary:
    gls_rows_seen: int = 0
    upserted: int = 0
    tracked: int = 0
    alerts: int = 0
    removed: int = 0
    errors: list[str] = field(default_factory=list)


def _iso_date(value: object) -> str | None:
    if not value:
        return None
    s = str(value).strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    if len(s) >= 10 and s[2] == "/" and s[5] == "/":
        try:
            d, m, y = s[:10].split("/")
            return f"{y}-{m}-{d}"
        except ValueError:
            return None
    return None


def _days_between(start: str | None, end: date | None = None) -> int | None:
    if not start:
        return None
    try:
        d0 = date.fromisoformat(start[:10])
    except ValueError:
        return None
    d1 = end or date.today()
    return max(0, (d1 - d0).days)


def _parse_gls_list_date(value: str) -> str | None:
    s = (value or "").strip()
    if not s:
        return None
    if len(s) >= 10 and s[2] == "/" and s[5] == "/":
        try:
            return datetime.strptime(s[:10], "%d/%m/%Y").strftime("%Y-%m-%d")
        except ValueError:
            pass
    return _iso_date(s)


def _match_shopify_from_ref(
    conn: sqlite3.Connection, ref: str, ddt: str
) -> tuple[int | None, int | None, str | None]:
    """Restituisce (shipping_id, shopify_order_id, order_name)."""
    candidates = [x.strip() for x in (ref, ddt) if x and x.strip()]
    for token in candidates:
        row = conn.execute(
            """
            SELECT s.id, s.shopify_order_id, s.order_name
            FROM shipping s
            WHERE s.bda_ddt = ? OR s.order_name = ? OR CAST(s.shopify_order_id AS TEXT) = ?
            LIMIT 1
            """,
            (token, token, token.lstrip("#")),
        ).fetchone()
        if row:
            return int(row[0]), int(row[1]), str(row[2] or "")
        if token.startswith("#"):
            row = conn.execute(
                """
                SELECT s.id, s.shopify_order_id, s.order_name
                FROM shipping s
                JOIN shopify_orders o ON o.shopify_order_id = s.shopify_order_id
                WHERE o.order_name = ? OR o.order_label = ?
                LIMIT 1
                """,
                (token, token),
            ).fetchone()
            if row:
                return int(row[0]), int(row[1]), str(row[2] or "")
    return None, None, None


def _shipping_amount(conn: sqlite3.Connection, shopify_order_id: int | None) -> float | None:
    if not shopify_order_id:
        return None
    row = conn.execute(
        "SELECT shipping_amount FROM shopify_orders WHERE shopify_order_id = ?",
        (shopify_order_id,),
    ).fetchone()
    if not row or row[0] is None:
        return None
    try:
        return float(row[0])
    except (TypeError, ValueError):
        return None


def _compute_alerts(
    *,
    track_status: str,
    days_in_transit: int | None,
    expected_days: int,
    is_disagiata: bool,
    shipping_amount: float | None,
    gls_close_status: str,
) -> list[str]:
    alerts: list[str] = []
    if track_status == "giacenza":
        alerts.append("giacenza")
    if track_status in ("in_transit", "preparation", "unknown") and days_in_transit is not None:
        if days_in_transit > expected_days:
            alerts.append("ritardo")
    if shipping_amount is not None:
        high = shipping_amount > STANDARD_SHIPPING_EUR + SHIPPING_COST_TOL
        if high and not is_disagiata:
            alerts.append("costo_sped_anomalo")
        if not high and is_disagiata and shipping_amount <= STANDARD_SHIPPING_EUR + SHIPPING_COST_TOL:
            alerts.append("costo_sped_basso_disagiata")
    if gls_close_status and "ATTESA" in gls_close_status.upper():
        alerts.append("da_chiudere_gls")
    return alerts


def _collect_gls_parcels(config: GlsLabelServiceConfig) -> list[dict[str, str]]:
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for stato in ("0", "1", None):
        for row in list_sped_on_gls(config, stato=stato):
            num = (row.get("NumSpedizione") or "").strip()
            if not num or num in seen:
                continue
            seen.add(num)
            row = dict(row)
            row["_stato_list"] = str(stato) if stato is not None else "1"
            out.append(row)
    return out


def _hub_parcels(conn: sqlite3.Connection) -> list[dict[str, object]]:
    rows = conn.execute(
        """
        SELECT id, shopify_order_id, order_name, tracking_number, updated_at,
               city, zip, province, status, recipient_name
        FROM shipping
        WHERE tracking_number IS NOT NULL AND TRIM(tracking_number) != ''
          AND status = ?
        """,
        (STATUS_PRINTED,),
    ).fetchall()
    out: list[dict[str, object]] = []
    for sid, soid, oname, track, upd, city, zip_, prov, status, rname in rows:
        out.append(
            {
                "NumSpedizione": str(track).strip(),
                "shipping_id": int(sid),
                "shopify_order_id": int(soid),
                "order_name": oname,
                "ship_date": _iso_date(upd),
                "CittaDestinatario": city,
                "ProvinciaDestinatario": prov,
                "DenominazioneDestinatario": rname,
                "zip": zip_,
                "_stato_list": "1",
                "StatoSpedizione": "",
            }
        )
    return out


def sync_gls_shipment_monitor(
    conn: sqlite3.Connection,
    *,
    fetch_tracking: bool = True,
    config: GlsLabelServiceConfig | None = None,
) -> GlsMonitorSyncSummary:
    ensure_extended_schema(conn)
    ensure_shopify_table(conn)
    config = config or gls_labelservice_config_from_env()
    summary = GlsMonitorSyncSummary()
    if not config.is_ready:
        summary.errors.append("MU162 non configurato")
        return summary

    merged: dict[str, dict[str, object]] = {}

    for row in _hub_parcels(conn):
        num = str(row["NumSpedizione"])
        merged[num] = row

    try:
        gls_rows = _collect_gls_parcels(config)
    except Exception as exc:
        summary.errors.append(str(exc))
        gls_rows = []
    summary.gls_rows_seen = len(gls_rows)

    for grow in gls_rows:
        num = (grow.get("NumSpedizione") or "").strip()
        if not num or num not in merged:
            continue
        sid, soid, oname = _match_shopify_from_ref(
            conn, str(grow.get("RiferimentiCliente") or ""), str(grow.get("Ddt") or "")
        )
        base = merged[num]
        merged[num] = {
            **grow,
            "shipping_id": base.get("shipping_id") or sid,
            "shopify_order_id": base.get("shopify_order_id") or soid,
            "order_name": base.get("order_name") or oname,
            "ship_date": base.get("ship_date") or _parse_gls_list_date(str(grow.get("Data") or "")),
            "zip": base.get("zip"),
            "CittaDestinatario": grow.get("CittaDestinatario") or base.get("CittaDestinatario"),
            "ProvinciaDestinatario": grow.get("ProvinciaDestinatario") or base.get("ProvinciaDestinatario"),
            "DenominazioneDestinatario": grow.get("DenominazioneDestinatario")
            or base.get("DenominazioneDestinatario"),
        }

    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    for num, row in merged.items():
        ship_date = _iso_date(row.get("ship_date"))
        city = str(row.get("CittaDestinatario") or "")
        recipient_name = str(row.get("DenominazioneDestinatario") or "").strip()
        prov = str(row.get("ProvinciaDestinatario") or "")
        zip_ = str(row.get("zip") or "")
        soid = row.get("shopify_order_id")
        soid_i = int(soid) if soid is not None else None
        if soid_i and not zip_:
            sz = conn.execute(
                "SELECT shipping_zip, shipping_city, shipping_province FROM shopify_orders WHERE shopify_order_id = ?",
                (soid_i,),
            ).fetchone()
            if sz:
                zip_ = zip_ or str(sz[0] or "")
                city = city or str(sz[1] or "")
                prov = prov or str(sz[2] or "")

        is_dis, expected = lookup_disagiata(conn, cap=zip_, city=city, province=prov)
        if not is_dis:
            expected = DEFAULT_EXPECTED_DAYS

        track_status = "preparation"
        track_detail = ""
        last_track_at: str | None = None
        gls_close = str(row.get("StatoSpedizione") or "")
        stato_list = str(row.get("_stato_list") or "")
        if stato_list == "0" or "ATTESA" in gls_close.upper():
            track_status = "preparation"
        elif fetch_tracking:
            info = fetch_track_by_numsped(num, config)
            if info:
                track_status = info.status
                track_detail = info.detail
                last_track_at = now
                summary.tracked += 1
            else:
                track_status = "in_transit" if stato_list == "1" else "preparation"
        else:
            track_status = "in_transit" if stato_list == "1" else "preparation"

        days = _days_between(ship_date)
        ship_amt = _shipping_amount(conn, soid_i)
        alerts = _compute_alerts(
            track_status=track_status,
            days_in_transit=days,
            expected_days=expected,
            is_disagiata=is_dis,
            shipping_amount=ship_amt,
            gls_close_status=gls_close,
        )
        alerts_s = "|".join(alerts)
        if alerts:
            summary.alerts += 1

        existing = conn.execute(
            "SELECT id FROM gls_shipment_monitor WHERE num_spedizione = ?", (num,)
        ).fetchone()
        params = (
            row.get("shipping_id"),
            soid_i,
            row.get("order_name"),
            "hub",
            ship_date,
            gls_close or (stato_list == "0" and "IN ATTESA DI CHIUSURA" or "CHIUSA"),
            track_status,
            track_detail,
            last_track_at,
            expected,
            days,
            1 if is_dis else 0,
            ship_amt,
            city,
            recipient_name or None,
            zip_,
            prov,
            alerts_s,
            now,
        )
        if existing:
            conn.execute(
                """
                UPDATE gls_shipment_monitor SET
                  shipping_id = ?, shopify_order_id = ?, order_name = ?, source = ?,
                  ship_date = ?, gls_close_status = ?, track_status = ?, track_detail = ?,
                  last_track_at = COALESCE(?, last_track_at), expected_days = ?,
                  days_in_transit = ?, is_disagiata = ?, shipping_amount_eur = ?,
                  recipient_city = ?, recipient_name = ?, recipient_zip = ?, recipient_province = ?,
                  alerts = ?, synced_at = ?
                WHERE num_spedizione = ?
                """,
                (*params, num),
            )
        else:
            conn.execute(
                """
                INSERT INTO gls_shipment_monitor (
                  num_spedizione, shipping_id, shopify_order_id, order_name, source,
                  ship_date, gls_close_status, track_status, track_detail, last_track_at,
                  expected_days, days_in_transit, is_disagiata, shipping_amount_eur,
                  recipient_city, recipient_name, recipient_zip, recipient_province, alerts, synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (num, *params),
            )
        summary.upserted += 1

    removed = _prune_stale_monitor(conn, set(merged.keys()))
    summary.removed = removed

    return summary


def remove_monitor_for_deleted_shipping(
    conn: sqlite3.Connection,
    *,
    shipping_id: int | None = None,
    tracking_number: str | None = None,
) -> int:
    """Rimuove dal monitor le righe collegate a una spedizione Hub eliminata."""
    ensure_extended_schema(conn)
    removed = 0
    track = str(tracking_number or "").strip()
    if track:
        cur = conn.execute(
            "DELETE FROM gls_shipment_monitor WHERE num_spedizione = ?",
            (track,),
        )
        removed += int(cur.rowcount)
    if shipping_id is not None:
        cur = conn.execute(
            "DELETE FROM gls_shipment_monitor WHERE shipping_id = ?",
            (int(shipping_id),),
        )
        removed += int(cur.rowcount)
    return removed


def _prune_stale_monitor(conn: sqlite3.Connection, active_nums: set[str]) -> int:
    """Elimina dal monitor spedizioni non più presenti in Hub."""
    ensure_extended_schema(conn)
    if not active_nums:
        cur = conn.execute("DELETE FROM gls_shipment_monitor")
        return int(cur.rowcount)
    placeholders = ",".join("?" * len(active_nums))
    cur = conn.execute(
        f"DELETE FROM gls_shipment_monitor WHERE num_spedizione NOT IN ({placeholders})",
        tuple(active_nums),
    )
    return int(cur.rowcount)


def _monitor_visibility_sql(filter_kind: str, *, alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    fk = (filter_kind or "active").strip().lower()
    if fk == "hidden":
        return f"COALESCE({prefix}hidden, 0) = 1"
    return f"COALESCE({prefix}hidden, 0) = 0"


def set_monitor_hidden(
    conn: sqlite3.Connection,
    monitor_id: int,
    *,
    hidden: bool = True,
) -> bool:
    ensure_extended_schema(conn)
    cur = conn.execute(
        "UPDATE gls_shipment_monitor SET hidden = ? WHERE id = ?",
        (1 if hidden else 0, int(monitor_id)),
    )
    return cur.rowcount > 0


def fetch_monitor_page(
    conn: sqlite3.Connection,
    *,
    filter_kind: str = "active",
    limit: int = 200,
    offset: int = 0,
) -> tuple[list[dict[str, object]], int]:
    ensure_extended_schema(conn)
    ensure_shopify_table(conn)
    where_parts: list[str] = [_monitor_visibility_sql(filter_kind, alias="m")]
    params: list[object] = []
    fk = (filter_kind or "active").strip().lower()
    if fk == "late":
        where_parts.append("(m.alerts LIKE '%ritardo%' OR m.alerts LIKE '%giacenza%')")
    elif fk == "problem":
        where_parts.append("(m.alerts != '' AND m.alerts IS NOT NULL)")
    elif fk == "preparation":
        where_parts.append("m.track_status = 'preparation'")
    elif fk == "shipped":
        where_parts.append("m.track_status IN ('in_transit', 'unknown')")
    elif fk == "delivered":
        where_parts.append("m.track_status = 'delivered'")
    elif fk == "active":
        where_parts.append("m.track_status != 'delivered'")
    where = "WHERE " + " AND ".join(where_parts)

    total = int(conn.execute(f"SELECT COUNT(*) FROM gls_shipment_monitor m {where}", params).fetchone()[0])
    rows = conn.execute(
        f"""
        SELECT
          m.id, m.num_spedizione, m.shipping_id, m.shopify_order_id, m.order_name, m.source,
          m.ship_date, m.gls_close_status, m.track_status, m.track_detail, m.expected_days,
          m.days_in_transit, m.is_disagiata, m.shipping_amount_eur,
          m.recipient_city, m.recipient_zip, m.recipient_province, m.alerts, m.synced_at, m.hidden,
          o.total_sales,
          COALESCE(
            NULLIF(TRIM(o.customer_name), ''),
            NULLIF(TRIM(o.shipping_name), ''),
            NULLIF(TRIM(s.recipient_name), ''),
            NULLIF(TRIM(m.recipient_name), '')
          )
        FROM gls_shipment_monitor m
        LEFT JOIN shopify_orders o ON o.shopify_order_id = m.shopify_order_id
        LEFT JOIN shipping s ON s.id = m.shipping_id
        {where}
        ORDER BY
          CASE WHEN m.alerts != '' THEN 0 ELSE 1 END,
          m.ship_date DESC, m.num_spedizione DESC
        LIMIT ? OFFSET ?
        """,
        [*params, limit, offset],
    ).fetchall()
    out: list[dict[str, object]] = []
    for r in rows:
        out.append(
            {
                "id": r[0],
                "num_spedizione": r[1],
                "shipping_id": r[2],
                "shopify_order_id": r[3],
                "order_name": r[4],
                "source": r[5],
                "ship_date": r[6],
                "gls_close_status": r[7],
                "track_status": r[8],
                "track_detail": r[9],
                "expected_days": r[10],
                "days_in_transit": r[11],
                "is_disagiata": bool(r[12]),
                "shipping_amount_eur": r[13],
                "recipient_city": r[14],
                "recipient_zip": r[15],
                "recipient_province": r[16],
                "alerts": (r[17] or "").split("|") if r[17] else [],
                "synced_at": r[18],
                "hidden": bool(r[19]),
                "order_total_eur": float(r[20]) if r[20] is not None else None,
                "customer_name": (str(r[21]).strip() if r[21] else "") or None,
            }
        )
    return out, total


def monitor_stats(conn: sqlite3.Connection) -> dict[str, int]:
    ensure_extended_schema(conn)
    vis = "COALESCE(hidden, 0) = 0"
    total = int(
        conn.execute(f"SELECT COUNT(*) FROM gls_shipment_monitor WHERE {vis}").fetchone()[0]
    )
    hidden = int(
        conn.execute("SELECT COUNT(*) FROM gls_shipment_monitor WHERE COALESCE(hidden, 0) = 1").fetchone()[0]
    )
    late = int(
        conn.execute(
            f"SELECT COUNT(*) FROM gls_shipment_monitor WHERE {vis} AND (alerts LIKE '%ritardo%' OR alerts LIKE '%giacenza%')"
        ).fetchone()[0]
    )
    problems = int(
        conn.execute(
            f"SELECT COUNT(*) FROM gls_shipment_monitor WHERE {vis} AND alerts != '' AND alerts IS NOT NULL"
        ).fetchone()[0]
    )
    active = int(
        conn.execute(
            f"SELECT COUNT(*) FROM gls_shipment_monitor WHERE {vis} AND track_status != 'delivered'"
        ).fetchone()[0]
    )
    return {"total": total, "late": late, "problems": problems, "active": active, "hidden": hidden}
