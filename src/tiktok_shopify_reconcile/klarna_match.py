from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from tiktok_shopify_reconcile.database import ensure_shopify_table
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema, rebuild_reconciliation_detail_view


@dataclass
class KlarnaMatchSummary:
    shopify_linked: int
    shopify_unlinked: int
    shopify_suggested: int
    bank_matched: int
    bank_ambiguous: int
    bank_unmatched_settlements: int
    settlements_total: int


def _shopify_order_date_sql() -> str:
    return (
        "COALESCE(NULLIF(TRIM(paid_at), ''), NULLIF(TRIM(order_date), ''), "
        "NULLIF(TRIM(order_created_at), ''))"
    )


def _iso_date(val: object) -> str | None:
    s = str(val).strip() if val is not None else ""
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return None


def _float_or_none(val: object) -> float | None:
    if val is None:
        return None
    try:
        return float(str(val).strip())
    except (TypeError, ValueError):
        return None


def _normalize_order_name(val: object) -> str | None:
    s = str(val or "").strip()
    if not s:
        return None
    if s.startswith("#"):
        return s.upper()
    if s.isdigit():
        return f"#{s}"
    return s.upper()


def _is_klarna_bank_description(desc: object) -> bool:
    return "KLARNA" in str(desc or "").upper()


def _is_auto_bank_ref(ref: object) -> bool:
    s = str(ref or "").strip()
    if not s:
        return True
    if s.startswith("TT:") or s.startswith("SP:"):
        return True
    if s.startswith("KL:"):
        return True
    parts = [p.strip() for p in s.split("|") if p.strip()]
    if not parts:
        return True
    return all(p.startswith("SH:") and p[3:].isdigit() for p in parts)


def _amount_matches(expected: float, actual: float, *, tol: float) -> bool:
    return abs(expected - actual) <= tol


def _link_shopify_orders(conn: sqlite3.Connection) -> tuple[int, int]:
    ensure_shopify_table(conn)
    rows = conn.execute(
        """
        SELECT id, shopify_order_name, shopify_cart_token
        FROM klarna_orders
        WHERE shopify_order_id IS NULL
        """
    ).fetchall()
    linked = 0
    unlinked = 0
    name_cache: dict[str, int | None] = {}

    def resolve_name(name: str | None) -> int | None:
        if not name:
            return None
        key = _normalize_order_name(name)
        if not key:
            return None
        if key in name_cache:
            return name_cache[key]
        row = conn.execute(
            """
            SELECT shopify_order_id FROM shopify_orders
            WHERE UPPER(TRIM(COALESCE(order_name, ''))) = ?
               OR UPPER(TRIM(COALESCE(order_label, ''))) = ?
            ORDER BY shopify_order_id DESC
            LIMIT 1
            """,
            (key, key),
        ).fetchone()
        sid = int(row[0]) if row else None
        name_cache[key] = sid
        return sid

    for row in rows:
        oid = int(row[0])
        sid = resolve_name(row[1])
        if sid is None and row[2]:
            token = str(row[2]).strip()
            if token:
                r2 = conn.execute(
                    """
                    SELECT shopify_order_id FROM shopify_orders
                    WHERE tags_concat LIKE ?
                    LIMIT 1
                    """,
                    (f"%{token}%",),
                ).fetchone()
                if r2:
                    sid = int(r2[0])
        if sid is None:
            unlinked += 1
            continue
        conn.execute(
            """
            UPDATE klarna_orders
            SET shopify_order_id = ?, shopify_candidate_id = NULL, shopify_match_status = 'linked'
            WHERE id = ?
            """,
            (sid, oid),
        )
        linked += 1
    return linked, unlinked


