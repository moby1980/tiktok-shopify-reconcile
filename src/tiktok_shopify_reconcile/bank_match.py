from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.order_receipt_match import bank_credit_matches_order_totals
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema, rebuild_reconciliation_detail_view


@dataclass
class BankMatchSummary:
    """Conteggi orientati all'incasso banca (non più «un ordine → una banca»)."""

    matched: int
    ambiguous: int
    skipped_no_tiktok_payment: int
    updated_rows: int
    # Diagnostica (stesso DB, dopo il match): perché zero o pochi abbinamenti
    tiktok_payments_total: int = 0
    tiktok_payments_date_amount: int = 0
    tiktok_payments_with_order_id: int = 0
    bank_credit_calendar_days: int = 0
    tiktok_payment_calendar_days: int = 0
    calendar_day_overlap: int = 0
    skipped_invalid_bank_row: int = 0
    skipped_no_tt_same_day_amount: int = 0
    skipped_tt_hit_no_shopify_order: int = 0
    matched_tt_payment_only: int = 0
    matched_shopify_payout: int = 0
    matched_paypal_payout: int = 0
    matched_google_yt_pn: int = 0
    shopify_payments_total: int = 0
    shopify_payments_date_amount: int = 0
    skipped_no_shopify_payout_same_day_amount: int = 0
    skipped_tt_amount_order_mismatch: int = 0
    skipped_amount_order_mismatch: int = 0


def _iso_date(val: object) -> str | None:
    s = str(val).strip() if val is not None else ""
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return None


def _max_gap_for_amount(base: float, max_commission_gap: float | None) -> float:
    if max_commission_gap is not None:
        return max_commission_gap
    return max(5.0, 0.20 * base)


def _payment_amount_matches_bank_credit(
    payment_amount: float,
    bank_credit: float,
    *,
    amount_tolerance: float,
    max_commission_gap: float | None,
) -> bool:
    """Incasso banca ≈ importo riga pagamento TikTok, oppure credito leggermente inferiore (commissioni)."""
    max_gap = _max_gap_for_amount(payment_amount, max_commission_gap)
    diff = payment_amount - bank_credit
    if abs(diff) <= amount_tolerance:
        return True
    if 0 < diff <= max_gap:
        return True
    return False


def _tid_str(val: object) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _pay_pid_str(val: object) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _float_or_none(val: object) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _is_auto_generated_reconcile_ref(ref: object) -> bool:
    s = str(ref).strip() if ref is not None else ""
    if not s:
        return True
    if s.startswith("TT:"):
        return True
    if s.startswith("SP:"):
        return True
    if s.startswith("KL:"):
        return True
    if s.startswith("PP:"):
        return True
    if s.startswith("BK:"):
        return True
    if s.startswith("YT:"):
        return True
    parts = [p.strip() for p in s.split("|") if p.strip()]
    if not parts:
        return True
    return all(p.startswith("SH:") and p[3:].isdigit() for p in parts)


def clear_shopify_match_from_outgoing_bank_rows(conn: sqlite3.Connection) -> int:
    """
    Rimuove abbinamenti Shopify/TikTok da addebiti banca (prelievi ATM, pagamenti, …).
    ``reconcile_ref`` viene azzerato solo se generato automaticamente (SH:/SP:/TT:/KL:).
    """
    rows = conn.execute(
        """
        SELECT id, reconcile_ref
        FROM bank_transactions
        WHERE debit IS NOT NULL AND debit > 0
          AND (credit IS NULL OR credit <= 0)
          AND (
            TRIM(COALESCE(shopify_order_labels, '')) <> ''
            OR TRIM(COALESCE(order_label, '')) <> ''
            OR TRIM(COALESCE(reconcile_ref, '')) <> ''
            OR TRIM(COALESCE(shopify_payout_ids, '')) <> ''
            OR TRIM(COALESCE(tiktok_payment_ids, '')) <> ''
          )
        """
    ).fetchall()
    cleared = 0
    for bank_id, ref in rows:
        conn.execute(
            """
            UPDATE bank_transactions
            SET shopify_order_labels = NULL,
                order_label = NULL,
                shopify_payout_ids = NULL,
                tiktok_payment_ids = NULL,
                tiktok_fee_amount = NULL,
                reconcile_ref = CASE WHEN ? THEN NULL ELSE reconcile_ref END
            WHERE id = ?
            """,
            (1 if _is_auto_generated_reconcile_ref(ref) else 0, int(bank_id)),
        )
        cleared += 1
    return cleared


