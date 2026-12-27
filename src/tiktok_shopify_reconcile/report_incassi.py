"""Report incassi per commercialista: arricchimento provider, REGIVA, fee, note."""
from __future__ import annotations

import csv
import io
import re
import sqlite3
from pathlib import Path

from tiktok_shopify_reconcile.bank_bonifico_suggest import is_private_incoming_bonifico
from tiktok_shopify_reconcile.bank_match import parse_shopify_payout_ids
from tiktok_shopify_reconcile.receipt_archive_import import plain_regiva_number

REPORT_CHANNELS = frozenset({"bank", "paypal", "card", "mancanti"})

REPORT_NOTE_TABLE_BY_CHANNEL: dict[str, str] = {
    "bank": "bank_transactions",
    "paypal": "paypal_transactions",
    "card": "credit_card_transactions",
}

NOTE_PREVIEW_MAX_LEN = 40


def join_plain_regiva_display(*values: object) -> str:
    """Numeri REGIVA senza prefisso, distinti e ordinati, uniti con ``+``."""
    seen: set[str] = set()
    nums: list[int] = []
    for raw in values:
        s = str(raw or "").strip()
        if not s:
            continue
        for part in re.split(r"[|+]", s):
            p = plain_regiva_number(part.strip())
            if not p or not p.isdigit() or p in seen:
                continue
            seen.add(p)
            nums.append(int(p))
    nums.sort()
    return "+".join(str(n) for n in nums)


def regiva_for_report_row(*, reg_iva: object, reg_iva_suggested: object) -> str:
    """REGIVA ricevute per commercialista: solo da suggest/indice ordini, non reg PN su estratto."""
    _ = reg_iva  # reg PN (bank_transactions.reg_iva) — gestito dal professionista, non in report
    return join_plain_regiva_display(reg_iva_suggested)


def order_labels_for_missing_receipt(row: dict[str, object]) -> list[str]:
    """Etichette ordine collegati al movimento (per ordini senza ricevuta)."""
    links = row.get("shopify_order_links") or []
    labels = [
        str(lbl).strip()
        for _oid, lbl in links
        if str(lbl or "").strip()
    ]
    if labels:
        return labels
    ordini = str(row.get("ordini") or "").strip()
    if not ordini:
        return []
    return [p.strip() for p in re.split(r"\s*[·|]\s*", ordini) if p.strip()]


def ordini_senza_ricevuta_text(row: dict[str, object], *, regiva_suggest: str) -> str:
    """Ordini collegati quando non c'è REGIVA suggerita (es. ordine mese precedente)."""
    if str(regiva_suggest or "").strip():
        return ""
    labels = order_labels_for_missing_receipt(row)
    if not labels:
        return ""
    return "|".join(labels)


def missing_receipt_hint_text(ordini_senza_ricevuta: object) -> str:
    s = str(ordini_senza_ricevuta or "").strip()
    if not s:
        return ""
    return f"Ricevuta mancante: {s}"


def note_for_report_row(
    *,
    match_warning: object = None,
    report_note: object = None,
    missing_receipt_hint: object = None,
) -> str:
    """Nota mostrata nel report: avviso di match, ricevuta mancante, nota utente."""
    parts: list[str] = []
    system = str(match_warning or "").strip()
    hint = str(missing_receipt_hint or "").strip()
    user = str(report_note or "").strip()
    if system:
        parts.append(system)
    if hint:
        parts.append(hint)
    if user:
        parts.append(user)
    return "; ".join(parts)


def truncate_note_preview(text: object, *, max_len: int = NOTE_PREVIEW_MAX_LEN) -> str:
    s = str(text or "").strip()
    if len(s) <= max_len:
        return s
    return s[: max_len - 1].rstrip() + "…"


def report_note_table_for_channel(canale: str) -> str:
    channel = normalize_report_channel(canale)
    return REPORT_NOTE_TABLE_BY_CHANNEL[channel]