def resolve_shopify_order_ref(conn: sqlite3.Connection, ref: str) -> int | None:
    """Risolve VS-1004, #1004, id numerico → shopify_order_id."""
    ensure_shopify_table(conn)
    s = str(ref or "").strip()
    if not s:
        return None
    if s.isdigit():
        row = conn.execute(
            "SELECT shopify_order_id FROM shopify_orders WHERE shopify_order_id = ?",
            (int(s),),
        ).fetchone()
        return int(row[0]) if row else None
    key = _normalize_order_name(s)
    if not key:
        return None
    row = conn.execute(
        """
        SELECT shopify_order_id FROM shopify_orders
        WHERE UPPER(TRIM(COALESCE(order_name, ''))) = ?
           OR UPPER(TRIM(COALESCE(order_label, ''))) = ?
        ORDER BY shopify_order_id DESC
        LIMIT 1
        """,
        (key, key),
    ).fetchone()
    return int(row[0]) if row else None


def _shopify_hits_by_amount_date(
    conn: sqlite3.Connection,
    *,
    sale_amt: float,
    sale_dt: str,
    amount_tolerance: float,
    day_slack: int,
    klarna_payment_only: bool,
) -> list[sqlite3.Row]:
    ensure_shopify_table(conn)
    date_expr = _shopify_order_date_sql()
    try:
        sd = date.fromisoformat(sale_dt)
    except ValueError:
        return []
    d_min = (sd - timedelta(days=day_slack)).isoformat()
    d_max = (sd + timedelta(days=day_slack)).isoformat()
    pay_filter = (
        " AND LOWER(COALESCE(payment_method, '')) LIKE '%klarna%'"
        if klarna_payment_only
        else ""
    )
    return conn.execute(
        f"""
        SELECT shopify_order_id,
               COALESCE(order_label, order_name, '#' || shopify_order_id) AS lbl,
               total_sales,
               substr({date_expr}, 1, 10) AS odt,
               tiktok_order_id
        FROM shopify_orders
        WHERE total_sales IS NOT NULL
          AND ABS(total_sales - ?) <= ?
          AND substr({date_expr}, 1, 10) >= ?
          AND substr({date_expr}, 1, 10) <= ?
          AND TRIM({date_expr}) != ''
          {pay_filter}
        """,
        (sale_amt, amount_tolerance, d_min, d_max),
    ).fetchall()


def _score_shopify_hit(hit: sqlite3.Row, *, sale_amt: float, sale_dt: str) -> float:
    odt = _iso_date(hit[3]) or sale_dt
    try:
        dd = abs((date.fromisoformat(odt) - date.fromisoformat(sale_dt)).days)
    except ValueError:
        dd = 99
    amt = _float_or_none(hit[2]) or 0.0
    score = dd + abs(amt - sale_amt)
    if hit[4] is not None and str(hit[4]).strip():
        score -= 0.35
    return score


def _suggest_shopify_orders(
    conn: sqlite3.Connection,
    *,
    amount_tolerance: float = 0.02,
    day_slack: int = 5,
) -> int:
    """Propone ordini Shopify per importo lordo + data vendita (conferma manuale)."""
    rows = conn.execute(
        """
        SELECT id, sale_amount, capture_date, sale_date, shopify_match_status
        FROM klarna_orders
        WHERE shopify_order_id IS NULL
          AND COALESCE(shopify_match_status, '') NOT IN ('rejected', 'confirmed', 'manual')
        """
    ).fetchall()
    suggested = 0
    for row in rows:
        kid = int(row[0])
        sale_amt = _float_or_none(row[1])
        sale_dt = _iso_date(row[2]) or _iso_date(row[3])
        if sale_amt is None or not sale_dt:
            conn.execute(
                """
                UPDATE klarna_orders
                SET shopify_candidate_id = NULL,
                    shopify_match_status = COALESCE(shopify_match_status, '')
                WHERE id = ?
                """,
                (kid,),
            )
            continue

        hits = _shopify_hits_by_amount_date(
            conn,
            sale_amt=sale_amt,
            sale_dt=sale_dt,
            amount_tolerance=amount_tolerance,
            day_slack=day_slack,
            klarna_payment_only=True,
        )
        if not hits:
            hits = _shopify_hits_by_amount_date(
                conn,
                sale_amt=sale_amt,
                sale_dt=sale_dt,
                amount_tolerance=amount_tolerance,
                day_slack=day_slack,
                klarna_payment_only=False,
            )

        if not hits:
            conn.execute(
                """
                UPDATE klarna_orders
                SET shopify_candidate_id = NULL, shopify_match_status = ''
                WHERE id = ?
                """,
                (kid,),
            )
            continue

        best = min(hits, key=lambda h: _score_shopify_hit(h, sale_amt=sale_amt, sale_dt=sale_dt))
        status = "suggested" if len(hits) == 1 else "ambiguous_suggested"
        conn.execute(
            """
            UPDATE klarna_orders
            SET shopify_candidate_id = ?, shopify_match_status = ?
            WHERE id = ?
            """,
            (int(best[0]), status, kid),
        )
        suggested += 1
    return suggested


