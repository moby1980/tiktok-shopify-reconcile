from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


SETTLEMENT_HEADER = "total_sale_amount"
DETAIL_HEADER = "type"
SUMMARY_HEADER = "summary_total_sale_amount"


@dataclass
class KlarnaImportSummary:
    settlements_inserted: int
    settlements_updated: int
    settlements_skipped: int
    orders_inserted: int
    orders_updated: int
    orders_skipped: int
    source_file: str


def _parse_amount(val: str) -> float:
    s = (val or "").strip().strip('"')
    if not s:
        return 0.0
    return float(s.replace(",", "."))


def _iso_date_from_payout(val: str) -> str:
    s = (val or "").strip().strip('"')
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    raise ValueError(f"bad payout_date: {val!r}")


def _iso_datetime(val: str) -> str | None:
    s = (val or "").strip().strip('"')
    if not s:
        return None
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:19].replace("T", " ") if len(s) >= 19 else s[:10]
    return None


def _row_hash(payload: dict[str, object]) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _normalize_shopify_ref(ref1: str, ref2: str) -> tuple[str | None, str | None]:
    r1 = (ref1 or "").strip().strip('"')
    r2 = (ref2 or "").strip().strip('"')
    order_name: str | None = None
    if r1.startswith("#"):
        order_name = r1
    elif r1.isdigit():
        order_name = f"#{r1}"
    cart_token = r2 or None
    if r1.startswith("gid://shopify/PaymentSession/"):
        token = r1.rsplit("/", 1)[-1]
        cart_token = cart_token or token
    return order_name, cart_token


