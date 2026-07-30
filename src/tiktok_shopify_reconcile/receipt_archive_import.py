"""Import ricevute REGIVA da PDF archivio (es. cartella FAT 2025)."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from tiktok_shopify_reconcile.database import ensure_shopify_table, quote_ident
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

_RE_RICEVUTA = re.compile(r"Ricevuta\s*:\s*(\d+)", re.IGNORECASE)
_RE_ORDINE = re.compile(
    r"Ordine\s+(?:(?:GB|GoodBarber)\s+)?(#[0-9]+|VS-\d+|S-\d+)",
    re.IGNORECASE,
)
_RE_DATA = re.compile(r"Data\s*:\s*(\d{2}/\d{2}/\d{4})", re.IGNORECASE)
_RE_RICEVUTA_A = re.compile(r"NIXXIS S\.r\.l\s+(.+)", re.IGNORECASE)
_RE_ORDINE_CUSTOMER = re.compile(
    r"Ordine\s+(?!(?:GB|GoodBarber)\s)(?!#[0-9])(?!VS-\d)(?!S-\d)"
    r"([A-Za-zÀ-ÿ][A-Za-zÀ-ÿ .'-]{2,60}?)"
    r"(?:\s*\n|\s{2,})",
    re.IGNORECASE,
)
_RE_TOTALE_GROSS = re.compile(
    r"Totale\s*\(IVA inclusa\)\s*[€\s]*([\d.,]+)",
    re.IGNORECASE,
)


@dataclass
class ParsedReceiptArchive:
    regiva_number: int
    order_label: str
    receipt_date: str | None = None
    source_filename: str = ""
    payment_channel: str = ""
    payment_prefix: str = ""
    customer_name_hint: str = ""
    total_gross: float | None = None


@dataclass
class ReceiptArchiveImportSummary:
    scanned: int = 0
    parsed: int = 0
    inserted: int = 0
    updated: int = 0
    skipped_no_order: int = 0
    skipped_unreadable: int = 0
    shopify_linked: int = 0
    receipts_synced: int = 0
    bank_rows_updated: int = 0
    errors: list[str] = field(default_factory=list)


def _extract_pdf_text(path: Path) -> str:
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        parts: list[str] = []
        for page in pdf.pages:
            parts.append(page.extract_text() or "")
        return "\n".join(parts)


def normalize_receipt_order_label(order_label: object) -> str:
    """
    Etichetta ordine canonica per indice e lookup Shopify.

    Alcuni PDF TikTok estraggono ``S-1027`` invece di ``VS-1027`` (V persa nel layout).
    """
    label = str(order_label or "").strip()
    if not label:
        return ""
    if label.startswith("#"):
        return label
    upper = label.upper()
    if upper.startswith("S-") and not upper.startswith("VS-"):
        return f"VS-{label[2:]}"
    if upper.startswith("VS-"):
        return f"VS-{label[3:]}"
    return label


def _parse_euro_amount(value: object) -> float | None:
    s = str(value or "").strip().replace("€", "").replace(" ", "")
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _customer_name_tokens(name: object) -> set[str]:
    import unicodedata

    s = unicodedata.normalize("NFKD", str(name or ""))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^A-Za-z0-9 ]+", " ", s)
    return {t for t in s.upper().split() if len(t) >= 2}


def _customer_names_match(hint: object, *candidates: object) -> bool:
    tokens = _customer_name_tokens(hint)
    if len(tokens) < 2:
        return False
    for cand in candidates:
        found = _customer_name_tokens(cand)
        if tokens.issubset(found) or found.issubset(tokens):
            return True
    return False


def resolve_shopify_order_from_receipt_hints(
    conn: sqlite3.Connection,
    *,
    customer_name: str,
    total_gross: float,
    receipt_date: str | None = None,
) -> tuple[int | None, str]:
    """
    Quando il PDF ha solo «Ordine Nome Cognome» (senza #/VS-), risolve via importo + cliente.
    """
    ensure_shopify_table(conn)
    rows = conn.execute(
        """
        SELECT shopify_order_id,
               COALESCE(order_label, order_name, '#' || shopify_order_id) AS lbl,
               total_sales,
               COALESCE(customer_name, '') AS cust,
               COALESCE(shipping_name, '') AS ship,
               substr(
                 COALESCE(NULLIF(TRIM(order_date), ''), NULLIF(TRIM(paid_at), ''),
                          NULLIF(TRIM(order_created_at), '')),
                 1, 10
               ) AS odt
        FROM shopify_orders
        WHERE total_sales IS NOT NULL
          AND ABS(total_sales - ?) <= 0.02
        ORDER BY shopify_order_id DESC
        """,
        (total_gross,),
    ).fetchall()
    matches: list[tuple[int, str, str]] = []
    for sid, lbl, _total, cust, ship, odt in rows:
        if not _customer_names_match(customer_name, cust, ship):
            continue
        matches.append((int(sid), str(lbl or ""), str(odt or "")))
    if not matches:
        return None, ""
    if len(matches) == 1 or not receipt_date:
        return matches[0][0], matches[0][1]

    def _day_dist(odt: str) -> int:
        if not odt or len(odt) < 10:
            return 9999
        try:
            from datetime import datetime

            return abs(
                (datetime.strptime(odt[:10], "%Y-%m-%d") - datetime.strptime(
                    receipt_date[:10], "%Y-%m-%d"
                )).days
            )
        except ValueError:
            return 9999

    sid, lbl, _ = min(matches, key=lambda m: _day_dist(m[2]))
    return sid, lbl


def parse_payment_channel_from_receipt_text(text: str) -> str:
    """Canale incasso da riga «Ricevuta a:» (es. TIK TOK, PAYPAL x CLIENTE PRIVATO)."""
    m = _RE_RICEVUTA_A.search(text)
    if not m:
        return ""
    return m.group(1).strip().split("\n", 1)[0].strip()


def payment_channel_to_prefix(channel: str) -> str:
    """Mappa canale ricevuta → prefisso reg PN (T/P/B/K/S/C)."""
    low = " ".join(str(channel or "").lower().split())
    if "tik tok" in low or low == "tiktok":
        return "T"
    if "paypal" in low:
        return "P"
    if "klarna" in low:
        return "K"
    if "shoppay" in low or "shop pay" in low:
        return "S"
    if "conto corrente" in low:
        return "B"
    if "contanti" in low:
        return "C"
    return ""


def format_regiva_pn(prefix: object, regiva_number: object) -> str:
    p = str(prefix or "").strip().upper()
    n = str(regiva_number).strip()
    if not n:
        return ""
    return f"{p}{n}" if p else n


_REGIVA_PREFIXES = frozenset("SPBTCK")


def plain_regiva_number(display: object) -> str:
    """Numero senza prefisso canale (``S342`` → ``342``, ``T186`` → ``186``)."""
    s = str(display or "").strip()
    if len(s) >= 2 and s[0] in _REGIVA_PREFIXES and s[1:].isdigit():
        return s[1:]
    return s


def _index_info_dict(
    *,
    regiva_year: int,
    regiva_number: int,
    order_label: str,
    shopify_order_id: object = None,
    payment_prefix: object = None,
) -> dict[str, object]:
    prefix = str(payment_prefix or "").strip().upper()
    return {
        "regiva_year": int(regiva_year),
        "regiva_number": int(regiva_number),
        "order_label": str(order_label or ""),
        "shopify_order_id": int(shopify_order_id) if shopify_order_id is not None else None,
        "payment_prefix": prefix,
    }


def parse_receipt_archive_text(
    text: str,
    *,
    filename: str = "",
) -> ParsedReceiptArchive | None:
    if not text.strip():
        return None
    reg_m = _RE_RICEVUTA.search(text)
    ord_m = _RE_ORDINE.search(text)
    regiva_number: int | None = None
    if reg_m:
        regiva_number = int(reg_m.group(1))
    elif filename:
        stem = Path(filename).stem
        if stem.isdigit():
            regiva_number = int(stem)
    if regiva_number is None:
        return None
    order_label = ""
    customer_name_hint = ""
    total_gross = _parse_euro_amount(_RE_TOTALE_GROSS.search(text).group(1)) if _RE_TOTALE_GROSS.search(text) else None
    if ord_m:
        order_label = normalize_receipt_order_label(ord_m.group(1).strip())
    else:
        cust_m = _RE_ORDINE_CUSTOMER.search(text)
        if cust_m is None:
            return None
        customer_name_hint = cust_m.group(1).strip()
    date_m = _RE_DATA.search(text)
    receipt_date: str | None = None
    if date_m:
        d, m, y = date_m.group(1).split("/")
        receipt_date = f"{y}-{m}-{d}"
    payment_channel = parse_payment_channel_from_receipt_text(text)
    payment_prefix = payment_channel_to_prefix(payment_channel)
    return ParsedReceiptArchive(
        regiva_number=regiva_number,
        order_label=order_label,
        receipt_date=receipt_date,
        source_filename=filename or "",
        payment_channel=payment_channel,
        payment_prefix=payment_prefix,
        customer_name_hint=customer_name_hint,
        total_gross=total_gross,
    )


def parse_receipt_archive_pdf(path: Path) -> ParsedReceiptArchive | None:
    """Estrae numero ricevuta REGIVA e etichetta ordine (#NNNN o VS-NNNN) dal PDF."""
    try:
        text = _extract_pdf_text(path)
    except Exception:
        return None
    return parse_receipt_archive_text(text, filename=path.name)


def resolve_shopify_order_id(conn: sqlite3.Connection, order_label: str) -> int | None:
    label = normalize_receipt_order_label(order_label)
    if not label:
        return None
    candidates = [label]
    if label.startswith("#"):
        candidates.append(label[1:])
    else:
        candidates.append(f"#{label}")
    canon = normalize_receipt_order_label(label)
    if canon and canon not in candidates:
        candidates.append(canon)
    for cand in candidates:
        row = conn.execute(
            """
            SELECT shopify_order_id FROM shopify_orders
            WHERE TRIM(COALESCE(order_name, '')) = ?
               OR TRIM(COALESCE(order_label, '')) = ?
            LIMIT 1
            """,
            (cand, cand),
        ).fetchone()
        if row and row[0] is not None:
            try:
                return int(row[0])
            except (TypeError, ValueError):
                continue
    return None


def upsert_receipt_regiva_index(
    conn: sqlite3.Connection,
    *,
    regiva_year: int,
    parsed: ParsedReceiptArchive,
    shopify_order_id: int | None,
    imported_at: str,
) -> str:
    """Inserisce/aggiorna indice. Restituisce ``inserted`` | ``updated``."""
    existing = conn.execute(
        """
        SELECT id FROM receipt_regiva_index
        WHERE regiva_year = ? AND regiva_number = ?
        """,
        (regiva_year, parsed.regiva_number),
    ).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE receipt_regiva_index
            SET order_label = ?, shopify_order_id = ?, receipt_date = ?,
                source_filename = ?, payment_channel = ?, payment_prefix = ?,
                imported_at = ?
            WHERE id = ?
            """,
            (
                parsed.order_label,
                shopify_order_id,
                parsed.receipt_date,
                parsed.source_filename,
                parsed.payment_channel or None,
                parsed.payment_prefix or None,
                imported_at,
                existing[0],
            ),
        )
        return "updated"
    conn.execute(
        """
        INSERT INTO receipt_regiva_index (
          regiva_year, regiva_number, order_label, shopify_order_id,
          receipt_date, source_filename, payment_channel, payment_prefix,
          imported_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            regiva_year,
            parsed.regiva_number,
            parsed.order_label,
            shopify_order_id,
            parsed.receipt_date,
            parsed.source_filename,
            parsed.payment_channel or None,
            parsed.payment_prefix or None,
            imported_at,
        ),
    )
    return "inserted"


def sync_regiva_index_from_receipt(
    conn: sqlite3.Connection,
    shopify_order_id: int,
    *,
    imported_at: str | None = None,
) -> bool:
    """Allinea ``receipt_regiva_index`` da riga ``receipts`` + ordine Shopify."""
    from tiktok_shopify_reconcile.receipt_build import (
        format_payment_channel,
        order_year_and_iso,
    )

    row = conn.execute(
        """
        SELECT r.regiva_year, r.regiva_number, r.pdf_relpath,
               COALESCE(r.order_name, s.order_label, s.order_name) AS lbl,
               s.order_date, s.paid_at, s.order_created_at,
               s.payment_method, s.tiktok_order_id
        FROM receipts r
        JOIN shopify_orders s ON s.shopify_order_id = r.shopify_order_id
        WHERE r.shopify_order_id = ?
        """,
        (int(shopify_order_id),),
    ).fetchone()
    if not row:
        return False
    regiva_year, regiva_number, pdf_relpath, order_label, od, pa, oc, pm, tid = row
    _, iso = order_year_and_iso(od, pa, oc)
    receipt_date = iso[:10] if iso else None
    rel = str(pdf_relpath or "").replace("\\", "/")
    source_filename = Path(rel).name if rel else ""
    payment_channel = format_payment_channel(pm, tiktok_order_id=tid)
    payment_prefix = payment_channel_to_prefix(payment_channel)
    parsed = ParsedReceiptArchive(
        regiva_number=int(regiva_number),
        order_label=normalize_receipt_order_label(str(order_label or "")),
        receipt_date=receipt_date,
        source_filename=source_filename,
        payment_channel=payment_channel,
        payment_prefix=payment_prefix,
    )
    ts = imported_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    upsert_receipt_regiva_index(
        conn,
        regiva_year=int(regiva_year),
        parsed=parsed,
        shopify_order_id=int(shopify_order_id),
        imported_at=ts,
    )
    return True


def backfill_regiva_index_from_receipts(
    conn: sqlite3.Connection,
    *,
    regiva_year: int | None = None,
) -> int:
    """Popola/aggiorna l'indice REGIVA da tutte le righe ``receipts`` (opz. filtro anno)."""
    ensure_extended_schema(conn)
    params: list[object] = []
    where = ""
    if regiva_year is not None:
        where = "WHERE r.regiva_year = ?"
        params.append(int(regiva_year))
    rows = conn.execute(
        f"""
        SELECT r.shopify_order_id
        FROM receipts r
        {where}
        ORDER BY r.regiva_year, r.regiva_number, r.shopify_order_id
        """,
        params,
    ).fetchall()
    imported_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    n = 0
    for (sid,) in rows:
        if sid is not None and sync_regiva_index_from_receipt(
            conn, int(sid), imported_at=imported_at
        ):
            n += 1
    return n


def sync_receipts_from_index(
    conn: sqlite3.Connection,
    *,
    regiva_year: int,
    shopify_order_id: int,
    regiva_number: int,
    order_label: str,
    imported_at: str,
) -> bool:
    """Allinea tabella ``receipts`` se l'ordine esiste e manca o ha numero diverso."""
    row = conn.execute(
        "SELECT id, regiva_number FROM receipts WHERE shopify_order_id = ?",
        (shopify_order_id,),
    ).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO receipts (
              shopify_order_id, order_name, regiva_year, regiva_number,
              created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (shopify_order_id, order_label, regiva_year, regiva_number, imported_at),
        )
        return True
    if int(row[1]) != regiva_number:
        conn.execute(
            """
            UPDATE receipts
            SET regiva_number = ?, regiva_year = ?, order_name = COALESCE(order_name, ?)
            WHERE id = ?
            """,
            (regiva_number, regiva_year, order_label, row[0]),
        )
        return True
    return False


def ensure_regiva_index_for_shopify_orders(
    conn: sqlite3.Connection,
    shopify_order_ids: list[int],
) -> int:
    """Allinea l'indice da ``receipts`` per ordini collegati (qualsiasi ``regiva_year``)."""
    if not shopify_order_ids:
        return 0
    placeholders = ",".join("?" * len(shopify_order_ids))
    missing = [
        int(r[0])
        for r in conn.execute(
            f"""
            SELECT r.shopify_order_id
            FROM receipts r
            LEFT JOIN receipt_regiva_index i ON i.shopify_order_id = r.shopify_order_id
            WHERE r.shopify_order_id IN ({placeholders})
              AND i.id IS NULL
            """,
            shopify_order_ids,
        ).fetchall()
        if r[0] is not None
    ]
    n = 0
    for sid in missing:
        if sync_regiva_index_from_receipt(conn, sid):
            n += 1
    return n


def regiva_index_by_shopify_ids(
    conn: sqlite3.Connection,
    shopify_order_ids: list[int],
) -> dict[int, dict[str, object]]:
    """Lookup indice per ``shopify_order_id`` — non filtra per anno di lavoro."""
    if not shopify_order_ids:
        return {}
    placeholders = ",".join("?" * len(shopify_order_ids))
    rows = conn.execute(
        f"""
        SELECT i.shopify_order_id, i.regiva_year, i.regiva_number, i.order_label,
               COALESCE(i.payment_prefix, '')
        FROM receipt_regiva_index i
        LEFT JOIN shopify_orders s ON s.shopify_order_id = i.shopify_order_id
        WHERE i.shopify_order_id IN ({placeholders})
        ORDER BY i.shopify_order_id,
          CASE
            WHEN CAST(substr(COALESCE(s.order_date, ''), 1, 4) AS INTEGER) = i.regiva_year
            THEN 0 ELSE 1
          END,
          i.regiva_year DESC,
          i.regiva_number DESC
        """,
        shopify_order_ids,
    ).fetchall()
    out: dict[int, dict[str, object]] = {}
    for sid, year, num, label, prefix in rows:
        if sid is None:
            continue
        try:
            oid = int(sid)
        except (TypeError, ValueError):
            continue
        if oid in out:
            continue
        out[oid] = _index_info_dict(
            regiva_year=int(year),
            regiva_number=int(num),
            order_label=str(label or ""),
            shopify_order_id=oid,
            payment_prefix=prefix,
        )
    return out


def regiva_display_by_shopify_ids(
    conn: sqlite3.Connection,
    shopify_order_ids: list[int],
) -> dict[int, str]:
    """Mappa ``shopify_order_id`` → reg PN da indice FAT (es. ``T193``, ``S226``)."""
    if not shopify_order_ids:
        return {}
    by_id = regiva_index_by_shopify_ids(conn, shopify_order_ids)
    out: dict[int, str] = {}
    for oid, info in by_id.items():
        out[oid] = format_regiva_pn(info.get("payment_prefix"), info["regiva_number"])
    missing = [oid for oid in shopify_order_ids if oid not in out]
    if missing:
        for oid, info in _regiva_from_receipts_by_shopify_ids(conn, missing).items():
            if oid not in out:
                out[oid] = str(info["regiva_number"])
    return out


def shopify_order_ids_from_reconcile_ref(ref: object) -> list[int]:
    s = str(ref or "").strip()
    if not s:
        return []
    out: list[int] = []
    seen: set[int] = set()
    for part in s.split("|"):
        p = part.strip()
        if p.startswith("SH:") and p[3:].isdigit():
            oid = int(p[3:])
            if oid not in seen:
                seen.add(oid)
                out.append(oid)
    return out


def _parse_tiktok_payment_ids(
    reconcile_ref: object,
    tiktok_payment_ids: object,
) -> list[str]:
    """Payment ID TikTok da colonna DB o da ``TT:<payment_id>`` in reconcile_ref."""
    out: list[str] = []
    seen: set[str] = set()
    raw = str(tiktok_payment_ids or "").strip()
    if raw:
        for part in raw.split("|"):
            p = part.strip()
            if p and p not in seen:
                seen.add(p)
                out.append(p)
        return out
    ref = str(reconcile_ref or "").strip()
    if not ref.upper().startswith("TT:"):
        return []
    body = ref[3:].strip()
    if not body or body.upper().startswith("ORDER="):
        return []
    for part in body.split("|"):
        p = part.strip()
        if not p or p in seen:
            continue
        if p.isdigit() and len(p) >= 10:
            seen.add(p)
            out.append(p)
    return out


def _shopify_order_ids_from_tiktok_payment_ids(
    conn: sqlite3.Connection,
    payment_ids: list[str],
) -> list[int]:
    """Ordini Shopify collegati a payment ID TikTok (via tiktok_order_details)."""
    if not payment_ids:
        return []
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tiktok_order_details'",
    )
    if cur.fetchone() is None:
        return []
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tiktok_order_details)").fetchall()}
    if "payment_id" not in cols or "tiktok_order_id" not in cols:
        return []
    placeholders = ",".join("?" * len(payment_ids))
    tt_ids: list[str] = []
    seen_tid: set[str] = set()
    for tid_raw, in conn.execute(
        f"""
        SELECT DISTINCT tiktok_order_id
        FROM tiktok_order_details
        WHERE payment_id IN ({placeholders})
          AND tiktok_order_id IS NOT NULL
          AND TRIM(CAST(tiktok_order_id AS TEXT)) != ''
        """,
        payment_ids,
    ).fetchall():
        tid = str(tid_raw or "").strip()
        if tid and tid not in seen_tid:
            seen_tid.add(tid)
            tt_ids.append(tid)
    if not tt_ids:
        return []
    ensure_shopify_table(conn)
    tt_placeholders = ",".join("?" * len(tt_ids))
    out: list[int] = []
    seen_sid: set[int] = set()
    for sid_raw, in conn.execute(
        f"""
        SELECT shopify_order_id
        FROM shopify_orders
        WHERE TRIM(CAST(tiktok_order_id AS TEXT)) IN ({tt_placeholders})
          AND shopify_order_id IS NOT NULL
        """,
        tt_ids,
    ).fetchall():
        try:
            sid = int(str(sid_raw).strip())
        except (TypeError, ValueError):
            continue
        if sid not in seen_sid:
            seen_sid.add(sid)
            out.append(sid)
    return out