def save_report_note(
    conn: sqlite3.Connection,
    *,
    canale: str,
    row_id: int,
    report_note: str,
) -> bool:
    table = report_note_table_for_channel(canale)
    note = str(report_note or "").strip() or None
    cur = conn.execute(
        f"UPDATE {table} SET report_note = ? WHERE id = ?",
        (note, int(row_id)),
    )
    conn.commit()
    return cur.rowcount > 0


def fetch_report_note_context(
    conn: sqlite3.Connection,
    *,
    canale: str,
    row_id: int,
    match_warning: str = "",
) -> dict[str, object] | None:
    table = report_note_table_for_channel(canale)
    row = conn.execute(
        f"SELECT id, COALESCE(report_note, '') AS report_note FROM {table} WHERE id = ?",
        (int(row_id),),
    ).fetchone()
    if row is None:
        return None
    report_note = str(row[1] or "").strip()
    match_warning = str(match_warning or "").strip()
    note = note_for_report_row(match_warning=match_warning, report_note=report_note)
    return {
        "id": int(row[0]),
        "canale": normalize_report_channel(canale),
        "report_note": report_note,
        "match_warning": match_warning,
        "note": note,
        "note_preview": truncate_note_preview(note),
    }


def infer_payment_provider(
    *,
    reconcile_ref: object = None,
    description: object = None,
    channel: str = "bank",
) -> str:
    """Nome provider leggibile per il commercialista."""
    if channel == "paypal":
        return "PayPal"
    if channel == "card":
        return "Carta"

    ref_u = str(reconcile_ref or "").strip().upper()
    desc_u = str(description or "").upper()

    if ref_u.startswith("TT:") or "TIKTOK" in desc_u:
        return "TikTok"
    if ref_u.startswith("SP:") or "SHOPIFY PAYMENTS" in desc_u or "SHOPIFY PAY" in desc_u:
        return "Shopify Payments"
    if ref_u.startswith("KL:") or "KLARNA" in desc_u:
        return "Klarna"
    if "STRIPE" in desc_u or ref_u.startswith("ST:"):
        return "Stripe"
    if "PAYPAL" in desc_u:
        return "PayPal"
    if is_private_incoming_bonifico(description):
        return "Bonifico"
    if ref_u.startswith("SH:"):
        return "Shopify"
    if channel == "bank" and not ref_u and not desc_u:
        return ""
    if channel == "bank":
        if "BONIFICO" in desc_u or "SEPA" in desc_u:
            return "Bonifico"
    return ""


def _float_or_none(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fee_eur_paypal(fee_amount: object) -> float | None:
    fee = _float_or_none(fee_amount)
    if fee is None:
        return None
    return round(abs(fee), 2)


def fee_eur_card(commission: object) -> float | None:
    fee = _float_or_none(commission)
    if fee is None:
        return None
    return round(abs(fee), 2)


def shopify_payout_fee_total(conn: sqlite3.Connection, payout_ids: list[str]) -> float | None:
    if not payout_ids:
        return None
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_payout_transactions'"
    )
    if cur.fetchone() is None:
        return None
    placeholders = ",".join("?" * len(payout_ids))
    row = conn.execute(
        f"""
        SELECT SUM(COALESCE(fee_amount, 0))
        FROM shopify_payout_transactions
        WHERE shopify_payout_id IN ({placeholders})
        """,
        payout_ids,
    ).fetchone()
    if row is None or row[0] is None:
        return None
    total = float(row[0])
    if abs(total) < 0.0001:
        return None
    return round(abs(total), 2)


def fee_eur_bank(
    conn: sqlite3.Connection,
    *,
    tiktok_fee_amount: object,
    reconcile_ref: object,
    shopify_payout_ids: object,
) -> float | None:
    tt_fee = _float_or_none(tiktok_fee_amount)
    if tt_fee is not None and abs(tt_fee) >= 0.0001:
        return round(abs(tt_fee), 2)
    payout_ids = parse_shopify_payout_ids(
        reconcile_ref=reconcile_ref,
        shopify_payout_ids=shopify_payout_ids,
    )
    sp_fee = shopify_payout_fee_total(conn, payout_ids)
    if sp_fee is not None:
        return sp_fee
    return None