def _load_payment_order_links(
    conn: sqlite3.Connection,
) -> tuple[dict[str, list[str]], dict[str, float]]:
    """Mappa ``payment_id`` TikTok -> ordini TT e fee totale trattenuta."""
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tiktok_order_details'"
    )
    if cur.fetchone() is None:
        return {}, {}

    cols = {r[1] for r in conn.execute("PRAGMA table_info(tiktok_order_details)").fetchall()}
    if "payment_id" not in cols or "tiktok_order_id" not in cols:
        return {}, {}

    fee_col = None
    for cand in ("fees", "tiktok_shop_commission_fee"):
        if cand in cols:
            fee_col = cand
            break

    select_fee = f", {fee_col}" if fee_col else ""
    rows = conn.execute(
        f"""
        SELECT payment_id, tiktok_order_id{select_fee}
        FROM tiktok_order_details
        WHERE payment_id IS NOT NULL
          AND TRIM(CAST(payment_id AS TEXT)) != ''
        """
    ).fetchall()

    payment_to_tids: defaultdict[str, set[str]] = defaultdict(set)
    payment_to_fee: defaultdict[str, float] = defaultdict(float)
    for row in rows:
        pid = _pay_pid_str(row["payment_id"])
        if not pid:
            continue
        tid = _tid_str(row["tiktok_order_id"])
        if tid:
            payment_to_tids[pid].add(tid)
        if fee_col:
            fee_val = _float_or_none(row[fee_col])
            if fee_val is not None:
                payment_to_fee[pid] += abs(fee_val)

    out_tids = {pid: sorted(tids) for pid, tids in payment_to_tids.items()}
    out_fee = {pid: round(total, 2) for pid, total in payment_to_fee.items()}
    return out_tids, out_fee


def parse_shopify_payout_ids(
    *,
    reconcile_ref: str | None = None,
    shopify_payout_ids: str | None = None,
) -> list[str]:
    """ID payout da ``SP:…`` nel riferimento e/o colonna ``shopify_payout_ids``."""
    out: list[str] = []
    seen: set[str] = set()
    ref = str(reconcile_ref or "").strip()
    for part in ref.split("|"):
        p = part.strip()
        if len(p) >= 4 and p[:3].upper() == "SP:":
            pid = p[3:].strip()
            if pid and pid not in seen:
                seen.add(pid)
                out.append(pid)
    col = str(shopify_payout_ids or "").strip()
    for part in col.split("|"):
        pid = part.strip()
        if pid and pid not in seen:
            seen.add(pid)
            out.append(pid)
    return out


def shopify_order_ids_from_reconcile_ref(ref: object) -> list[int]:
    """ID ordine da segmenti ``SH:<id>`` in ``reconcile_ref``."""
    out: list[int] = []
    seen: set[int] = set()
    for part in str(ref or "").split("|"):
        p = part.strip()
        if len(p) < 4 or p[:3].upper() != "SH:":
            continue
        tail = p[3:].strip()
        if not tail.isdigit():
            continue
        oid = int(tail)
        if oid not in seen:
            seen.add(oid)
            out.append(oid)
    return out


def _shopify_order_ids_from_label_text(
    conn: sqlite3.Connection, labels: object
) -> list[int]:
    """Risolve etichette (``#2097``, ``VS-1132``) → ``shopify_order_id``."""
    names = [
        p.strip()
        for p in str(labels or "").replace(",", "|").split("|")
        if p.strip()
    ]
    if not names:
        return []
    out: list[int] = []
    seen: set[int] = set()
    for name in names:
        row = conn.execute(
            """
            SELECT shopify_order_id
            FROM shopify_orders
            WHERE TRIM(COALESCE(order_label, '')) = ?
               OR TRIM(COALESCE(order_name, '')) = ?
            ORDER BY shopify_order_id DESC
            LIMIT 1
            """,
            (name, name),
        ).fetchone()
        if not row:
            continue
        try:
            oid = int(str(row[0]).strip())
        except (TypeError, ValueError):
            continue
        if oid not in seen:
            seen.add(oid)
            out.append(oid)
    return out


def shopify_order_ids_assigned_on_bank(
    conn: sqlite3.Connection,
    *,
    exclude_bank_id: int | None = None,
) -> set[int]:
    """Ordini Shopify già collegati a una riga banca (``SH:`` e/o etichette ordine).

    Usato per non suggerire/riassegnare un ordine già preso da un altro movimento.
    """
    ensure_extended_schema(conn)
    rows = conn.execute(
        """
        SELECT id, reconcile_ref, shopify_order_labels, order_label
        FROM bank_transactions
        WHERE TRIM(COALESCE(reconcile_ref, '')) LIKE '%SH:%'
           OR TRIM(COALESCE(shopify_order_labels, '')) <> ''
           OR TRIM(COALESCE(order_label, '')) <> ''
        """
    ).fetchall()
    assigned: set[int] = set()
    for bank_id, ref, labels, order_label in rows:
        if exclude_bank_id is not None and int(bank_id) == int(exclude_bank_id):
            continue
        for oid in shopify_order_ids_from_reconcile_ref(ref):
            assigned.add(oid)
        for oid in _shopify_order_ids_from_label_text(conn, labels):
            assigned.add(oid)
        for oid in _shopify_order_ids_from_label_text(conn, order_label):
            assigned.add(oid)
    return assigned