def klarna_settlement_shopify_preview(
    conn: sqlite3.Connection, settlement_id: int
) -> tuple[str | None, bool]:
    """Etichette ordini collegati o proposte (?); secondo valore = ha proposte pendenti."""
    rows = conn.execute(
        """
        SELECT ko.shopify_order_id, ko.shopify_candidate_id, ko.shopify_match_status,
               so_lbl.order_label AS linked_lbl,
               so_lbl.order_name AS linked_name,
               so_c.order_label AS cand_lbl,
               so_c.order_name AS cand_name
        FROM klarna_orders ko
        LEFT JOIN shopify_orders so_lbl ON so_lbl.shopify_order_id = ko.shopify_order_id
        LEFT JOIN shopify_orders so_c ON so_c.shopify_order_id = ko.shopify_candidate_id
        WHERE ko.settlement_id = ?
        """,
        (settlement_id,),
    ).fetchall()
    parts: list[str] = []
    pending = False
    for r in rows:
        if r[0] is not None:
            parts.append(str(r[3] or r[4] or f"#{r[0]}"))
        elif r[1] is not None:
            pending = True
            lbl = str(r[5] or r[6] or f"#{r[1]}")
            parts.append(f"?{lbl}")
    return (" · ".join(parts) if parts else None, pending)


def refresh_klarna_settlement_refs(conn: sqlite3.Connection, settlement_id: int) -> None:
    """Aggiorna etichette e reconcile_ref del payout dopo conferme ordini."""
    row = conn.execute(
        """
        SELECT payment_reference, bank_transaction_id
        FROM klarna_settlements WHERE id = ?
        """,
        (settlement_id,),
    ).fetchone()
    if not row:
        return
    pref = str(row[0])
    bank_id = row[1]
    order_rows = conn.execute(
        """
        SELECT shopify_order_id FROM klarna_orders
        WHERE settlement_id = ? AND shopify_order_id IS NOT NULL
        """,
        (settlement_id,),
    ).fetchall()
    shopify_ids = sorted({int(r[0]) for r in order_rows})
    ref_parts = [f"KL:{pref}"] + [f"SH:{sid}" for sid in shopify_ids]
    ref_value = "|".join(ref_parts) if ref_parts else f"KL:{pref}"
    labels = _shopify_labels(conn, shopify_ids)
    conn.execute(
        """
        UPDATE klarna_settlements
        SET reconcile_ref = ?, shopify_order_labels = ?
        WHERE id = ?
        """,
        (ref_value, labels, settlement_id),
    )
    if bank_id is not None:
        brow_ref = conn.execute(
            "SELECT reconcile_ref FROM bank_transactions WHERE id = ?",
            (bank_id,),
        ).fetchone()
        if _is_auto_bank_ref(brow_ref[0] if brow_ref else ""):
            conn.execute(
                """
                UPDATE bank_transactions
                SET reconcile_ref = ?, shopify_order_labels = ?
                WHERE id = ?
                """,
                (ref_value, labels, bank_id),
            )