def order_labels_text(row: dict[str, object]) -> str:
    links = row.get("shopify_order_links") or []
    if links:
        return " · ".join(str(lbl or "") for _oid, lbl in links if str(lbl or "").strip())
    return str(row.get("shopify_order_labels") or row.get("order_label") or "").strip()


def apply_report_incassi_fields(
    conn: sqlite3.Connection,
    row: dict[str, object],
    *,
    channel: str,
) -> None:
    row["ordini"] = order_labels_text(row)
    row["provider"] = infer_payment_provider(
        reconcile_ref=row.get("reconcile_ref"),
        description=row.get("description"),
        channel=channel,
    )
    row["regiva_suggest"] = regiva_for_report_row(
        reg_iva=row.get("reg_iva"),
        reg_iva_suggested=row.get("reg_iva_suggested"),
    )
    row["ordini_senza_ricevuta"] = ordini_senza_ricevuta_text(
        row,
        regiva_suggest=row["regiva_suggest"],
    )
    row["missing_receipt_hint"] = missing_receipt_hint_text(row["ordini_senza_ricevuta"])
    row["report_note"] = str(row.get("report_note") or "").strip()
    row["note"] = note_for_report_row(
        match_warning=row.get("match_warning"),
        report_note=row.get("report_note"),
        missing_receipt_hint=row["missing_receipt_hint"],
    )
    row["note_preview"] = truncate_note_preview(row["note"])
    # CSV / testo: progressivo Reg PN su estratto (distinto da REGIVA ricevute).
    row["reg_pn"] = str(row.get("reg_iva") or "").strip()
    if channel == "bank":
        row["fee_eur"] = fee_eur_bank(
            conn,
            tiktok_fee_amount=row.get("tiktok_fee_amount"),
            reconcile_ref=row.get("reconcile_ref"),
            shopify_payout_ids=row.get("shopify_payout_ids"),
        )
    elif channel == "paypal":
        row["fee_eur"] = fee_eur_paypal(row.get("fee_amount"))
    else:
        row["fee_eur"] = fee_eur_card(row.get("commission"))


BANK_REPORT_COLUMNS: list[tuple[str, str]] = [
    ("progressivo", "progressivo"),
    ("data_contabile", "data contabile"),
    ("data_valuta", "data valuta"),
    ("statement_period", "periodo"),
    ("description", "descrizione"),
    ("debit", "dare"),
    ("credit", "avere"),
    ("ordini", "ordini"),
    ("provider", "provider"),
    ("regiva_suggest", "REGIVA suggest"),
    ("ordini_senza_ricevuta", "ordini senza ricevuta"),
    ("fee_eur", "Fee prevista"),
    ("reg_pn", "Reg PN"),
    ("pn_note", "Nota PN"),
]

PAYPAL_REPORT_COLUMNS: list[tuple[str, str]] = [
    ("progressivo", "progressivo"),
    ("data_contabile", "data contabile"),
    ("data_valuta", "data valuta"),
    ("description", "descrizione"),
    ("debit", "dare"),
    ("credit", "avere"),
    ("ordini", "ordini"),
    ("provider", "provider"),
    ("regiva_suggest", "REGIVA suggest"),
    ("ordini_senza_ricevuta", "ordini senza ricevuta"),
    ("fee_eur", "Fee prevista"),
    ("reg_pn", "Reg PN"),
    ("pn_note", "Nota PN"),
]

CARD_REPORT_COLUMNS: list[tuple[str, str]] = [
    ("progressivo", "progressivo"),
    ("operation_date_it", "data oper."),
    ("booking_date_it", "data cont."),
    ("card_reference", "riferimento"),
    ("description", "descrizione"),
    ("amount_eur", "importo €"),
    ("debit", "dare"),
    ("credit", "avere"),
    ("currency_original", "divisa"),
    ("amount_original", "importo orig."),
    ("provider", "provider"),
    ("regiva_suggest", "REGIVA suggest"),
    ("ordini_senza_ricevuta", "ordini senza ricevuta"),
    ("fee_eur", "Fee prevista"),
    ("reg_pn", "Reg PN"),
    ("pn_note", "Nota PN"),
]