def filter_unassigned_shopify_order_ids(
    conn: sqlite3.Connection,
    order_ids: list[int],
    *,
    exclude_bank_id: int | None = None,
    assigned_order_ids: set[int] | None = None,
) -> list[int]:
    """Toglie gli id già assegnati su altre righe banca (ordine stabile)."""
    if not order_ids:
        return []
    taken = (
        assigned_order_ids
        if assigned_order_ids is not None
        else shopify_order_ids_assigned_on_bank(conn, exclude_bank_id=exclude_bank_id)
    )
    out: list[int] = []
    seen: set[int] = set()
    for oid in order_ids:
        if oid in taken or oid in seen:
            continue
        seen.add(oid)
        out.append(oid)
    return out


def _shopify_order_labels_from_payout_ids(
    conn: sqlite3.Connection,
    payout_ids: list[str],
) -> str | None:
    """Etichette ordine (#…) da ``shopify_payout_transactions`` per payout abbinati in banca."""
    if not payout_ids:
        return None
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_payout_transactions'",
    )
    if cur.fetchone() is None:
        return None
    placeholders = ",".join("?" * len(payout_ids))
    rows = conn.execute(
        f"""
        SELECT DISTINCT shopify_order_id, order_name
        FROM shopify_payout_transactions
        WHERE shopify_payout_id IN ({placeholders})
        ORDER BY order_name, shopify_order_id
        """,
        payout_ids,
    ).fetchall()
    labels: list[str] = []
    seen_labels: set[str] = set()
    for oid_raw, order_name in rows:
        label = str(order_name).strip() if order_name else ""
        if not label and oid_raw is not None:
            s = str(oid_raw).strip()
            if s.isdigit():
                label = f"#{s}"
            elif s:
                label = s
        if label and label not in seen_labels:
            seen_labels.add(label)
            labels.append(label)
    return "|".join(labels) if labels else None


def _backfill_shopify_labels_for_payout_matches(conn: sqlite3.Connection) -> int:
    """Allinea ``shopify_order_labels`` agli ordini presenti nel payout SP:."""
    cur = conn.execute(
        """
        SELECT id, reconcile_ref, shopify_payout_ids, shopify_order_labels
        FROM bank_transactions
        WHERE reconcile_ref LIKE 'SP:%'
           OR (shopify_payout_ids IS NOT NULL AND TRIM(shopify_payout_ids) != '')
        """
    )
    updated = 0
    for row in cur.fetchall():
        payout_ids = parse_shopify_payout_ids(
            reconcile_ref=row[1],
            shopify_payout_ids=row[2],
        )
        labels = _shopify_order_labels_from_payout_ids(conn, payout_ids)
        if not labels:
            continue
        stored = str(row[3] or "").strip()
        if stored == labels:
            continue
        stored_parts = {p.strip() for p in stored.split("|") if p.strip()} if stored else set()
        payout_parts = {p.strip() for p in labels.split("|") if p.strip()}
        if stored and stored_parts >= payout_parts:
            continue
        conn.execute(
            "UPDATE bank_transactions SET shopify_order_labels = ? WHERE id = ?",
            (labels, row[0]),
        )
        updated += 1
    return updated


def _shopify_order_labels_text(
    conn: sqlite3.Connection,
    shopify_ids: list[int],
) -> str | None:
    if not shopify_ids:
        return None
    placeholders = ",".join("?" * len(shopify_ids))
    cur = conn.execute(
        f"""
        SELECT shopify_order_id, order_label, order_name
        FROM shopify_orders
        WHERE shopify_order_id IN ({placeholders})
        """,
        shopify_ids,
    )
    by_id: dict[int, str] = {}
    for sid_raw, order_label, order_name in cur.fetchall():
        try:
            sid = int(sid_raw)
        except (TypeError, ValueError):
            continue
        by_id[sid] = (
            (str(order_label).strip() if order_label else "")
            or (str(order_name).strip() if order_name else "")
            or f"#{sid}"
        )
    labels = [by_id[sid] for sid in sorted(shopify_ids) if sid in by_id]
    return "|".join(labels) if labels else None


def _reconcile_ref_tiktok_payment_only(
    hit_rows: list[tuple[str | None, float, str | None]],
    *,
    booking_iso: str,
) -> str:
    """Riferimento banca quando l'abbinamento è solo data+importo TikTok (senza ordine Shopify)."""
    pids: list[str] = []
    seen: set[str] = set()
    for _tid, _pamt, pid in hit_rows:
        ps = _pay_pid_str(pid)
        if ps and ps not in seen:
            seen.add(ps)
            pids.append(ps)
    if len(pids) == 1:
        return f"TT:{pids[0]}"
    if len(pids) > 1:
        return "TT:" + "|".join(sorted(pids))
    _tid0, pamt0, _ = hit_rows[0]
    tid0 = _tid_str(_tid0)
    if tid0:
        return f"TT:order={tid0}"
    return f"TT:{booking_iso}|{pamt0:.2f}"