def linked_shopify_order_ids(
    conn: sqlite3.Connection,
    *,
    reconcile_ref: object,
    shopify_order_labels: object = None,
    order_label: object = None,
    shopify_payout_ids: object = None,
    tiktok_payment_ids: object = None,
) -> list[int]:
    """Ordini Shopify collegati a una riga estratto conto (SH:/SP:/TT: o etichette ordine)."""
    out: list[int] = []
    seen: set[int] = set()

    def add_oid(oid: int) -> None:
        if oid not in seen:
            seen.add(oid)
            out.append(oid)

    for oid in shopify_order_ids_from_reconcile_ref(reconcile_ref):
        add_oid(oid)

    ref_s = str(reconcile_ref or "").strip().upper()
    if "SP:" in ref_s or str(shopify_payout_ids or "").strip():
        from tiktok_shopify_reconcile.bank_match import parse_shopify_payout_ids

        payout_ids = parse_shopify_payout_ids(
            reconcile_ref=str(reconcile_ref or ""),
            shopify_payout_ids=str(shopify_payout_ids or "") or None,
        )
        if payout_ids:
            cur = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_payout_transactions'",
            )
            if cur.fetchone() is not None:
                placeholders = ",".join("?" * len(payout_ids))
                for oid_raw, in conn.execute(
                    f"""
                    SELECT DISTINCT shopify_order_id
                    FROM shopify_payout_transactions
                    WHERE shopify_payout_id IN ({placeholders})
                      AND shopify_order_id IS NOT NULL
                      AND TRIM(CAST(shopify_order_id AS TEXT)) != ''
                    """,
                    payout_ids,
                ).fetchall():
                    try:
                        add_oid(int(str(oid_raw).strip()))
                    except (TypeError, ValueError):
                        pass

    tt_pids = _parse_tiktok_payment_ids(reconcile_ref, tiktok_payment_ids)
    for oid in _shopify_order_ids_from_tiktok_payment_ids(conn, tt_pids):
        add_oid(oid)

    labels = effective_order_labels(shopify_order_labels, order_label)
    for lbl in labels:
        sid = resolve_shopify_order_id(conn, lbl)
        if sid is not None:
            add_oid(sid)
    return out