MANCANTI_REPORT_COLUMNS: list[tuple[str, str]] = [
    ("date_display", "data ordine"),
    ("order_label", "ordine"),
    ("totale", "totale €"),
    ("regiva_number", "N. ricevuta"),
    ("reg_pn", "Reg PN"),
    ("pn_note", "Nota PN"),
]

REPORT_COLUMNS_BY_CHANNEL = {
    "bank": BANK_REPORT_COLUMNS,
    "paypal": PAYPAL_REPORT_COLUMNS,
    "card": CARD_REPORT_COLUMNS,
    "mancanti": MANCANTI_REPORT_COLUMNS,
}


def normalize_report_channel(canale: str | None) -> str:
    c = (canale or "bank").strip().lower()
    return c if c in REPORT_CHANNELS else "bank"


def missing_receipt_order_ids_from_report_rows(
    rows: list[dict[str, object]],
) -> list[int]:
    """Ordini distinti con ricevuta mancante nelle righe report (ordini senza ricevuta)."""
    seen: set[int] = set()
    out: list[int] = []
    for row in rows:
        if not str(row.get("ordini_senza_ricevuta") or "").strip():
            continue
        for oid, _lbl in row.get("shopify_order_links") or []:
            try:
                i = int(oid)
            except (TypeError, ValueError):
                continue
            if i <= 0 or i in seen:
                continue
            seen.add(i)
            out.append(i)
    return out


def generate_missing_receipts_for_orders(
    *,
    db_path: Path,
    shopify_order_ids: list[int] | None = None,
    report_rows: list[dict[str, object]] | None = None,
    data_dir: Path | None = None,
) -> tuple[int, int, list[tuple[int, str]]]:
    """Genera ricevute mancanti usando la data ordine (non l'anno di lavoro/incasso).

    Returns ``(generated, skipped, errors)`` where *skipped* counts orders whose
    receipt already existed.
    """
    from tiktok_shopify_reconcile.receipts import create_receipt_for_shopify_order

    ids = shopify_order_ids
    if ids is None:
        if report_rows is None:
            return 0, 0, []
        ids = missing_receipt_order_ids_from_report_rows(report_rows)
    if not ids:
        return 0, 0, []

    data_dir = (data_dir or Path("data")).resolve()
    generated = 0
    skipped = 0
    errors: list[tuple[int, str]] = []
    for oid in ids:
        try:
            res = create_receipt_for_shopify_order(
                db_path=db_path,
                shopify_order_id=oid,
                data_dir=data_dir,
            )
            if res.created:
                generated += 1
            else:
                skipped += 1
        except Exception as e:
            errors.append((oid, str(e)))
    return generated, skipped, errors


def report_incassi_csv(rows: list[dict[str, object]], channel: str) -> str:
    cols = REPORT_COLUMNS_BY_CHANNEL[normalize_report_channel(channel)]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([label for _key, label in cols])
    for row in rows:
        out: list[object] = []
        for key, _label in cols:
            val = row.get(key)
            if val is None:
                out.append("")
            else:
                out.append(val)
        writer.writerow(out)
    return buf.getvalue()


def _strip_shopify_pn_marker(notes: object) -> str:
    text = str(notes or "").strip()
    if not text:
        return ""
    return re.sub(
        r"\s*\[corrispettivo senza incasso · shopify:\d+[^\]]*\]\s*",
        " ",
        text,
        flags=re.IGNORECASE,
    ).strip()