def _load_shopify_payouts_by_date(
    conn: sqlite3.Connection,
) -> tuple[dict[str, list[tuple[str, float, str]]], int, int]:
    """Indice payout Shopify per data contabile (``recon_payout_date``)."""
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_payments'"
    )
    if cur.fetchone() is None:
        return {}, 0, 0

    rows = conn.execute(
        """
        SELECT shopify_payout_id, recon_payout_date, recon_payout_amount, status
        FROM shopify_payments
        WHERE recon_payout_date IS NOT NULL
          AND TRIM(CAST(recon_payout_date AS TEXT)) != ''
          AND recon_payout_amount IS NOT NULL
        """
    ).fetchall()
    stats = conn.execute(
        """
        SELECT
          COUNT(*) AS total,
          SUM(
            CASE
              WHEN recon_payout_date IS NOT NULL
                AND TRIM(CAST(recon_payout_date AS TEXT)) != ''
                AND recon_payout_amount IS NOT NULL
              THEN 1
              ELSE 0
            END
          ) AS date_amount
        FROM shopify_payments
        """
    ).fetchone()

    by_date: dict[str, list[tuple[str, float, str]]] = defaultdict(list)
    for prow in rows:
        piso = _iso_date(prow["recon_payout_date"])
        if not piso:
            continue
        try:
            pamt = float(prow["recon_payout_amount"])
        except (TypeError, ValueError):
            continue
        pid = _pay_pid_str(prow["shopify_payout_id"])
        if not pid:
            continue
        status = str(prow["status"] or "").strip().upper()
        by_date[piso].append((pid, pamt, status))

    total = int(stats["total"] or 0)
    date_amount = int(stats["date_amount"] or 0)
    return by_date, total, date_amount


def _match_shopify_payout_hits(
    pool: list[tuple[str, float, str]],
    credit: float,
    *,
    amount_tolerance: float,
    max_commission_gap: float | None,
) -> list[tuple[str, float, str]]:
    hits: list[tuple[str, float, str]] = []
    for pid, pamt, status in pool:
        if status and status != "PAID":
            continue
        if _payment_amount_matches_bank_credit(
            pamt,
            credit,
            amount_tolerance=amount_tolerance,
            max_commission_gap=max_commission_gap,
        ):
            hits.append((pid, pamt, status))
    return hits


def _dedupe_shopify_payout_assignments(conn: sqlite3.Connection) -> int:
    """Un payout Shopify non può alimentare più righe banca: resta il match migliore."""
    rows = conn.execute(
        """
        SELECT id, credit, shopify_payout_ids, reconcile_ref
        FROM bank_transactions
        WHERE shopify_payout_ids IS NOT NULL AND TRIM(shopify_payout_ids) != ''
        """
    ).fetchall()
    payout_to_banks: dict[str, list[tuple[int, float, str]]] = defaultdict(list)
    for bank_id, credit, payout_col, ref in rows:
        try:
            cr = float(credit or 0)
        except (TypeError, ValueError):
            cr = 0.0
        for pid in parse_shopify_payout_ids(shopify_payout_ids=payout_col):
            payout_to_banks[pid].append((int(bank_id), cr, str(ref or "")))

    cleared = 0
    for pid, banks in payout_to_banks.items():
        if len(banks) <= 1:
            continue
        pamt_row = conn.execute(
            "SELECT recon_payout_amount FROM shopify_payments WHERE shopify_payout_id = ?",
            (pid,),
        ).fetchone()
        if not pamt_row:
            continue
        try:
            pamt = float(pamt_row[0])
        except (TypeError, ValueError):
            continue

        def _rank(item: tuple[int, float, str]) -> tuple[int, int, float, int]:
            bank_id, credit, ref = item
            exact = abs(credit - pamt) <= 0.02
            sp_ref = (ref or "").upper().startswith("SP:")
            return (0 if exact else 1, 0 if sp_ref else 1, abs(credit - pamt), bank_id)

        banks.sort(key=_rank)
        for bank_id, _, ref in banks[1:]:
            row = conn.execute(
                """
                SELECT shopify_payout_ids, reconcile_ref
                FROM bank_transactions WHERE id = ?
                """,
                (bank_id,),
            ).fetchone()
            if not row:
                continue
            remaining = [
                p
                for p in parse_shopify_payout_ids(
                    reconcile_ref=row[1],
                    shopify_payout_ids=row[0],
                )
                if p != pid
            ]
            new_col = "|".join(remaining) if remaining else None
            ref_s = str(row[1] or "").strip()
            ref_u = ref_s.upper()
            new_ref = ref_s
            if ref_u == f"SP:{pid}" or ref_u == f"SP:{pid.upper()}":
                new_ref = None
            elif "|SP:" in ref_u or ref_u.startswith("SP:"):
                parts = [p for p in ref_s.split("|") if p.strip().upper() != f"SP:{pid}"]
                new_ref = "|".join(parts) if parts else None
            labels = None
            if new_ref and new_ref.upper().startswith("SH:"):
                sh_ids = [
                    int(p[3:])
                    for p in new_ref.split("|")
                    if p.strip().upper().startswith("SH:") and p[3:].isdigit()
                ]
                labels = _shopify_order_labels_text(conn, sh_ids)
            conn.execute(
                """
                UPDATE bank_transactions
                SET shopify_payout_ids = ?,
                    reconcile_ref = COALESCE(?, reconcile_ref),
                    shopify_order_labels = ?
                WHERE id = ?
                """,
                (new_col, new_ref, labels, bank_id),
            )
            cleared += 1
    return cleared