_STATEMENT_REG_PN_TABLES: tuple[str, ...] = (
    "bank_transactions",
    "paypal_transactions",
    "credit_card_transactions",
)


def sync_shopify_orders_reg_pn_from_statement(
    conn: sqlite3.Connection,
    *,
    table: str,
    tx_id: int,
    reg_pn: str | None,
) -> int:
    """Propaga il reg PN salvato su estratto conto alla colonna ``reg_iva`` degli ordini collegati."""
    if table not in _STATEMENT_REG_PN_TABLES:
        return 0
    ensure_shopify_table(conn)
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({quote_ident(table)})").fetchall()}
    sel: list[str] = ["reconcile_ref"]
    sel.append("shopify_order_labels" if "shopify_order_labels" in cols else "NULL AS shopify_order_labels")
    sel.append("order_label" if "order_label" in cols else "NULL AS order_label")
    sel.append(
        "shopify_payout_ids" if "shopify_payout_ids" in cols else "NULL AS shopify_payout_ids"
    )
    row = conn.execute(
        f"SELECT {', '.join(sel)} FROM {quote_ident(table)} WHERE id = ?",
        (tx_id,),
    ).fetchone()
    if not row:
        return 0
    ref, labels, ord_lbl, payout_ids = row
    oids = linked_shopify_order_ids(
        conn,
        reconcile_ref=ref,
        shopify_order_labels=labels,
        order_label=ord_lbl,
        shopify_payout_ids=payout_ids,
    )
    if not oids:
        return 0
    reg_val = str(reg_pn or "").strip()
    n = 0
    if not reg_val:
        for oid in oids:
            cur = conn.execute(
                "UPDATE shopify_orders SET reg_iva = NULL WHERE shopify_order_id = ?",
                (oid,),
            )
            n += cur.rowcount
        return n
    parts = [p.strip() for p in reg_val.split("|") if p.strip()]
    assign = parts if len(parts) > 1 else [reg_val] * len(oids)
    for oid, part in zip(oids, assign):
        conn.execute(
            "UPDATE shopify_orders SET reg_iva = ? WHERE shopify_order_id = ?",
            (part, oid),
        )
        n += 1
    return n