def confirm_klarna_order_suggestion(db_path: Path, klarna_order_row_id: int) -> bool:
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        row = conn.execute(
            """
            SELECT settlement_id, shopify_candidate_id, shopify_order_id
            FROM klarna_orders WHERE id = ?
            """,
            (klarna_order_row_id,),
        ).fetchone()
        if not row or row[2] is not None:
            return False
        cand = row[1]
        if cand is None:
            return False
        conn.execute(
            """
            UPDATE klarna_orders
            SET shopify_order_id = ?, shopify_candidate_id = NULL,
                shopify_match_status = 'confirmed'
            WHERE id = ?
            """,
            (int(cand), klarna_order_row_id),
        )
        refresh_klarna_settlement_refs(conn, int(row[0]))
        conn.commit()
        return True
    finally:
        conn.close()


def link_klarna_order_manual(db_path: Path, klarna_order_row_id: int, shopify_ref: str) -> bool:
    """Collega un ordine Shopify indicato a mano (es. VS-1004 o id numerico)."""
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        sid = resolve_shopify_order_ref(conn, shopify_ref)
        if sid is None:
            return False
        row = conn.execute(
            "SELECT settlement_id FROM klarna_orders WHERE id = ?",
            (klarna_order_row_id,),
        ).fetchone()
        if not row:
            return False
        conn.execute(
            """
            UPDATE klarna_orders
            SET shopify_order_id = ?, shopify_candidate_id = NULL,
                shopify_match_status = 'manual'
            WHERE id = ?
            """,
            (sid, klarna_order_row_id),
        )
        refresh_klarna_settlement_refs(conn, int(row[0]))
        conn.commit()
        return True
    finally:
        conn.close()