def run_bank_payment_match(
    db_path: Path,
    *,
    amount_tolerance: float = 0.02,
    max_commission_gap: float | None = None,
) -> BankMatchSummary:
    """Parte dagli incassi banca (credit > 0): cerca in ``tiktok_payments`` o ``shopify_payments``
    la **stessa data** e **importo** compatibile. TikTok ha priorità; se non c'è match TikTok
    prova i payout Shopify (``recon_payout_date`` / ``recon_payout_amount``)."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        ensure_extended_schema(conn)
        now = datetime.now(timezone.utc).isoformat()
        payment_to_tids, payment_to_fee = _load_payment_order_links(conn)
        shopify_by_date, shopify_pay_total, shopify_pay_date_amount = _load_shopify_payouts_by_date(conn)

        tt_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tiktok_payments'"
        ).fetchone()
        pay_total = pay_date_amount = pay_with_oid = 0
        payments_by_date: dict[str, list[tuple[str | None, float, str | None]]] = defaultdict(list)
        if tt_table is not None:
            tt_cols = {r[1] for r in conn.execute("PRAGMA table_info(tiktok_payments)").fetchall()}
            if {"recon_payment_date", "recon_payment_amount"} <= tt_cols:
                pay_pid_sql = (
                    "tiktok_payment_id"
                    if "tiktok_payment_id" in tt_cols
                    else "CAST(NULL AS TEXT) AS tiktok_payment_id"
                )
                pay_cur = conn.execute(
                    f"""
                    SELECT tiktok_order_id, recon_payment_date, recon_payment_amount,
                           {pay_pid_sql}
                    FROM tiktok_payments
                    WHERE recon_payment_date IS NOT NULL
                      AND TRIM(CAST(recon_payment_date AS TEXT)) != ''
                      AND recon_payment_amount IS NOT NULL
                      AND TRIM(CAST(recon_payment_amount AS TEXT)) != ''
                    """
                )
                for prow in pay_cur.fetchall():
                    tid = _tid_str(prow["tiktok_order_id"])
                    piso = _iso_date(prow["recon_payment_date"])
                    if not piso:
                        continue
                    try:
                        pamt = float(prow["recon_payment_amount"])
                    except (TypeError, ValueError):
                        continue
                    pid = _pay_pid_str(prow["tiktok_payment_id"])
                    payments_by_date[piso].append((tid, pamt, pid))

                stats = conn.execute(
                    """
                    SELECT
                      COUNT(*) AS total,
                      SUM(
                        CASE
                          WHEN recon_payment_date IS NOT NULL
                            AND TRIM(CAST(recon_payment_date AS TEXT)) != ''
                            AND recon_payment_amount IS NOT NULL
                            AND TRIM(CAST(recon_payment_amount AS TEXT)) != ''
                          THEN 1
                          ELSE 0
                        END
                      ) AS date_amount,
                      SUM(
                        CASE
                          WHEN tiktok_order_id IS NOT NULL
                            AND TRIM(CAST(tiktok_order_id AS TEXT)) != ''
                            AND recon_payment_date IS NOT NULL
                            AND TRIM(CAST(recon_payment_date AS TEXT)) != ''
                            AND recon_payment_amount IS NOT NULL
                            AND TRIM(CAST(recon_payment_amount AS TEXT)) != ''
                          THEN 1
                          ELSE 0
                        END
                      ) AS with_order_id
                    FROM tiktok_payments
                    """
                ).fetchone()
                pay_total = int(stats["total"] or 0)
                pay_date_amount = int(stats["date_amount"] or 0)
                pay_with_oid = int(stats["with_order_id"] or 0)

        bank_cur = conn.execute(
            """
            SELECT id, booking_date, credit
            FROM bank_transactions
            WHERE credit IS NOT NULL AND credit > 0
            ORDER BY booking_date, id
            """
        )
        bank_rows = bank_cur.fetchall()

        matched = ambiguous = 0
        matched_tt_only = 0
        matched_shopify = 0
        matched_paypal = 0
        matched_google = 0
        skipped_invalid_bank_row = 0
        skipped_no_tt_same_day_amount = 0
        skipped_no_sp_same_day_amount = 0
        skipped_tt_amount_order_mismatch = 0

        bank_credit_days: set[str] = set()
        for brow in bank_rows:
            try:
                cr = float(brow["credit"])
            except (TypeError, ValueError):
                continue
            bis = _iso_date(brow["booking_date"])
            if bis and cr > 0:
                bank_credit_days.add(bis)
        tiktok_payment_days = set(payments_by_date.keys())
        day_overlap = len(bank_credit_days & tiktok_payment_days)

        for brow in bank_rows:
            bank_id = int(brow["id"])
            try:
                credit = float(brow["credit"])
            except (TypeError, ValueError):
                skipped_invalid_bank_row += 1
                continue
            biso = _iso_date(brow["booking_date"])
            if not biso:
                skipped_invalid_bank_row += 1
                continue

            pool = payments_by_date.get(biso, [])
            hit_rows: list[tuple[str | None, float, str | None]] = []
            for tid, pamt, pay_pid in pool:
                if _payment_amount_matches_bank_credit(
                    pamt,
                    credit,
                    amount_tolerance=amount_tolerance,
                    max_commission_gap=max_commission_gap,
                ):
                    hit_rows.append((tid, pamt, pay_pid))

            if not hit_rows:
                sp_pool = shopify_by_date.get(biso, [])
                sp_hits = _match_shopify_payout_hits(
                    sp_pool,
                    credit,
                    amount_tolerance=amount_tolerance,
                    max_commission_gap=max_commission_gap,
                )
                if not sp_hits:
                    skipped_no_tt_same_day_amount += 1
                    skipped_no_sp_same_day_amount += 1
                    continue

                payout_ids = sorted({pid for pid, _, __ in sp_hits})
                ref_sp = "SP:" + "|".join(payout_ids) if len(payout_ids) > 1 else f"SP:{payout_ids[0]}"
                payout_ids_text = "|".join(payout_ids)
                sp_order_labels = _shopify_order_labels_from_payout_ids(conn, payout_ids)
                existing_ref = conn.execute(
                    "SELECT COALESCE(reconcile_ref, '') FROM bank_transactions WHERE id = ?",
                    (bank_id,),
                ).fetchone()[0]
                if _is_auto_generated_reconcile_ref(existing_ref):
                    conn.execute(
                        """
                        UPDATE bank_transactions
                        SET reconcile_ref = ?, shopify_payout_ids = ?,
                            tiktok_fee_amount = NULL, tiktok_payment_ids = NULL,
                            shopify_order_labels = ?
                        WHERE id = ?
                        """,
                        (ref_sp, payout_ids_text, sp_order_labels, bank_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE bank_transactions
                        SET shopify_payout_ids = ?, shopify_order_labels = COALESCE(?, shopify_order_labels),
                            tiktok_fee_amount = NULL, tiktok_payment_ids = NULL
                        WHERE id = ?
                        """,
                        (payout_ids_text, sp_order_labels, bank_id),
                    )
                matched += 1
                matched_shopify += 1
                if len(sp_hits) > 1:
                    ambiguous += 1
                continue

            seen_pid: set[str] = set()
            payment_ids: list[str] = []
            for _, _, pay_pid in hit_rows:
                if pay_pid and pay_pid not in seen_pid:
                    seen_pid.add(pay_pid)
                    payment_ids.append(pay_pid)

            seen_tid: set[str] = set()
            tiktok_ids: list[str] = []
            for tid, _, __ in hit_rows:
                if tid and tid not in seen_tid:
                    seen_tid.add(tid)
                    tiktok_ids.append(tid)
            for pay_pid in payment_ids:
                for tid in payment_to_tids.get(pay_pid, []):
                    if tid not in seen_tid:
                        seen_tid.add(tid)
                        tiktok_ids.append(tid)

            fee_total = round(sum(payment_to_fee.get(pid, 0.0) for pid in payment_ids), 2)
            bank_fee_amount = fee_total if payment_ids else None
            bank_payment_ids = "|".join(sorted(payment_ids)) if payment_ids else None

            shopify_ids: list[int] = []
            seen_sid: set[int] = set()
            for tid in tiktok_ids:
                cur_s = conn.execute(
                    """
                    SELECT shopify_order_id FROM shopify_orders
                    WHERE TRIM(CAST(tiktok_order_id AS TEXT)) = ?
                    """,
                    (tid,),
                )
                for r in cur_s.fetchall():
                    sid = int(r["shopify_order_id"])
                    if sid not in seen_sid:
                        seen_sid.add(sid)
                        shopify_ids.append(sid)
            shopify_ids = filter_unassigned_shopify_order_ids(
                conn, shopify_ids, exclude_bank_id=bank_id
            )
            shopify_labels_text = _shopify_order_labels_text(conn, shopify_ids)

            if not shopify_ids:
                ref_tt = _reconcile_ref_tiktok_payment_only(hit_rows, booking_iso=biso)
                existing_ref = conn.execute(
                    "SELECT COALESCE(reconcile_ref, '') FROM bank_transactions WHERE id = ?",
                    (bank_id,),
                ).fetchone()[0]
                if _is_auto_generated_reconcile_ref(existing_ref):
                    conn.execute(
                        """
                        UPDATE bank_transactions
                        SET reconcile_ref = ?, tiktok_fee_amount = ?, tiktok_payment_ids = ?,
                            shopify_order_labels = NULL, shopify_payout_ids = NULL
                        WHERE id = ?
                        """,
                        (ref_tt, bank_fee_amount, bank_payment_ids, bank_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE bank_transactions
                        SET tiktok_fee_amount = ?, tiktok_payment_ids = ?,
                            shopify_order_labels = NULL, shopify_payout_ids = NULL
                        WHERE id = ?
                        """,
                        (bank_fee_amount, bank_payment_ids, bank_id),
                    )
                matched += 1
                matched_tt_only += 1
                n_distinct_pid = len({ps for *_, p in hit_rows if (ps := _pay_pid_str(p))})
                if len(tiktok_ids) > 1 or len(hit_rows) > 1 or n_distinct_pid > 1:
                    ambiguous += 1
                continue

            order_totals: list[float] = []
            for sid in shopify_ids:
                tr = conn.execute(
                    "SELECT total_sales FROM shopify_orders WHERE shopify_order_id = ?",
                    (sid,),
                ).fetchone()
                if tr is not None and tr[0] is not None:
                    try:
                        order_totals.append(float(tr[0]))
                    except (TypeError, ValueError):
                        pass
            amount_ok, _amount_reason = bank_credit_matches_order_totals(
                credit,
                order_totals,
                amount_tolerance=amount_tolerance,
                max_commission_gap=max_commission_gap,
            )
            if not amount_ok:
                ref_tt = _reconcile_ref_tiktok_payment_only(hit_rows, booking_iso=biso)
                existing_ref = conn.execute(
                    "SELECT COALESCE(reconcile_ref, '') FROM bank_transactions WHERE id = ?",
                    (bank_id,),
                ).fetchone()[0]
                if _is_auto_generated_reconcile_ref(existing_ref):
                    conn.execute(
                        """
                        UPDATE bank_transactions
                        SET reconcile_ref = ?, tiktok_fee_amount = ?, tiktok_payment_ids = ?,
                            shopify_order_labels = NULL, order_label = NULL,
                            shopify_payout_ids = NULL
                        WHERE id = ?
                        """,
                        (ref_tt, bank_fee_amount, bank_payment_ids, bank_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE bank_transactions
                        SET tiktok_fee_amount = ?, tiktok_payment_ids = ?,
                            shopify_order_labels = NULL, order_label = NULL,
                            shopify_payout_ids = NULL
                        WHERE id = ?
                        """,
                        (bank_fee_amount, bank_payment_ids, bank_id),
                    )
                matched += 1
                matched_tt_only += 1
                skipped_tt_amount_order_mismatch += 1
                ambiguous += 1
                continue

            matched += 1
            if len(tiktok_ids) > 1:
                ambiguous += 1

            ref_value = "|".join(f"SH:{sid}" for sid in sorted(shopify_ids))
            existing_ref = conn.execute(
                "SELECT COALESCE(reconcile_ref, '') FROM bank_transactions WHERE id = ?",
                (bank_id,),
            ).fetchone()[0]
            if _is_auto_generated_reconcile_ref(existing_ref):
                conn.execute(
                    """
                    UPDATE bank_transactions
                    SET reconcile_ref = ?, tiktok_fee_amount = ?, tiktok_payment_ids = ?,
                        shopify_order_labels = ?, shopify_payout_ids = NULL
                    WHERE id = ?
                    """,
                    (ref_value, bank_fee_amount, bank_payment_ids, shopify_labels_text, bank_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE bank_transactions
                    SET tiktok_fee_amount = ?, tiktok_payment_ids = ?, shopify_order_labels = ?,
                        shopify_payout_ids = NULL
                    WHERE id = ?
                    """,
                    (bank_fee_amount, bank_payment_ids, shopify_labels_text, bank_id),
                )

            for sid in shopify_ids:
                r_recon = conn.execute(
                    """
                    SELECT shopify_tiktok_tag_id, tiktok_principal_payment_amount,
                           tiktok_principal_payment_date
                    FROM reconciliation_orders
                    WHERE shopify_order_id = ?
                    """,
                    (sid,),
                ).fetchone()
                if r_recon is not None:
                    tid_s = (
                        str(r_recon["shopify_tiktok_tag_id"]).strip()
                        if r_recon["shopify_tiktok_tag_id"] is not None
                        else None
                    )
                    try:
                        principal = (
                            float(r_recon["tiktok_principal_payment_amount"])
                            if r_recon["tiktok_principal_payment_amount"] is not None
                            else None
                        )
                    except (TypeError, ValueError):
                        principal = None
                    pdate = (
                        str(r_recon["tiktok_principal_payment_date"]).strip()
                        if r_recon["tiktok_principal_payment_date"] is not None
                        else None
                    )
                else:
                    tid_s = None
                    principal = None
                    pdate = None
                    r_so = conn.execute(
                        "SELECT tiktok_order_id FROM shopify_orders WHERE shopify_order_id = ?",
                        (sid,),
                    ).fetchone()
                    if r_so and r_so["tiktok_order_id"] is not None:
                        tid_s = str(r_so["tiktok_order_id"]).strip()
                    pay_row = None
                    if tid_s:
                        pay_row = conn.execute(
                            """
                            SELECT recon_payment_amount, recon_payment_date
                            FROM tiktok_payments
                            WHERE TRIM(CAST(tiktok_order_id AS TEXT)) = ?
                            ORDER BY
                              (CASE WHEN recon_payment_amount IS NULL OR TRIM(CAST(recon_payment_amount AS TEXT)) = ''
                                THEN NULL ELSE CAST(recon_payment_amount AS REAL) END) DESC,
                              TRIM(CAST(recon_payment_date AS TEXT)) DESC
                            LIMIT 1
                            """,
                            (tid_s,),
                        ).fetchone()
                    if pay_row is not None:
                        try:
                            principal = float(pay_row["recon_payment_amount"])
                        except (TypeError, ValueError):
                            principal = None
                        pdate = (
                            str(pay_row["recon_payment_date"]).strip()
                            if pay_row["recon_payment_date"] is not None
                            else None
                        )

                diff = None
                within = 0
                if principal is not None:
                    diff = principal - credit
                    mg = _max_gap_for_amount(principal, max_commission_gap)
                    if abs(diff) <= amount_tolerance:
                        within = 1
                    elif 0 < diff <= mg:
                        within = 1

                is_ambiguous_order = 1 if len(shopify_ids) > 1 else 0
                note = "Match da incasso banca (tiktok_payments: data + importo)."
                if is_ambiguous_order:
                    note += " Più ordini Shopify sullo stesso movimento banca."

                conn.execute(
                    """
                    INSERT INTO reconciliation_matches (
                      shopify_order_id, tiktok_order_id, tiktok_principal_amount,
                      tiktok_principal_date, bank_transaction_id, bank_credit,
                      amount_diff_tiktok_minus_bank, match_within_tolerance, ambiguous,
                      plausible_bank_ids, notes, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                    ON CONFLICT(shopify_order_id) DO UPDATE SET
                      tiktok_order_id=excluded.tiktok_order_id,
                      tiktok_principal_amount=excluded.tiktok_principal_amount,
                      tiktok_principal_date=excluded.tiktok_principal_date,
                      bank_transaction_id=excluded.bank_transaction_id,
                      bank_credit=excluded.bank_credit,
                      amount_diff_tiktok_minus_bank=excluded.amount_diff_tiktok_minus_bank,
                      match_within_tolerance=excluded.match_within_tolerance,
                      ambiguous=excluded.ambiguous,
                      plausible_bank_ids=NULL,
                      notes=excluded.notes,
                      receipt_id=reconciliation_matches.receipt_id,
                      updated_at=excluded.updated_at
                    """,
                    (
                        sid,
                        tid_s,
                        principal,
                        pdate,
                        bank_id,
                        credit,
                        diff,
                        within,
                        is_ambiguous_order,
                        note,
                        now,
                    ),
                )

        _backfill_shopify_labels_for_payout_matches(conn)
        _dedupe_shopify_payout_assignments(conn)
        clear_shopify_match_from_outgoing_bank_rows(conn)

        # Bonifici banca da PayPal ↔ trasferimenti PayPal verso banca
        # (stesso importo al centesimo, stessa data / +pochi giorni).
        from tiktok_shopify_reconcile.paypal_bank_match import run_paypal_bank_match

        pp_bank = run_paypal_bank_match(
            conn,
            amount_tolerance=amount_tolerance,
        )
        matched_paypal = pp_bank.matched
        matched += matched_paypal
        ambiguous += pp_bank.ambiguous

        # Accrediti Google Ireland (YouTube ads) → note PN + Reg PN.
        from tiktok_shopify_reconcile.google_bank_pn import run_google_bank_pn_notes

        goog = run_google_bank_pn_notes(conn)
        matched_google = goog.pn_notes_created
        matched += matched_google

        from tiktok_shopify_reconcile.receipt_archive_import import (
            backfill_bank_regiva_from_index,
        )

        backfill_bank_regiva_from_index(conn)
        rebuild_reconciliation_detail_view(conn)
        conn.commit()
    finally:
        conn.close()

    skipped_total = (
        skipped_invalid_bank_row + skipped_no_tt_same_day_amount
    )
    return BankMatchSummary(
        matched=matched,
        ambiguous=ambiguous,
        skipped_no_tiktok_payment=skipped_total,
        updated_rows=len(bank_rows),
        tiktok_payments_total=pay_total,
        tiktok_payments_date_amount=pay_date_amount,
        tiktok_payments_with_order_id=pay_with_oid,
        bank_credit_calendar_days=len(bank_credit_days),
        tiktok_payment_calendar_days=len(tiktok_payment_days),
        calendar_day_overlap=day_overlap,
        skipped_invalid_bank_row=skipped_invalid_bank_row,
        skipped_no_tt_same_day_amount=skipped_no_tt_same_day_amount,
        skipped_tt_hit_no_shopify_order=0,
        matched_tt_payment_only=matched_tt_only,
        matched_shopify_payout=matched_shopify,
        matched_paypal_payout=matched_paypal,
        matched_google_yt_pn=matched_google,
        shopify_payments_total=shopify_pay_total,
        shopify_payments_date_amount=shopify_pay_date_amount,
        skipped_no_shopify_payout_same_day_amount=skipped_no_sp_same_day_amount,
        skipped_tt_amount_order_mismatch=skipped_tt_amount_order_mismatch,
    )