_shopify_reg_pn_backfilled_dbs: set[str] = set()
_BACKFILL_VERSION = 2


def _statement_reg_pn_backfill_where(table: str, cols: set[str]) -> str | None:
    """Condizione SQL per righe estratto conto con reg PN e ordine collegabile."""
    if "reg_iva" not in cols:
        return None
    link_parts: list[str] = []
    if "reconcile_ref" in cols:
        link_parts.append("TRIM(COALESCE(reconcile_ref, '')) LIKE '%SH:%'")
        link_parts.append("TRIM(COALESCE(reconcile_ref, '')) LIKE '%SP:%'")
    if "shopify_order_labels" in cols:
        link_parts.append("TRIM(COALESCE(shopify_order_labels, '')) <> ''")
    if "order_label" in cols:
        link_parts.append("TRIM(COALESCE(order_label, '')) <> ''")
    if "shopify_payout_ids" in cols:
        link_parts.append("TRIM(COALESCE(shopify_payout_ids, '')) <> ''")
    if not link_parts:
        return None
    return (
        "TRIM(COALESCE(reg_iva, '')) <> '' AND ("
        + " OR ".join(link_parts)
        + ")"
    )


def backfill_shopify_orders_reg_pn_from_statements(conn: sqlite3.Connection) -> int:
    """Allinea ``shopify_orders.reg_iva`` dai reg PN già salvati su banca/PayPal/carta."""
    db_key = f"{conn.execute('PRAGMA database_list').fetchone()[2] or id(conn)}:v{_BACKFILL_VERSION}"
    if db_key in _shopify_reg_pn_backfilled_dbs:
        return 0
    ensure_extended_schema(conn)
    ensure_shopify_table(conn)
    total = 0
    for table in _STATEMENT_REG_PN_TABLES:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({quote_ident(table)})").fetchall()}
        where_link = _statement_reg_pn_backfill_where(table, cols)
        if where_link is None:
            continue
        date_col = "booking_date" if "booking_date" in cols else "operation_date" if "operation_date" in cols else "id"
        rows = conn.execute(
            f"""
            SELECT id, reg_iva
            FROM {quote_ident(table)}
            WHERE {where_link}
            ORDER BY COALESCE({quote_ident(date_col)}, '') DESC, id DESC
            """
        ).fetchall()
        for tx_id, reg in rows:
            total += sync_shopify_orders_reg_pn_from_statement(
                conn,
                table=table,
                tx_id=int(tx_id),
                reg_pn=str(reg or ""),
            )
    _shopify_reg_pn_backfilled_dbs.add(db_key)
    return total