def parse_klarna_settlements_csv(path: Path) -> tuple[dict[str, object] | None, list[dict], list[dict]]:
    """
    Parse export Klarna settlements CSV (``;`` delimiter, blocchi ripetuti).

    Returns (year_summary or None, settlements, order_rows).
    """
    year_summary: dict[str, object] | None = None
    settlements: list[dict] = []
    orders: list[dict] = []

    settlement_fields: list[str] | None = None
    detail_fields: list[str] | None = None
    current_settlement: dict | None = None
    order_agg: dict[str, dict] = {}

    def flush_orders() -> None:
        nonlocal order_agg
        if current_settlement is None:
            order_agg = {}
            return
        pref = current_settlement["payment_reference"]
        for agg in order_agg.values():
            orders.append({**agg, "payment_reference": pref})
        order_agg = {}

    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f, delimiter=";")
        for raw_row in reader:
            if not raw_row:
                continue
            key = (raw_row[0] or "").strip().strip('"')

            if key == SUMMARY_HEADER and len(raw_row) > 1:
                year_summary = dict(zip(raw_row, raw_row[1:2]))
                continue

            if key == SETTLEMENT_HEADER:
                flush_orders()
                settlement_fields = [c.strip() for c in raw_row]
                detail_fields = None
                current_settlement = None
                continue

            if settlement_fields and current_settlement is None:
                vals = [v.strip().strip('"') for v in raw_row]
                row = dict(zip(settlement_fields, vals))
                payout_iso = _iso_date_from_payout(row.get("payout_date", ""))
                current_settlement = {
                    "payment_reference": row.get("payment_reference", "").strip(),
                    "payout_date": payout_iso,
                    "merchant_id": row.get("merchant_id"),
                    "settlement_currency": row.get("settlement_currency") or "EUR",
                    "merchant_settlement_type": row.get("merchant_settlement_type"),
                    "total_sale_amount": _parse_amount(row.get("total_sale_amount", "0")),
                    "total_fee_amount": _parse_amount(row.get("total_fee_amount", "0")),
                    "total_return_amount": _parse_amount(row.get("total_return_amount", "0")),
                    "total_reversal_amount": _parse_amount(row.get("total_reversal_amount", "0")),
                    "total_commission_amount": _parse_amount(row.get("total_commission_amount", "0")),
                    "total_holdback_amount": _parse_amount(row.get("total_holdback_amount", "0")),
                    "total_repay_amount": _parse_amount(row.get("total_repay_amount", "0")),
                    "total_release_amount": _parse_amount(row.get("total_release_amount", "0")),
                    "total_fee_correction_amount": _parse_amount(
                        row.get("total_fee_correction_amount", "0")
                    ),
                    "total_settlement_amount": _parse_amount(row.get("total_settlement_amount", "0")),
                    "total_tax_amount": _parse_amount(row.get("total_tax_amount", "0")),
                }
                settlements.append(current_settlement)
                settlement_fields = None
                continue

            if key == DETAIL_HEADER:
                detail_fields = [c.strip() for c in raw_row]
                continue

            if detail_fields and key in ("SALE", "FEE", "RETURN", "REVERSAL", "CHARGEBACK"):
                vals = [v.strip().strip('"') for v in raw_row]
                if len(vals) < len(detail_fields):
                    vals.extend([""] * (len(detail_fields) - len(vals)))
                drow = dict(zip(detail_fields, vals[: len(detail_fields)]))
                if current_settlement is None:
                    continue
                kid = drow.get("order_id", "").strip()
                if not kid:
                    continue
                amt = _parse_amount(drow.get("amount", "0"))
                line_type = key
                ref1 = drow.get("merchant_reference1", "")
                ref2 = drow.get("merchant_reference2", "")
                shopify_name, cart_token = _normalize_shopify_ref(ref1, ref2)

                agg = order_agg.setdefault(
                    kid,
                    {
                        "klarna_order_id": kid,
                        "short_order_id": drow.get("short_order_id"),
                        "capture_id": drow.get("capture_id"),
                        "shopify_order_name": shopify_name,
                        "shopify_cart_token": cart_token,
                        "sale_amount": 0.0,
                        "fee_amount": 0.0,
                        "capture_date": _iso_datetime(drow.get("capture_date", "")),
                        "sale_date": _iso_datetime(drow.get("sale_date", "")),
                        "purchase_country": drow.get("purchase_country"),
                    },
                )
                if shopify_name and not agg.get("shopify_order_name"):
                    agg["shopify_order_name"] = shopify_name
                if line_type == "SALE":
                    agg["sale_amount"] = round(agg["sale_amount"] + amt, 2)
                elif line_type == "FEE":
                    agg["fee_amount"] = round(agg["fee_amount"] + amt, 2)
                elif line_type in ("RETURN", "REVERSAL", "CHARGEBACK"):
                    agg["return_amount"] = round(agg.get("return_amount", 0.0) + amt, 2)

    flush_orders()
    for o in orders:
        sale = float(o.get("sale_amount") or 0)
        fee = float(o.get("fee_amount") or 0)
        ret = float(o.get("return_amount") or 0)
        o["net_amount"] = round(sale - fee - ret, 2)
    return year_summary, settlements, orders