def _pn_notes_by_shopify_order(conn: sqlite3.Connection) -> dict[int, dict]:
    """Note PN create da ordine (marker ``shopify:<id>``) → ordine."""
    from tiktok_shopify_reconcile.pn_notes import get_pn_note

    cur = conn.execute(
        """
        SELECT id FROM pn_notes
        WHERE notes LIKE '%shopify:%'
        ORDER BY resolved ASC, note_date DESC, id DESC
        """
    )
    out: dict[int, dict] = {}
    for (note_id,) in cur.fetchall():
        note = get_pn_note(conn, int(note_id)) or {}
        text = str(note.get("notes") or "")
        for m in re.finditer(r"shopify:(\d+)", text, flags=re.IGNORECASE):
            oid = int(m.group(1))
            if oid not in out:
                out[oid] = note
    return out


def enrich_mancanti_pn_notes(
    conn: sqlite3.Connection,
    rows: list[dict],
    *,
    preferred_year: int | None = None,
) -> None:
    """Aggiunge ``pn_note_id`` / ``reg_pn`` / ``pn_note`` alle righe senza incasso."""
    from tiktok_shopify_reconcile.pn_notes import get_pn_note, pn_note_ids_by_reg

    reg_map = pn_note_ids_by_reg(
        conn,
        [str(r.get("reg_iva") or "") for r in rows],
        preferred_year=preferred_year,
    )
    by_order = _pn_notes_by_shopify_order(conn)
    for r in rows:
        reg = str(r.get("reg_iva") or "").strip()
        note_id = reg_map.get(reg) if reg else None
        note: dict = {}
        if note_id:
            note = get_pn_note(conn, int(note_id)) or {}
        else:
            try:
                oid_i = int(r.get("shopify_order_id"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                oid_i = None
            if oid_i is not None and oid_i in by_order:
                note = by_order[oid_i]
                note_id = int(note.get("id") or 0) or None
        r["pn_note_id"] = note_id
        r["reg_pn"] = str(note.get("reg_pn") or reg or "").strip()
        r["pn_note"] = _strip_shopify_pn_marker(note.get("notes")) if note else ""


def load_incasso_closure_summary(db_path: Path, year: int) -> dict[str, object]:
    """Resoconto chiuso / non chiuso dei corrispettivi (ex Registro corrispettivi)."""
    from tiktok_shopify_reconcile.registro_corrispettivi import (
        load_registro_corrispettivi,
        registro_corrispettivi_summary,
    )

    rows, stats = load_registro_corrispettivi(db_path, year)
    base = registro_corrispettivi_summary(rows, stats)
    senza = int(base.get("senza_incasso_count") or 0)
    pn_giust = int(base.get("pn_giustificato_count") or 0)
    total = int(base.get("count") or 0)
    chiusi = max(0, total - senza)
    return {
        "year": year,
        "count": total,
        "chiusi_count": chiusi,
        "senza_incasso_count": senza,
        "pn_giustificato_count": pn_giust,
        "total_eur": float(base.get("total_eur") or 0),
        "invoices_count": int(base.get("invoices_count") or 0),
        "months_with_data": int(base.get("months_with_data") or 0),
    }


def load_report_incassi_mancanti(
    db_path: Path,
    year: int,
    *,
    query: str = "",
) -> list[dict[str, object]]:
    """Ordini bonifico/manual senza incasso banca per l'anno (ex lista registro)."""
    from tiktok_shopify_reconcile.registro_corrispettivi import (
        load_registro_corrispettivi,
    )
    from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

    rows, _stats = load_registro_corrispettivi(db_path, year)
    mancanti = [r for r in rows if r.get("senza_incasso")]
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        enrich_mancanti_pn_notes(conn, mancanti, preferred_year=year)
    finally:
        conn.close()
    q = (query or "").strip().lower()
    if q:
        filtered: list[dict] = []
        for r in mancanti:
            blob = " ".join(
                str(r.get(k) or "")
                for k in ("order_label", "date_display", "reg_iva", "reg_pn", "pn_note")
            ).lower()
            if q in blob:
                filtered.append(r)
        mancanti = filtered
    return mancanti  # type: ignore[return-value]