def parse_order_labels_text(labels: object) -> list[str]:
    s = str(labels or "").strip()
    if not s:
        return []
    return [p.strip() for p in s.split("|") if p.strip()]


def is_shopify_order_label(label: str) -> bool:
    t = label.strip()
    return t.startswith("#") or t.upper().startswith("VS-")


def effective_order_labels(
    shopify_order_labels: object,
    order_label: object = None,
) -> list[str]:
    """Etichette ordine (#… / VS-…) escludendo numeri reg IVA già salvati per errore."""
    for source in (order_label, shopify_order_labels):
        parts = parse_order_labels_text(source)
        if parts and all(is_shopify_order_label(p) for p in parts):
            return parts
    parts = parse_order_labels_text(shopify_order_labels)
    orderish = [p for p in parts if is_shopify_order_label(p)]
    return orderish if orderish else parts


def order_labels_column_value(
    shopify_order_labels: object,
    order_label: object,
    resolved_order_label: str,
) -> str:
    """Mantiene in DB le etichette ordine, non i numeri reg IVA."""
    for source in (order_label, shopify_order_labels, resolved_order_label):
        parts = effective_order_labels(source, None)
        if parts and all(is_shopify_order_label(p) for p in parts):
            return "|".join(parts)
    return str(resolved_order_label or order_label or shopify_order_labels or "").strip()