def reject_klarna_order_suggestion(db_path: Path, klarna_order_row_id: int) -> bool:
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        conn.execute(
            """
            UPDATE klarna_orders
            SET shopify_candidate_id = NULL, shopify_match_status = 'rejected'
            WHERE id = ? AND shopify_order_id IS NULL
            """,
            (klarna_order_row_id,),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def _shopify_labels(conn: sqlite3.Connection, order_ids: list[int]) -> str | None:
    if not order_ids:
        return None
    labels: list[str] = []
    for oid in sorted(set(order_ids)):
        row = conn.execute(
            """
            SELECT COALESCE(order_label, order_name, '#' || shopify_order_id)
            FROM shopify_orders WHERE shopify_order_id = ?
            """,
            (oid,),
        ).fetchone()
        labels.append(str(row[0]) if row else f"#{oid}")
    return "|".join(labels)


def run_klarna_match(
    db_path: Path,
    *,
    amount_tolerance: float = 0.02,
    bank_day_slack: int = 14,
) -> KlarnaMatchSummary:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    bank_matched = bank_ambiguous = 0
    try:
        ensure_extended_schema(conn)
        shopify_linked, shopify_unlinked = _link_shopify_orders(conn)
        shopify_suggested = _suggest_shopify_orders(conn, amount_tolerance=amount_tolerance)

        settlements = conn.execute(
            """
            SELECT id, payment_reference, payout_date, total_settlement_amount,
                   bank_transaction_id
            FROM klarna_settlements
            ORDER BY payout_date ASC, id ASC
            """
        ).fetchall()
        settlements_total = len(settlements)

        bank_rows = conn.execute(
            """
            SELECT id, booking_date, credit, description,
                   COALESCE(reconcile_ref, '') AS reconcile_ref
            FROM bank_transactions
            WHERE credit IS NOT NULL AND credit > 0
            ORDER BY booking_date ASC, id ASC
            """
        ).fetchall()
        used_bank: set[int] = set(
            int(r[0])
            for r in conn.execute(
                """
                SELECT bank_transaction_id FROM klarna_settlements
                WHERE bank_transaction_id IS NOT NULL
                """
            ).fetchall()
        )

        unmatched = 0
        now = datetime.now(timezone.utc).isoformat()

        for st in settlements:
            if st["bank_transaction_id"] is not None:
                continue
            pref = str(st["payment_reference"])
            amount = _float_or_none(st["total_settlement_amount"])
            payout = _iso_date(st["payout_date"])
            if amount is None or not payout:
                unmatched += 1
                continue

            candidates: list[tuple[int, str, float]] = []
            for brow in bank_rows:
                bid = int(brow["id"])
                if bid in used_bank:
                    continue
                if not _is_klarna_bank_description(brow["description"]):
                    continue
                try:
                    credit = float(brow["credit"])
                except (TypeError, ValueError):
                    continue
                if not _amount_matches(amount, credit, tol=amount_tolerance):
                    continue
                biso = _iso_date(brow["booking_date"])
                if not biso:
                    continue
                bd = date.fromisoformat(biso)
                pd = date.fromisoformat(payout)
                delta = (bd - pd).days
                if delta < 0 or delta > bank_day_slack:
                    continue
                candidates.append((bid, biso, credit, delta))

            if not candidates:
                unmatched += 1
                continue

            candidates.sort(key=lambda x: abs(x[3]))
            bid = candidates[0][0]
            if len(candidates) > 1:
                bank_ambiguous += 1

            order_rows = conn.execute(
                """
                SELECT shopify_order_id FROM klarna_orders
                WHERE settlement_id = ? AND shopify_order_id IS NOT NULL
                """,
                (int(st["id"]),),
            ).fetchall()
            shopify_ids = sorted({int(r[0]) for r in order_rows})
            ref_parts = [f"KL:{pref}"] + [f"SH:{sid}" for sid in shopify_ids]
            ref_value = "|".join(ref_parts)
            labels = _shopify_labels(conn, shopify_ids)

            conn.execute(
                """
                UPDATE klarna_settlements
                SET bank_transaction_id = ?, reconcile_ref = ?, shopify_order_labels = ?
                WHERE id = ?
                """,
                (bid, ref_value, labels, int(st["id"])),
            )

            brow_ref = conn.execute(
                "SELECT reconcile_ref FROM bank_transactions WHERE id = ?",
                (bid,),
            ).fetchone()
            if _is_auto_bank_ref(brow_ref[0] if brow_ref else ""):
                conn.execute(
                    """
                    UPDATE bank_transactions
                    SET reconcile_ref = ?, shopify_order_labels = ?
                    WHERE id = ?
                    """,
                    (ref_value, labels, bid),
                )

            for sid in shopify_ids:
                conn.execute(
                    """
                    INSERT INTO reconciliation_matches (
                      shopify_order_id, bank_transaction_id, bank_credit,
                      klarna_settlement_id, notes, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(shopify_order_id) DO UPDATE SET
                      bank_transaction_id = excluded.bank_transaction_id,
                      bank_credit = excluded.bank_credit,
                      klarna_settlement_id = excluded.klarna_settlement_id,
                      notes = excluded.notes,
                      updated_at = excluded.updated_at
                    """,
                    (
                        sid,
                        bid,
                        candidates[0][2],
                        int(st["id"]),
                        f"Match Klarna settlement {pref} → banca.",
                        now,
                    ),
                )

            used_bank.add(bid)
            bank_matched += 1

        for st_row in conn.execute("SELECT id FROM klarna_settlements").fetchall():
            refresh_klarna_settlement_refs(conn, int(st_row[0]))

        curv = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='reconciliation_orders'"
        )
        if curv.fetchone():
            rebuild_reconciliation_detail_view(conn)
        conn.commit()
    finally:
        conn.close()

    return KlarnaMatchSummary(
        shopify_linked=shopify_linked,
        shopify_unlinked=shopify_unlinked,
        shopify_suggested=shopify_suggested,
        bank_matched=bank_matched,
        bank_ambiguous=bank_ambiguous,
        bank_unmatched_settlements=unmatched,
        settlements_total=settlements_total,
    )