def import_klarna_settlements_csv(
    db_path: Path,
    csv_path: Path,
    *,
    dry_run: bool = False,
) -> KlarnaImportSummary:
    from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

    _, settlements, orders = parse_klarna_settlements_csv(csv_path)
    now = datetime.now(timezone.utc).isoformat()
    source = csv_path.name
    si = su = ss = 0
    oi = ou = os = 0

    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        pref_to_sid: dict[str, int] = {}

        for st in settlements:
            pref = str(st["payment_reference"]).strip()
            if not pref:
                continue
            h = _row_hash({"klarna_settlement": pref, **st})
            existing = conn.execute(
                "SELECT id FROM klarna_settlements WHERE payment_reference = ?",
                (pref,),
            ).fetchone()
            if dry_run:
                si += 0 if existing else 1
                if existing:
                    pref_to_sid[pref] = int(existing[0])
                continue
            if existing:
                conn.execute(
                    """
                    UPDATE klarna_settlements SET
                      payout_date = ?, merchant_id = ?, settlement_currency = ?,
                      merchant_settlement_type = ?,
                      total_sale_amount = ?, total_fee_amount = ?,
                      total_return_amount = ?, total_reversal_amount = ?,
                      total_commission_amount = ?, total_holdback_amount = ?,
                      total_repay_amount = ?, total_release_amount = ?,
                      total_fee_correction_amount = ?,
                      total_settlement_amount = ?, total_tax_amount = ?,
                      source_file = ?, row_hash = ?, imported_at = ?
                    WHERE payment_reference = ?
                    """,
                    (
                        st["payout_date"],
                        st.get("merchant_id"),
                        st.get("settlement_currency"),
                        st.get("merchant_settlement_type"),
                        st["total_sale_amount"],
                        st["total_fee_amount"],
                        st["total_return_amount"],
                        st["total_reversal_amount"],
                        st["total_commission_amount"],
                        st["total_holdback_amount"],
                        st["total_repay_amount"],
                        st["total_release_amount"],
                        st["total_fee_correction_amount"],
                        st["total_settlement_amount"],
                        st["total_tax_amount"],
                        source,
                        h,
                        now,
                        pref,
                    ),
                )
                pref_to_sid[pref] = int(existing[0])
                su += 1
            else:
                cur = conn.execute(
                    """
                    INSERT INTO klarna_settlements (
                      payment_reference, payout_date, merchant_id, settlement_currency,
                      merchant_settlement_type, total_sale_amount, total_fee_amount,
                      total_return_amount, total_reversal_amount, total_commission_amount,
                      total_holdback_amount, total_repay_amount, total_release_amount,
                      total_fee_correction_amount, total_settlement_amount, total_tax_amount,
                      source_file, row_hash, imported_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        pref,
                        st["payout_date"],
                        st.get("merchant_id"),
                        st.get("settlement_currency"),
                        st.get("merchant_settlement_type"),
                        st["total_sale_amount"],
                        st["total_fee_amount"],
                        st["total_return_amount"],
                        st["total_reversal_amount"],
                        st["total_commission_amount"],
                        st["total_holdback_amount"],
                        st["total_repay_amount"],
                        st["total_release_amount"],
                        st["total_fee_correction_amount"],
                        st["total_settlement_amount"],
                        st["total_tax_amount"],
                        source,
                        h,
                        now,
                    ),
                )
                pref_to_sid[pref] = int(cur.lastrowid)
                si += 1

        for ord_row in orders:
            pref = ord_row["payment_reference"]
            sid = pref_to_sid.get(pref)
            if sid is None:
                os += 1
                continue
            kid = ord_row["klarna_order_id"]
            h = _row_hash({"settlement": pref, "order": kid, **{k: ord_row[k] for k in ord_row if k != "payment_reference"}})
            existing = conn.execute(
                """
                SELECT id FROM klarna_orders
                WHERE settlement_id = ? AND klarna_order_id = ?
                """,
                (sid, kid),
            ).fetchone()
            if dry_run:
                oi += 0 if existing else 1
                continue
            cols = (
                sid,
                kid,
                ord_row.get("short_order_id"),
                ord_row.get("capture_id"),
                ord_row.get("shopify_order_name"),
                ord_row.get("shopify_cart_token"),
                ord_row.get("sale_amount"),
                ord_row.get("fee_amount"),
                ord_row.get("net_amount"),
                ord_row.get("capture_date"),
                ord_row.get("sale_date"),
                ord_row.get("purchase_country"),
                h,
                now,
            )
            if existing:
                conn.execute(
                    """
                    UPDATE klarna_orders SET
                      short_order_id = ?, capture_id = ?, shopify_order_name = ?,
                      shopify_cart_token = ?, sale_amount = ?, fee_amount = ?, net_amount = ?,
                      capture_date = ?, sale_date = ?, purchase_country = ?,
                      row_hash = ?, imported_at = ?
                    WHERE id = ?
                    """,
                    (*cols[2:], existing[0]),
                )
                ou += 1
            else:
                conn.execute(
                    """
                    INSERT INTO klarna_orders (
                      settlement_id, klarna_order_id, short_order_id, capture_id,
                      shopify_order_name, shopify_cart_token, sale_amount, fee_amount,
                      net_amount, capture_date, sale_date, purchase_country,
                      row_hash, imported_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    cols,
                )
                oi += 1

        if not dry_run:
            conn.commit()
    finally:
        conn.close()

    return KlarnaImportSummary(
        settlements_inserted=si,
        settlements_updated=su,
        settlements_skipped=ss,
        orders_inserted=oi,
        orders_updated=ou,
        orders_skipped=os,
        source_file=source,
    )