def regiva_index_by_order_labels(
    conn: sqlite3.Connection,
    order_labels: list[str],
) -> dict[str, dict[str, object]]:
    """Lookup indice per etichetta ordine — non filtra per anno di lavoro."""
    labels = [lbl.strip() for lbl in order_labels if str(lbl or "").strip()]
    if not labels:
        return {}
    placeholders = ",".join("?" * len(labels))
    rows = conn.execute(
        f"""
        SELECT i.order_label, i.regiva_year, i.regiva_number, i.shopify_order_id,
               COALESCE(i.payment_prefix, '')
        FROM receipt_regiva_index i
        LEFT JOIN shopify_orders s ON s.shopify_order_id = i.shopify_order_id
        WHERE TRIM(i.order_label) IN ({placeholders})
        ORDER BY TRIM(i.order_label),
          CASE
            WHEN CAST(substr(COALESCE(s.order_date, ''), 1, 4) AS INTEGER) = i.regiva_year
            THEN 0 ELSE 1
          END,
          i.regiva_year DESC,
          i.regiva_number DESC
        """,
        labels,
    ).fetchall()
    out: dict[str, dict[str, object]] = {}
    for lbl, year, num, sid, prefix in rows:
        key = str(lbl or "").strip()
        if not key or key in out:
            continue
        out[key] = _index_info_dict(
            regiva_year=int(year),
            regiva_number=int(num),
            order_label=key,
            shopify_order_id=sid,
            payment_prefix=prefix,
        )
    return out


def _regiva_from_receipts_by_shopify_ids(
    conn: sqlite3.Connection,
    shopify_order_ids: list[int],
) -> dict[int, dict[str, object]]:
    if not shopify_order_ids:
        return {}
    placeholders = ",".join("?" * len(shopify_order_ids))
    rows = conn.execute(
        f"""
        SELECT r.shopify_order_id, r.regiva_year, r.regiva_number,
               COALESCE(r.order_name, s.order_label, s.order_name) AS lbl
        FROM receipts r
        LEFT JOIN shopify_orders s ON s.shopify_order_id = r.shopify_order_id
        WHERE r.shopify_order_id IN ({placeholders})
        """,
        shopify_order_ids,
    ).fetchall()
    out: dict[int, dict[str, object]] = {}
    for sid, year, num, lbl in rows:
        if sid is None:
            continue
        oid = int(sid)
        out[oid] = {
            "regiva_year": int(year),
            "regiva_number": int(num),
            "order_label": str(lbl or ""),
            "shopify_order_id": oid,
        }
    return out


def resolve_regiva_for_bank_row(
    conn: sqlite3.Connection,
    *,
    reconcile_ref: object,
    shopify_order_labels: object,
    reg_iva: object = None,
    order_label: object = None,
    shopify_payout_ids: object = None,
    tiktok_payment_ids: object = None,
) -> tuple[str, str, str] | None:
    """
    Da abbinamento banca → (reg_iva, reg_display, order_label).
    Supporta SP:/SH:/TT:, ordini multipli e lookup per etichetta ordine.
    """
    _ = reg_iva
    oids = linked_shopify_order_ids(
        conn,
        reconcile_ref=reconcile_ref,
        shopify_order_labels=shopify_order_labels,
        order_label=order_label,
        shopify_payout_ids=shopify_payout_ids,
        tiktok_payment_ids=tiktok_payment_ids,
    )
    labels = effective_order_labels(shopify_order_labels, order_label)
    by_oid_label: dict[int, str] = {}
    if oids:
        ensure_shopify_table(conn)
        placeholders = ",".join("?" * len(oids))
        by_oid_label = {
            int(sid): str(lbl or "").strip()
            for sid, lbl in conn.execute(
                f"""
                SELECT shopify_order_id,
                       COALESCE(order_label, order_name, '#' || shopify_order_id)
                FROM shopify_orders
                WHERE shopify_order_id IN ({placeholders})
                """,
                oids,
            ).fetchall()
        }
        seen_labels: set[str] = set(labels)
        merged_labels: list[str] = list(labels)
        for oid in oids:
            lbl = by_oid_label.get(oid, "")
            if lbl and is_shopify_order_label(lbl) and lbl not in seen_labels:
                merged_labels.append(lbl)
                seen_labels.add(lbl)
        labels = merged_labels

    if oids:
        ensure_regiva_index_for_shopify_orders(conn, oids)

    by_label = regiva_index_by_order_labels(conn, labels) if labels else {}
    by_id = regiva_index_by_shopify_ids(conn, oids) if oids else {}
    if oids and len(by_id) < len(oids):
        by_id = {**by_id, **_regiva_from_receipts_by_shopify_ids(conn, oids)}

    reg_nums: list[str] = []
    plain_regs: list[str] = []
    ord_lbls: list[str] = []
    covered_labels: set[str] = set()

    def append_info(info: dict[str, object], *, lbl: str = "") -> None:
        reg_nums.append(
            format_regiva_pn(info.get("payment_prefix"), info["regiva_number"])
        )
        plain_regs.append(str(info["regiva_number"]))
        ord_lbl = str(info.get("order_label") or lbl)
        ord_lbls.append(ord_lbl)
        if ord_lbl:
            covered_labels.add(ord_lbl)

    def lookup_info(*, oid: int | None = None, lbl: str = "") -> dict[str, object] | None:
        if oid is not None:
            info = by_id.get(oid)
            if info:
                return info
        if lbl:
            info = by_label.get(lbl)
            if info is None and lbl.isdigit():
                info = by_label.get(f"#{lbl}")
            if info:
                return info
            sid = resolve_shopify_order_id(conn, lbl)
            if sid is not None:
                return (
                    by_id.get(sid)
                    or regiva_index_by_shopify_ids(conn, [sid]).get(sid)
                    or _regiva_from_receipts_by_shopify_ids(conn, [sid]).get(sid)
                )
        if oid is not None:
            sid = oid
            return (
                regiva_index_by_shopify_ids(conn, [sid]).get(sid)
                or _regiva_from_receipts_by_shopify_ids(conn, [sid]).get(sid)
            )
        return None

    for oid in oids:
        info = lookup_info(oid=oid, lbl=by_oid_label.get(oid, ""))
        if info:
            append_info(info, lbl=by_oid_label.get(oid, ""))

    for lbl in labels:
        if lbl in covered_labels:
            continue
        info = lookup_info(lbl=lbl)
        if info:
            append_info(info, lbl=lbl)

    if not reg_nums:
        return None

    reg_str = "|".join(reg_nums)
    plain_reg_str = "|".join(plain_regs)
    ord_str = "|".join(l for l in ord_lbls if l) or "|".join(labels)
    return plain_reg_str, reg_str, ord_str


def clear_auto_written_bank_regiva(
    conn: sqlite3.Connection,
    *,
    since_date: str = "2025-05-05",
) -> tuple[int, list[int]]:
    """
    Svuota reg PN scritti in automatico dall'indice ricevute FAT.

    Non tocca valori inseriti manualmente (diversi dal suggerimento indice).
    """
    rows = conn.execute(
        """
        SELECT id, reconcile_ref, reg_iva, shopify_order_labels, order_label,
               shopify_payout_ids, tiktok_payment_ids
        FROM bank_transactions
        WHERE booking_date >= ? AND TRIM(COALESCE(reg_iva, '')) <> ''
        """,
        (since_date,),
    ).fetchall()
    cleared_ids: list[int] = []
    for tx_id, ref, reg_iva, labels, order_label, payout_ids, tt_ids in rows:
        suggested = suggest_regiva_for_bank_row(
            conn,
            reconcile_ref=ref,
            shopify_order_labels=labels,
            order_label=order_label,
            shopify_payout_ids=payout_ids,
            tiktok_payment_ids=tt_ids,
        )
        if suggested and suggested == str(reg_iva or "").strip():
            conn.execute(
                "UPDATE bank_transactions SET reg_iva = NULL WHERE id = ?",
                (tx_id,),
            )
            cleared_ids.append(int(tx_id))
    return len(cleared_ids), cleared_ids


def backfill_bank_regiva_from_index(conn: sqlite3.Connection) -> int:
    """Ripristina etichette ordine in ``shopify_order_labels`` (non tocca reg PN)."""
    rows = conn.execute(
        """
        SELECT id, reconcile_ref, shopify_order_labels, order_label,
               shopify_payout_ids, tiktok_payment_ids
        FROM bank_transactions
        WHERE (
          TRIM(COALESCE(shopify_order_labels, '')) <> ''
          OR TRIM(COALESCE(reconcile_ref, '')) LIKE '%SH:%'
          OR TRIM(COALESCE(reconcile_ref, '')) LIKE 'SP:%'
          OR TRIM(COALESCE(reconcile_ref, '')) LIKE 'TT:%'
          OR TRIM(COALESCE(order_label, '')) <> ''
          OR TRIM(COALESCE(tiktok_payment_ids, '')) <> ''
          OR TRIM(COALESCE(shopify_payout_ids, '')) <> ''
        )
        """
    ).fetchall()
    updated = 0
    for tx_id, ref, labels, order_label, payout_ids, tt_ids in rows:
        resolved = resolve_regiva_for_bank_row(
            conn,
            reconcile_ref=ref,
            shopify_order_labels=labels,
            order_label=order_label,
            shopify_payout_ids=payout_ids,
            tiktok_payment_ids=tt_ids,
        )
        ord_from_index = resolved[2] if resolved else ""
        order_col = order_labels_column_value(labels, order_label, ord_from_index)
        new_order_label = str(order_label or "").strip() or order_col
        if (
            order_col
            and order_col != str(labels or "").strip()
        ) or (
            new_order_label
            and new_order_label != str(order_label or "").strip()
        ):
            conn.execute(
                """
                UPDATE bank_transactions
                SET shopify_order_labels = ?, order_label = ?
                WHERE id = ?
                """,
                (order_col or None, new_order_label or None, tx_id),
            )
            updated += 1
    return updated


def suggest_regiva_for_bank_row(
    conn: sqlite3.Connection,
    *,
    reconcile_ref: object,
    shopify_order_labels: object,
    order_label: object = None,
    shopify_payout_ids: object = None,
    tiktok_payment_ids: object = None,
) -> str | None:
    """Reg IVA suggerita da ordine (solo UI); non scrive nel DB."""
    resolved = resolve_regiva_for_bank_row(
        conn,
        reconcile_ref=reconcile_ref,
        shopify_order_labels=shopify_order_labels,
        reg_iva=None,
        order_label=order_label,
        shopify_payout_ids=shopify_payout_ids,
        tiktok_payment_ids=tiktok_payment_ids,
    )
    if not resolved:
        return None
    return resolved[1]


def import_receipt_archive_directory(
    conn: sqlite3.Connection,
    directory: Path,
    *,
    regiva_year: int,
) -> ReceiptArchiveImportSummary:
    ensure_extended_schema(conn)
    ensure_shopify_table(conn)
    summary = ReceiptArchiveImportSummary()
    imported_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    directory = directory.resolve()
    if not directory.is_dir():
        summary.errors.append(f"Directory non trovata: {directory}")
        return summary

    pdfs = sorted(directory.glob("*.pdf"), key=lambda p: p.name.lower())
    summary.scanned = len(pdfs)
    for path in pdfs:
        parsed = parse_receipt_archive_pdf(path)
        if parsed is None:
            if path.stem.isdigit():
                summary.skipped_no_order += 1
            else:
                summary.skipped_unreadable += 1
            continue
        summary.parsed += 1
        order_label = parsed.order_label
        sid = resolve_shopify_order_id(conn, order_label) if order_label else None
        if (
            sid is None
            and parsed.customer_name_hint
            and parsed.total_gross is not None
        ):
            sid, resolved_label = resolve_shopify_order_from_receipt_hints(
                conn,
                customer_name=parsed.customer_name_hint,
                total_gross=parsed.total_gross,
                receipt_date=parsed.receipt_date,
            )
            if resolved_label:
                order_label = resolved_label
                parsed = ParsedReceiptArchive(
                    regiva_number=parsed.regiva_number,
                    order_label=order_label,
                    receipt_date=parsed.receipt_date,
                    source_filename=parsed.source_filename,
                    payment_channel=parsed.payment_channel,
                    payment_prefix=parsed.payment_prefix,
                    customer_name_hint=parsed.customer_name_hint,
                    total_gross=parsed.total_gross,
                )
        if sid is not None:
            summary.shopify_linked += 1
        action = upsert_receipt_regiva_index(
            conn,
            regiva_year=regiva_year,
            parsed=parsed,
            shopify_order_id=sid,
            imported_at=imported_at,
        )
        if action == "inserted":
            summary.inserted += 1
        else:
            summary.updated += 1
        if sid is not None and sync_receipts_from_index(
            conn,
            regiva_year=regiva_year,
            shopify_order_id=sid,
            regiva_number=parsed.regiva_number,
            order_label=parsed.order_label,
            imported_at=imported_at,
        ):
            summary.receipts_synced += 1

    summary.bank_rows_updated = backfill_bank_regiva_from_index(conn)
    backfill_regiva_index_from_receipts(conn, regiva_year=regiva_year)
    return summary
