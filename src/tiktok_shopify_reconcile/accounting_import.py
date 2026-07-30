"""Import estratti conto clienti contabilità (XLSX) e diff vs reg PN nel DB."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from tiktok_shopify_reconcile.bank_bonifico_suggest import is_google_bank_transfer
from tiktok_shopify_reconcile.bank_sella import is_bank_outgoing_movement
from tiktok_shopify_reconcile.receipt_archive_import import format_regiva_pn
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

_RF_RE = re.compile(r"RF\s*(?:n\.?\s*)?(\d+)", re.I)
_INCASSO_RF_RE = re.compile(r"Incasso\s+RF\s+(\d+)", re.I)
_ACCOUNT_CODE_RE = re.compile(r"^(.+?)_(\d+)$", re.I)
_ACCOUNT_CODE_SPACE_RE = re.compile(r"^(.+?)\s+(\d+)$", re.I)

# Conto contabile -> canale estratto atteso per righe PN incasso
ACCOUNT_EXPECTED_CHANNEL: dict[str, str] = {
    "stripe": "bank",
    "shoppay": "bank",
    "shoppay_439": "bank",
    "tiktok": "bank",
    "tiktok_591": "bank",
    "bonifico": "bank",
    "bonifico_220": "bank",
    "banca": "bank",
    "banca_220": "bank",
    "klarna": "bank",
    "klarna_494": "bank",
    "contanti": "cash",
    "contanti_495": "cash",
}


@dataclass
class AccountingRow:
    account_key: str
    account_code: str | None
    reg_date: str
    reg_number: int
    doc_ref: str
    causale: str
    dare: float
    avere: float
    registro_iva: str
    row_kind: str  # rf | pn_incasso | other
    rf_numbers: list[int] = field(default_factory=list)
    source_file: str = ""


@dataclass
class AccountingImportSummary:
    files_scanned: int = 0
    rows_parsed: int = 0
    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class RegPnDiffRow:
    status: str
    message: str
    db_channel: str | None = None
    db_tx_id: int | None = None
    db_reg: str | None = None
    db_date: str | None = None
    db_amount: float | None = None
    db_description: str | None = None
    accounting_account: str | None = None
    accounting_reg: int | None = None
    accounting_kind: str | None = None
    accounting_rf: str | None = None
    suggested_reg: str | None = None


@dataclass
class AccountingDiffSummary:
    total_db_with_reg: int = 0
    ok: int = 0
    ok_paired: int = 0
    db_is_pn: int = 0
    db_rf_should_be_pn: int = 0
    db_rf_on_bank: int = 0
    db_pn_is_rf: int = 0
    db_wrong_row: int = 0
    duplicate_db: int = 0
    only_db: int = 0
    pn_not_in_db: int = 0


def account_key_from_path(path: Path) -> tuple[str, str | None]:
    stem = path.stem.strip()
    for pat in (_ACCOUNT_CODE_RE, _ACCOUNT_CODE_SPACE_RE):
        m = pat.match(stem)
        if m:
            return m.group(1).lower().strip(), m.group(2)
    return stem.lower(), None


def account_display_name(account_key: str, account_code: str | None = None) -> str:
    key = str(account_key or "").strip()
    code = str(account_code or "").strip()
    if code:
        return f"{key} {code}"
    return key


def account_key_matches(expected: str, account_key: str) -> bool:
    """True se ``account_key`` appartiene al conto atteso (es. stripe / stripe 411)."""
    exp = str(expected or "").lower().strip()
    ak = str(account_key or "").lower().strip()
    if not exp or not ak:
        return False
    if ak == exp:
        return True
    return ak.startswith(f"{exp}_") or ak.startswith(f"{exp} ")


def is_excel_lock_filename(name: str) -> bool:
    """File temporaneo Excel aperto in modifica (``~$nome.xlsx`` o varianti)."""
    base = Path(str(name or "")).name
    if not base:
        return False
    if base.startswith("~$"):
        return True
    # Lock / temporanei Office (es. ``~ 495.XLSX`` se il nome è troncato)
    if base.startswith("~") and base.lower().endswith((".xlsx", ".xls")):
        return True
    return False


def is_accounting_import_path(path: Path) -> bool:
    """True se il path è un XLS/XLSX importabile (esclude lock Excel)."""
    name = path.name
    if is_excel_lock_filename(name):
        return False
    if name.startswith("."):
        return False
    return path.suffix.lower() in {".xlsx", ".xls"}


def filter_accounting_import_errors(errors: list[str]) -> list[str]:
    """Rimuove errori su file lock Excel (non importabili)."""
    kept: list[str] = []
    for err in errors:
        fname = str(err).split(":", 1)[0].strip()
        if is_excel_lock_filename(fname):
            continue
        kept.append(err)
    return kept


def _float(v: object) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _date(v: object) -> str:
    if pd.isna(v):
        return ""
    if hasattr(v, "strftime"):
        return v.strftime("%Y-%m-%d")
    s = str(v).strip()
    return s[:10] if len(s) >= 10 else s


def _fiscal_year(reg_date: str, fallback: int | None) -> int:
    if reg_date and len(reg_date) >= 4 and reg_date[:4].isdigit():
        return int(reg_date[:4])
    return fallback or datetime.now().year


def parse_reg_number(value: object) -> int | None:
    s = str(value or "").strip().lstrip("PpTtSsKkBbCc")
    return int(s) if s.isdigit() else None


def rf_numbers_from_incasso_causale(causale: str) -> list[int]:
    """
    Numeri RF citati in causale PN incasso (anche multipli).
    Es. ``Incasso RF 141 del 30/04/25 RF 86 del 30/04/25`` → [141, 86].
    """
    seen: set[int] = set()
    out: list[int] = []
    for m in _RF_RE.finditer(str(causale or "")):
        n = int(m.group(1))
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def parse_account_xlsx(path: Path, *, account_key: str | None = None) -> list[AccountingRow]:
    path = path.resolve()
    if not path.exists() or not is_accounting_import_path(path):
        return []
    key, code = account_key_from_path(path)
    if account_key:
        key = account_key
    suffix = path.suffix.lower()
    engine = "openpyxl" if suffix == ".xlsx" else None
    df = pd.read_excel(path, sheet_name=0, engine=engine)
    out: list[AccountingRow] = []
    for _, r in df.iterrows():
        causale = str(r.get("Causale") or "").strip()
        doc = str(r.get("Rif. Documento") or "").strip()
        num_raw = r.get("Numero regis.")
        if pd.isna(num_raw):
            continue
        num = int(num_raw)
        dare = _float(r.get("Importo Dare"))
        avere = _float(r.get("Importo Avere"))
        reg_iva = str(r.get("Registro IVA") or "").strip()
        kind = "other"
        rf_nums: list[int] = []
        if causale.upper().startswith("RICEVUTA FISC"):
            kind = "rf"
            m = _RF_RE.search(doc) or _RF_RE.search(causale)
            if m:
                rf_nums = [int(m.group(1))]
        elif doc.upper() == "PN-CGE" or causale.lower().startswith("incasso"):
            kind = "pn_incasso"
            rf_nums = rf_numbers_from_incasso_causale(causale)
        out.append(
            AccountingRow(
                account_key=key,
                account_code=code,
                reg_date=_date(r.get("Data regis.")),
                reg_number=num,
                doc_ref=doc,
                causale=causale,
                dare=dare,
                avere=avere,
                registro_iva=reg_iva,
                row_kind=kind,
                rf_numbers=rf_nums,
                source_file=path.name,
            )
        )
    return out


def _entry_hash(row: AccountingRow, fiscal_year: int) -> str:
    payload = (
        f"{row.account_key}|{fiscal_year}|{row.reg_date}|{row.reg_number}|"
        f"{row.row_kind}|{row.doc_ref}|{row.dare:.4f}|{row.avere:.4f}|{row.source_file}"
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def import_accounting_xlsx(
    conn: sqlite3.Connection,
    path: Path,
    *,
    fiscal_year: int | None = None,
    account_key: str | None = None,
) -> AccountingImportSummary:
    ensure_extended_schema(conn)
    summary = AccountingImportSummary(files_scanned=1)
    if not is_accounting_import_path(path):
        summary.skipped = 1
        summary.files_scanned = 0
        return summary
    imported_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    try:
        rows = parse_account_xlsx(path, account_key=account_key)
    except Exception as exc:
        if is_excel_lock_filename(path.name):
            summary.skipped = 1
            summary.files_scanned = 0
            return summary
        summary.errors.append(f"{path.name}: {exc}")
        return summary
    summary.rows_parsed = len(rows)
    for row in rows:
        year = fiscal_year or _fiscal_year(row.reg_date, None)
        h = _entry_hash(row, year)
        rf_csv = ",".join(str(n) for n in row.rf_numbers) if row.rf_numbers else None
        existing = conn.execute(
            "SELECT id FROM accounting_entries WHERE row_hash = ?", (h,)
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE accounting_entries SET
                  account_key = ?, account_code = ?, fiscal_year = ?,
                  reg_date = ?, reg_number = ?, doc_ref = ?, causale = ?,
                  dare = ?, avere = ?, registro_iva = ?, row_kind = ?,
                  rf_numbers = ?, source_file = ?, imported_at = ?
                WHERE row_hash = ?
                """,
                (
                    row.account_key,
                    row.account_code,
                    year,
                    row.reg_date,
                    row.reg_number,
                    row.doc_ref,
                    row.causale,
                    row.dare,
                    row.avere,
                    row.registro_iva or None,
                    row.row_kind,
                    rf_csv,
                    row.source_file,
                    imported_at,
                    h,
                ),
            )
            summary.updated += 1
        else:
            conn.execute(
                """
                INSERT INTO accounting_entries (
                  account_key, account_code, fiscal_year, reg_date, reg_number,
                  doc_ref, causale, dare, avere, registro_iva, row_kind,
                  rf_numbers, source_file, row_hash, imported_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row.account_key,
                    row.account_code,
                    year,
                    row.reg_date,
                    row.reg_number,
                    row.doc_ref,
                    row.causale,
                    row.dare,
                    row.avere,
                    row.registro_iva or None,
                    row.row_kind,
                    rf_csv,
                    row.source_file,
                    h,
                    imported_at,
                ),
            )
            summary.inserted += 1
    return summary


def import_accounting_directory(
    conn: sqlite3.Connection,
    directory: Path,
    *,
    fiscal_year: int | None = None,
) -> AccountingImportSummary:
    directory = directory.resolve()
    total = AccountingImportSummary()
    if not directory.is_dir():
        total.errors.append(f"Directory non trovata: {directory}")
        return total
    paths = sorted(p for p in directory.iterdir() if p.is_file())
    for path in paths:
        if not is_accounting_import_path(path):
            if path.suffix.lower() in {".xlsx", ".xls"}:
                total.skipped += 1
            continue
        part = import_accounting_xlsx(conn, path, fiscal_year=fiscal_year)
        total.files_scanned += part.files_scanned
        total.rows_parsed += part.rows_parsed
        total.inserted += part.inserted
        total.updated += part.updated
        total.skipped += part.skipped
        total.errors.extend(filter_accounting_import_errors(part.errors))
    return total


def repair_accounting_rf_links(conn: sqlite3.Connection) -> int:
    """Ricalcola rf_numbers in causale PN incasso (es. RF multipli in una riga)."""
    ensure_extended_schema(conn)
    fixed = 0
    rows = conn.execute(
        """
        SELECT id, causale, rf_numbers
        FROM accounting_entries
        WHERE row_kind = 'pn_incasso'
        """
    ).fetchall()
    for row_id, causale, old_rf in rows:
        new_nums = rf_numbers_from_incasso_causale(str(causale or ""))
        new_csv = ",".join(str(n) for n in new_nums) if new_nums else None
        old_csv = str(old_rf or "").strip() or None
        if new_csv != old_csv:
            conn.execute(
                "UPDATE accounting_entries SET rf_numbers = ? WHERE id = ?",
                (new_csv, int(row_id)),
            )
            fixed += 1
    return fixed


def full_accounting_schede_review(
    conn: sqlite3.Connection,
    directory: Path | None,
    *,
    fiscal_year: int | None = None,
) -> tuple[AccountingImportSummary, int]:
    """Re-importa tutte le schede XLSX e riallinea i link RF ↔ PN incasso."""
    import_summary = AccountingImportSummary()
    if directory is not None and directory.is_dir():
        import_summary = import_accounting_directory(
            conn, directory, fiscal_year=fiscal_year
        )
    repaired = repair_accounting_rf_links(conn)
    return import_summary, repaired


def _load_accounting_rows(conn: sqlite3.Connection) -> list[AccountingRow]:
    rows = conn.execute(
        """
        SELECT account_key, account_code, reg_date, reg_number, doc_ref, causale,
               dare, avere, registro_iva, row_kind, rf_numbers, source_file
        FROM accounting_entries
        WHERE row_kind IN ('rf', 'pn_incasso')
        ORDER BY reg_date ASC, reg_number ASC
        """
    ).fetchall()
    out: list[AccountingRow] = []
    for r in rows:
        rf = [int(x) for x in str(r[10] or "").split(",") if x.strip().isdigit()]
        out.append(
            AccountingRow(
                account_key=str(r[0]),
                account_code=str(r[1]) if r[1] else None,
                reg_date=str(r[2] or "")[:10],
                reg_number=int(r[3]),
                doc_ref=str(r[4] or ""),
                causale=str(r[5] or ""),
                dare=float(r[6] or 0),
                avere=float(r[7] or 0),
                registro_iva=str(r[8] or ""),
                row_kind=str(r[9] or "other"),
                rf_numbers=rf,
                source_file=str(r[11] or ""),
            )
        )
    return out


def _db_statement_rows(conn: sqlite3.Connection) -> list[tuple]:
    """Righe estratto con reg PN: (channel, id, reg, date, credit, debit, desc, is_payout)."""
    out: list[tuple] = []
    for table, channel in [
        ("bank_transactions", "bank"),
        ("paypal_transactions", "paypal"),
        ("credit_card_transactions", "card"),
    ]:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            continue
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        date_col = "booking_date" if "booking_date" in cols else "operation_date"
        payout_col = (
            ", COALESCE(is_payout_transfer, 0)"
            if table == "paypal_transactions" and "is_payout_transfer" in cols
            else ", 0"
        )
        for r in conn.execute(
            f"""
            SELECT id, reg_iva, substr(COALESCE({date_col}, ''), 1, 10),
                   COALESCE(credit, 0), COALESCE(debit, 0),
                   substr(COALESCE(description, ''), 1, 80)
                   {payout_col}
            FROM {table}
            WHERE TRIM(COALESCE(reg_iva, '')) <> ''
            ORDER BY {date_col} ASC, id ASC
            """
        ):
            out.append(
                (
                    channel,
                    int(r[0]),
                    str(r[1]).strip(),
                    r[2],
                    float(r[3]),
                    float(r[4]),
                    r[5],
                    bool(int(r[6] or 0)),
                )
            )
    return out


def _row_sales_role(row: tuple) -> str:
    """Classifica riga estratto: vendite (incasso), fee collegata, acquisto, esclusa."""
    ch, _tid, _reg, _dt, cred, deb, desc = row[:7]
    is_payout = bool(row[7]) if len(row) > 7 else False

    if ch == "card":
        return "exclude"
    if ch == "paypal":
        if is_payout:
            return "exclude"
        if cred > 0.001:
            return "sales_core"
        if _is_commission_or_fee_row(desc, cred, deb):
            return "sales_fee"
        return "exclude"
    if ch == "bank":
        if is_google_bank_transfer(desc):
            return "exclude"
        if cred > 0.001:
            return "sales_core"
        if _is_commission_or_fee_row(desc, cred, deb):
            return "sales_fee"
        u = str(desc or "").upper()
        if deb > 0.001 and ("PAYPAL" in u or "STRIPE" in u or "KLARNA" in u):
            return "settlement_debit"
        if is_bank_outgoing_movement(desc, deb, cred):
            return "purchase"
        return "exclude"
    return "exclude"


def _group_is_sales_scope(group: list[tuple]) -> bool:
    roles = [_row_sales_role(r) for r in group]
    if any(r == "sales_core" for r in roles):
        return True
    channels = {g[0] for g in group}
    return "bank" in channels and "paypal" in channels


def _filter_sales_db_rows(rows: list[tuple]) -> list[tuple]:
    """Solo vendite/incassi: esclude acquisti, carta e uscite non collegate a incassi."""
    by_reg: dict[str, list[tuple]] = defaultdict(list)
    for row in rows:
        by_reg[row[2].upper()].append(row)

    keep: set[tuple[str, int]] = set()
    for group in by_reg.values():
        if not _group_is_sales_scope(group):
            continue
        intentional = _is_intentional_reg_group(group)
        for row in group:
            role = _row_sales_role(row)
            if role in ("sales_core", "sales_fee", "settlement_debit"):
                keep.add((row[0], row[1]))
            elif intentional and role == "exclude":
                keep.add((row[0], row[1]))
    return [r for r in rows if (r[0], r[1]) in keep]


@dataclass
class _AccountingIndex:
    pn_by_key: dict[tuple[str, int], AccountingRow]
    pn_by_num: dict[int, list[AccountingRow]]
    rf_by_num: dict[int, list[AccountingRow]]
    rf_collectors: dict[int, list[AccountingRow]]


def _build_index(rows: list[AccountingRow]) -> _AccountingIndex:
    pn_by_key: dict[tuple[str, int], AccountingRow] = {}
    pn_by_num: dict[int, list[AccountingRow]] = {}
    rf_by_num: dict[int, list[AccountingRow]] = {}
    rf_collectors: dict[int, list[AccountingRow]] = {}
    for row in rows:
        if row.row_kind == "pn_incasso":
            pn_by_key[(row.account_key, row.reg_number)] = row
            pn_by_num.setdefault(row.reg_number, []).append(row)
            for rf_n in row.rf_numbers:
                rf_collectors.setdefault(rf_n, []).append(row)
        elif row.row_kind == "rf":
            rf_by_num.setdefault(row.reg_number, []).append(row)
    return _AccountingIndex(pn_by_key, pn_by_num, rf_by_num, rf_collectors)


def _is_commission_or_fee_row(description: object, credit: float, debit: float) -> bool:
    u = str(description or "").upper()
    if "COMMISS" in u:
        return True
    # Riga commissione / tariffa PayPal (addebito senza descrizione ordine)
    if credit <= 0.001 and debit > 0.001 and (not u.strip() or _RF_RE.match(u) is None and "ORDER" not in u):
        if not u.strip() or re.match(r"^[A-Za-z]{3}\s+\d", u.strip()):
            return True
    return False


def _is_intentional_reg_group(group: list[tuple]) -> bool:
    """
    Stesso reg PN su piu righe per scelta operativa: incasso + commissione,
    oppure coppia PayPal (pagamento + tariffa), oppure banca + PayPal speculare.
    """
    if len(group) < 2:
        return False
    flags = [
        _is_commission_or_fee_row(desc, cred, deb)
        for _ch, _tid, _reg, _dt, cred, deb, desc, *_ in group
    ]
    if any(flags) and not all(flags):
        return True
    channels = {g[0] for g in group}
    if len(group) == 2 and channels == {"paypal"}:
        credits = sum(1 for g in group if g[4] > 0.001)
        debits = sum(1 for g in group if g[5] > 0.001)
        if credits == 1 and debits == 1:
            return True
    if "bank" in channels and "paypal" in channels:
        return True
    return False


def _fmt_rf_list(nums: list[int]) -> str:
    return ",".join(str(n) for n in nums) if nums else ""


def _pick_accounting_row(
    rows: list[AccountingRow], *, amount: float, bdate: str
) -> AccountingRow:
    if len(rows) == 1:
        return rows[0]
    best = rows[0]
    best_key = float("inf")
    for row in rows:
        exp = row.avere if row.avere > 0 else row.dare
        key = abs(exp - amount)
        if bdate and row.reg_date:
            key += abs(int(bdate.replace("-", "")) - int(row.reg_date[:10].replace("-", ""))) * 0.001
        if key < best_key:
            best_key = key
            best = row
    return best


def _rf_collision_note(
    idx: _AccountingIndex, num: int, *, exclude_kind: str
) -> str:
    """Se lo stesso numero esiste anche come RF/PN altrove, spiega la collisione."""
    parts: list[str] = []
    if exclude_kind != "rf":
        for row in idx.rf_by_num.get(num, []):
            parts.append(f"RF{row.reg_number} ({row.account_key})")
    if exclude_kind != "pn_incasso":
        for row in idx.pn_by_num.get(num, []):
            rf = _fmt_rf_list(row.rf_numbers)
            parts.append(f"PN{row.reg_number} ({row.account_key}->RF{rf})")
    if not parts:
        return ""
    return " · stesso numero anche come " + ", ".join(parts)


def _diff_bank_row(
    *,
    idx: _AccountingIndex,
    ch: str,
    tid: int,
    reg: str,
    dt: str,
    cred: float,
    deb: float,
    desc: str,
    num: int,
    pn_hits: list[AccountingRow],
    rf_hits: list[AccountingRow],
    collectors: list[AccountingRow],
    seen_pn_in_db: set[tuple[str, int]],
) -> RegPnDiffRow | None:
    amount = cred if cred > 0 else deb

    if cred <= 0.001 and deb <= 0.001:
        sugg = str(collectors[0].reg_number) if collectors else None
        return RegPnDiffRow(
            status="db_wrong_row",
            message="Reg su movimento banca senza incasso (commissione/POS?)",
            db_channel=ch,
            db_tx_id=tid,
            db_reg=reg,
            db_date=dt,
            db_amount=amount,
            db_description=desc,
            accounting_rf=str(num),
            suggested_reg=sugg,
        )

    # Banca: Numero regis. = PN incasso (PN-CGE), non RF ricevuta
    if pn_hits:
        pn = _pick_accounting_row(pn_hits, amount=amount, bdate=dt)
        seen_pn_in_db.add((pn.account_key, pn.reg_number))
        rf_txt = _fmt_rf_list(pn.rf_numbers)
        note = _rf_collision_note(idx, num, exclude_kind="pn_incasso")
        return RegPnDiffRow(
            status="ok_pn",
            message=f"PN {num} ({pn.account_key}) incassa RF {rf_txt or '?'}{note}",
            db_channel=ch,
            db_tx_id=tid,
            db_reg=reg,
            db_date=dt,
            db_amount=amount,
            db_description=desc,
            accounting_account=pn.account_key,
            accounting_reg=pn.reg_number,
            accounting_kind="pn_incasso",
            accounting_rf=rf_txt or None,
        )

    if collectors:
        pn = collectors[0]
        return RegPnDiffRow(
            status="db_rf_should_be_pn",
            message=(
                f"Reg {num} e' RF fattura; in banca va PN {pn.reg_number} "
                f"({pn.account_key}, incasso RF {num})"
            ),
            db_channel=ch,
            db_tx_id=tid,
            db_reg=reg,
            db_date=dt,
            db_amount=amount,
            db_description=desc,
            accounting_account=pn.account_key,
            accounting_reg=pn.reg_number,
            accounting_kind="pn_incasso",
            accounting_rf=str(num),
            suggested_reg=str(pn.reg_number),
        )

    if rf_hits:
        rf = rf_hits[0]
        note = _rf_collision_note(idx, num, exclude_kind="rf")
        return RegPnDiffRow(
            status="db_rf_on_bank",
            message=(
                f"Reg {num} e' RF ricevuta ({rf.account_key}), "
                f"non PN incasso: in banca serve il numero PN-CGE{note}"
            ),
            db_channel=ch,
            db_tx_id=tid,
            db_reg=reg,
            db_date=dt,
            db_amount=amount,
            db_description=desc,
            accounting_account=rf.account_key,
            accounting_reg=rf.reg_number,
            accounting_kind="rf",
        )

    return RegPnDiffRow(
        status="only_db",
        message="Reg nel DB ma non trovato in contabilità importata",
        db_channel=ch,
        db_tx_id=tid,
        db_reg=reg,
        db_date=dt,
        db_amount=amount,
        db_description=desc,
    )


def _diff_paypal_row(
    *,
    ch: str,
    tid: int,
    reg: str,
    dt: str,
    cred: float,
    deb: float,
    desc: str,
    num: int,
    pn_hits: list[AccountingRow],
    rf_hits: list[AccountingRow],
    idx: _AccountingIndex,
) -> RegPnDiffRow:
    amount = cred if cred > 0 else deb

    # PayPal: reg = numero RF (ricevuta / file FAT)
    if rf_hits:
        rf = _pick_accounting_row(rf_hits, amount=amount, bdate=dt)
        note = _rf_collision_note(idx, num, exclude_kind="rf")
        return RegPnDiffRow(
            status="ok_rf",
            message=f"RF {num} ({rf.account_key}){note}",
            db_channel=ch,
            db_tx_id=tid,
            db_reg=reg,
            db_date=dt,
            db_amount=amount,
            db_description=desc,
            accounting_account=rf.account_key,
            accounting_reg=rf.reg_number,
            accounting_kind="rf",
        )

    if pn_hits:
        pn = pn_hits[0]
        rf_txt = _fmt_rf_list(pn.rf_numbers)
        sugg = pn.rf_numbers[0] if pn.rf_numbers else None
        return RegPnDiffRow(
            status="db_pn_on_paypal",
            message=(
                f"Reg {num} e' PN incasso ({pn.account_key}), non RF: "
                f"su PayPal usa RF {rf_txt or '?'}"
            ),
            db_channel=ch,
            db_tx_id=tid,
            db_reg=reg,
            db_date=dt,
            db_amount=amount,
            db_description=desc,
            accounting_account=pn.account_key,
            accounting_reg=pn.reg_number,
            accounting_kind="pn_incasso",
            accounting_rf=rf_txt or None,
            suggested_reg=str(sugg) if sugg is not None else None,
        )

    return RegPnDiffRow(
        status="only_db",
        message="Reg nel DB ma non trovato in contabilità importata",
        db_channel=ch,
        db_tx_id=tid,
        db_reg=reg,
        db_date=dt,
        db_amount=amount,
        db_description=desc,
    )


def compute_reg_pn_diff(conn: sqlite3.Connection) -> tuple[AccountingDiffSummary, list[RegPnDiffRow]]:
    ensure_extended_schema(conn)
    acct_rows = _load_accounting_rows(conn)
    db_rows = _filter_sales_db_rows(_db_statement_rows(conn))
    summary = AccountingDiffSummary(total_db_with_reg=len(db_rows))
    diffs: list[RegPnDiffRow] = []

    reg_usage: dict[str, list[tuple]] = {}
    for row in db_rows:
        reg_usage.setdefault(row[2].upper(), []).append(row)

    skip_tx: set[tuple[str, int]] = set()

    for reg_upper, group in reg_usage.items():
        if len(group) > 1:
            if _is_intentional_reg_group(group):
                summary.ok_paired += 1
                for ch, tid, reg, dt, cred, deb, desc, *_ in group:
                    skip_tx.add((ch, tid))
                    diffs.append(
                        RegPnDiffRow(
                            status="ok_paired",
                            message=(
                                f"Reg {reg} su {len(group)} righe "
                                "(incasso + commissione / coppia collegata — OK)"
                            ),
                            db_channel=ch,
                            db_tx_id=tid,
                            db_reg=reg,
                            db_date=dt,
                            db_amount=cred if cred > 0 else deb,
                            db_description=desc,
                        )
                    )
                continue
            summary.duplicate_db += 1
            for ch, tid, reg, dt, cred, deb, desc, *_ in group:
                diffs.append(
                    RegPnDiffRow(
                        status="duplicate_db",
                        message=f"Reg {reg} su {len(group)} righe DB",
                        db_channel=ch,
                        db_tx_id=tid,
                        db_reg=reg,
                        db_date=dt,
                        db_amount=cred if cred > 0 else deb,
                        db_description=desc,
                    )
                )

    if not acct_rows:
        return summary, diffs

    idx = _build_index(acct_rows)
    seen_pn_in_db: set[tuple[str, int]] = set()

    for ch, tid, reg, dt, cred, deb, desc, *_ in db_rows:
        if (ch, tid) in skip_tx:
            continue
        num = parse_reg_number(reg)
        if num is None:
            summary.only_db += 1
            diffs.append(
                RegPnDiffRow(
                    status="only_db",
                    message="Reg non numerico o con prefisso non riconosciuto in contabilità",
                    db_channel=ch,
                    db_tx_id=tid,
                    db_reg=reg,
                    db_date=dt,
                    db_amount=cred if cred > 0 else deb,
                    db_description=desc,
                )
            )
            continue

        pn_hits = idx.pn_by_num.get(num, [])
        rf_hits = idx.rf_by_num.get(num, [])
        collectors = idx.rf_collectors.get(num, [])

        if ch == "bank":
            diff = _diff_bank_row(
                idx=idx,
                ch=ch,
                tid=tid,
                reg=reg,
                dt=dt,
                cred=cred,
                deb=deb,
                desc=desc,
                num=num,
                pn_hits=pn_hits,
                rf_hits=rf_hits,
                collectors=collectors,
                seen_pn_in_db=seen_pn_in_db,
            )
        elif ch == "paypal":
            diff = _diff_paypal_row(
                ch=ch,
                tid=tid,
                reg=reg,
                dt=dt,
                cred=cred,
                deb=deb,
                desc=desc,
                num=num,
                pn_hits=pn_hits,
                rf_hits=rf_hits,
                idx=idx,
            )
        else:
            diff = RegPnDiffRow(
                status="only_db",
                message="Canale escluso dal diff vendite",
                db_channel=ch,
                db_tx_id=tid,
                db_reg=reg,
                db_date=dt,
                db_amount=cred if cred > 0 else deb,
                db_description=desc,
            )

        diffs.append(diff)
        st = diff.status
        if st == "ok_pn":
            summary.db_is_pn += 1
            summary.ok += 1
        elif st == "ok_rf":
            summary.ok += 1
        elif st == "db_rf_should_be_pn":
            summary.db_rf_should_be_pn += 1
        elif st == "db_rf_on_bank":
            summary.db_rf_on_bank += 1
        elif st == "db_pn_on_paypal":
            summary.db_pn_is_rf += 1
        elif st == "db_wrong_row":
            summary.db_wrong_row += 1
        elif st == "only_db":
            summary.only_db += 1

    for row in acct_rows:
        if row.row_kind != "pn_incasso":
            continue
        key = (row.account_key, row.reg_number)
        if key in seen_pn_in_db:
            continue
        summary.pn_not_in_db += 1
        rf_txt = ",".join(str(n) for n in row.rf_numbers) if row.rf_numbers else ""
        diffs.append(
            RegPnDiffRow(
                status="pn_not_in_db",
                message=f"PN {row.reg_number} ({row.account_key}) non in DB estratti",
                accounting_account=row.account_key,
                accounting_reg=row.reg_number,
                accounting_kind="pn_incasso",
                accounting_rf=rf_txt or None,
                db_date=row.reg_date,
                db_amount=row.avere if row.avere > 0 else row.dare,
                suggested_reg=str(row.reg_number),
            )
        )

    return summary, diffs


def accounting_stats(conn: sqlite3.Connection) -> dict[str, int]:
    ensure_extended_schema(conn)
    total = conn.execute("SELECT COUNT(*) FROM accounting_entries").fetchone()[0]
    by_account = conn.execute(
        """
        SELECT account_key, COUNT(*) FROM accounting_entries
        GROUP BY account_key ORDER BY account_key
        """
    ).fetchall()
    rf = conn.execute(
        "SELECT COUNT(*) FROM accounting_entries WHERE row_kind = 'rf'"
    ).fetchone()[0]
    pn = conn.execute(
        "SELECT COUNT(*) FROM accounting_entries WHERE row_kind = 'pn_incasso'"
    ).fetchone()[0]
    return {
        "total": int(total),
        "rf": int(rf),
        "pn_incasso": int(pn),
        "accounts": {str(k): int(v) for k, v in by_account},
    }


@dataclass
class RegivaEvasionRow:
    regiva_year: int
    regiva_number: int
    regiva_display: str
    order_label: str
    shopify_order_id: int | None
    payment_prefix: str
    payment_channel: str
    expected_account: str
    account_in_scheda: str | None
    client_name: str
    partitario: str
    source_file: str
    rf_in_scheda: bool
    rf_date: str | None
    rf_amount: float | None
    pn_incasso_reg: int | None
    pn_incasso_date: str | None
    pn_incasso_amount: float | None
    reg_pn_estratto: str | None
    bank_channel: str | None
    bank_tx_id: int | None
    bank_reg: str | None
    bank_date: str | None
    status: str
    message: str


@dataclass
class RegivaEvasionSummary:
    total_index: int = 0
    ok: int = 0
    ok_bank: int = 0
    missing_rf: int = 0
    missing_incasso: int = 0
    missing_bank: int = 0
    reg_pn_mismatch: int = 0


@dataclass(frozen=True)
class _StatementRegMatch:
    channel: str | None = None
    tx_id: int | None = None
    reg: str | None = None
    date: str | None = None
    kind: str = "none"  # ok_pn | ok_rf | ok_pn_on_paypal | wrong_rf_on_bank


def expected_accounts_for_regiva(
    payment_prefix: str,
    payment_channel: str,
) -> list[str]:
    """Conti scheda contabile attesi per una Reg IVA (prefisso/canale ricevuta)."""
    low = " ".join(str(payment_channel or "").lower().split())
    prefix = str(payment_prefix or "").strip().upper()
    if prefix == "T" or "tik tok" in low or low == "tiktok":
        return ["tiktok"]
    if prefix == "P" or "paypal" in low:
        return ["paypal"]
    if prefix == "K" or "klarna" in low:
        return ["klarna"]
    if prefix == "B" or "conto corrente" in low or "bonifico" in low:
        return ["bonifico"]
    if prefix == "C" or "contanti" in low:
        return ["contanti"]
    if "shoppay" in low or "shop pay" in low:
        return ["shoppay"]
    if prefix == "S" or "stripe" in low:
        return ["stripe"]
    return []


def scheda_expected_channel(account_key: str) -> str | None:
    """Canale estratto atteso dal conto scheda (``bank``, ``cash``, ``paypal``)."""
    ak = str(account_key or "").lower().strip()
    if not ak:
        return None
    if ak in ACCOUNT_EXPECTED_CHANNEL:
        return ACCOUNT_EXPECTED_CHANNEL[ak]
    for prefix, channel in ACCOUNT_EXPECTED_CHANNEL.items():
        if ak.startswith(f"{prefix}_") or ak.startswith(f"{prefix} "):
            return channel
    return None


def is_cash_regiva(
    payment_prefix: str,
    payment_channel: str,
    *,
    scheda_account_key: str | None = None,
) -> bool:
    """Reg IVA incassata in contanti: nessun abbinamento estratto bancario/PayPal."""
    low = " ".join(str(payment_channel or "").lower().split())
    prefix = str(payment_prefix or "").strip().upper()
    receipt_cash = prefix == "C" or "contanti" in low
    if not receipt_cash:
        return False
    scheda_ch = scheda_expected_channel(scheda_account_key or "")
    if scheda_ch == "bank":
        return False
    return True


def _filter_accounting_rows(
    rows: list[AccountingRow],
    expected_accounts: list[str],
) -> list[AccountingRow]:
    if not expected_accounts:
        return rows
    return [r for r in rows if any(account_key_matches(a, r.account_key) for a in expected_accounts)]


def _pick_accounting_row_for_regiva(
    rows: list[AccountingRow],
    *,
    expected_accounts: list[str],
) -> AccountingRow | None:
    pool = _filter_accounting_rows(rows, expected_accounts)
    if not pool:
        pool = rows
    if not pool:
        return None
    if len(pool) == 1:
        return pool[0]
    if expected_accounts:
        for exp in expected_accounts:
            for row in pool:
                if account_key_matches(exp, row.account_key):
                    return row
    return pool[0]


def _statement_reg_index(
    conn: sqlite3.Connection,
) -> dict[int, list[tuple[str, int, str, str, float, float]]]:
    """numero reg → [(channel, tx_id, reg_display, date, credit, debit)]."""
    index: dict[int, list[tuple[str, int, str, str, float, float]]] = defaultdict(list)
    for row in _db_statement_rows(conn):
        ch, tid, reg, dt, cred, deb, desc = row[:7]
        num = parse_reg_number(reg)
        if num is None:
            continue
        index[num].append((ch, tid, reg, str(dt or "")[:10], float(cred), float(deb)))
    return index


def _stmt_amount_matches(credit: float, debit: float, amount: float | None) -> bool:
    if amount is None or amount <= 0:
        return False
    return abs(credit - amount) < 0.02 or abs(debit - amount) < 0.02


def _match_statement_reg(
    stmt_index: dict[int, list[tuple[str, int, str, str, float, float]]],
    *,
    pn_reg: int | None,
    rf_number: int,
    rf_amount: float | None = None,
) -> _StatementRegMatch:
    """
    Confronta reg su estratto vs Numero regis. in scheda:
    - PayPal → di norma Numero regis. RF (= Reg IVA); accetta anche reg PN incasso se annotato così
    - Banca → Numero regis. PN incasso (= reg PN); RF su banca solo se importo coerente (evita omonimie)
    """
    for ch, tid, reg, dt, cred, deb in stmt_index.get(rf_number, ()):
        if ch == "paypal":
            return _StatementRegMatch(ch, tid, reg, dt, "ok_rf")
    if pn_reg is not None:
        for ch, tid, reg, dt, cred, deb in stmt_index.get(pn_reg, ()):
            if ch == "bank":
                return _StatementRegMatch(ch, tid, reg, dt, "ok_pn")
        for ch, tid, reg, dt, cred, deb in stmt_index.get(pn_reg, ()):
            if ch == "paypal":
                return _StatementRegMatch(ch, tid, reg, dt, "ok_pn_on_paypal")
        for ch, tid, reg, dt, cred, deb in stmt_index.get(rf_number, ()):
            if ch == "bank" and _stmt_amount_matches(cred, deb, rf_amount):
                return _StatementRegMatch(ch, tid, reg, dt, "wrong_rf_on_bank")
    return _StatementRegMatch()


def _scheda_client_info(row: AccountingRow | None) -> tuple[str, str, str]:
    """Nome cliente, partitario e file sorgente da riga scheda importata."""
    if row is None:
        return "", "", ""
    client = str(row.account_key or "").strip()
    code = str(row.account_code or "").strip()
    source = str(row.source_file or "").strip()
    if not code and source:
        _, parsed = account_key_from_path(Path(source))
        code = parsed or ""
    return client, code, source


def compute_regiva_evasion(
    conn: sqlite3.Connection,
    fiscal_year: int,
) -> tuple[RegivaEvasionSummary, list[RegivaEvasionRow]]:
    ensure_extended_schema(conn)
    summary = RegivaEvasionSummary()
    acct_rows = _load_accounting_rows(conn)
    idx = _build_index(acct_rows)
    stmt_index = _statement_reg_index(conn)

    index_rows = conn.execute(
        """
        SELECT regiva_year, regiva_number, order_label, shopify_order_id,
               receipt_date, payment_channel, payment_prefix
        FROM receipt_regiva_index
        WHERE regiva_year = ?
        ORDER BY regiva_number ASC
        """,
        (int(fiscal_year),),
    ).fetchall()

    out: list[RegivaEvasionRow] = []
    summary.total_index = len(index_rows)

    for row in index_rows:
        year = int(row[0])
        num = int(row[1])
        order_label = str(row[2] or "")
        shopify_order_id = int(row[3]) if row[3] is not None else None
        payment_channel = str(row[5] or "")
        payment_prefix = str(row[6] or "")
        regiva_display = format_regiva_pn(payment_prefix, num) or str(num)
        expected = expected_accounts_for_regiva(payment_prefix, payment_channel)
        expected_label = expected[0] if len(expected) == 1 else ", ".join(expected)

        rf_hits = idx.rf_by_num.get(num, [])
        rf = _pick_accounting_row_for_regiva(rf_hits, expected_accounts=expected)
        pn_hits = _filter_accounting_rows(
            idx.rf_collectors.get(num, []),
            expected,
        )
        if not pn_hits:
            pn_hits = idx.rf_collectors.get(num, [])
        pn = pn_hits[0] if pn_hits else None

        pn_reg = pn.reg_number if pn else None
        scheda_row = rf or pn
        scheda_account = scheda_row.account_key if scheda_row else None
        rf_amount = None
        if rf is not None:
            rf_amount = rf.dare if rf.dare > 0 else (rf.avere if rf.avere > 0 else None)
        stmt_match = _match_statement_reg(
            stmt_index,
            pn_reg=pn_reg,
            rf_number=num,
            rf_amount=rf_amount,
        )
        bank_ch = stmt_match.channel
        bank_tid = stmt_match.tx_id
        bank_reg = stmt_match.reg
        bank_dt = stmt_match.date

        if rf is None:
            status = "missing_rf"
            message = "Reg IVA non presente in scheda contabile"
            summary.missing_rf += 1
        elif pn is None:
            status = "missing_incasso"
            message = "RF in scheda ma incasso PN mancante (non evasa)"
            summary.missing_incasso += 1
        elif stmt_match.kind == "wrong_rf_on_bank":
            status = "reg_pn_mismatch"
            message = (
                f"In banca reg {bank_reg} (numero RF) ma serve reg PN "
                f"{pn_reg} (Numero regis. incasso PN-CGE)"
            )
            summary.reg_pn_mismatch += 1
        elif bank_ch is None and not is_cash_regiva(
            payment_prefix,
            payment_channel,
            scheda_account_key=scheda_account,
        ):
            status = "missing_bank"
            expected = f"reg PN {pn_reg}" if pn_reg is not None else f"RF {num}"
            message = f"Evasa in scheda (RF + PN); {expected} assente su estratto"
            summary.missing_bank += 1
        elif bank_ch is None:
            status = "ok"
            message = (
                f"RF + PN incasso {pn_reg} in scheda (contanti; "
                f"nessun estratto bancario atteso)"
            )
            summary.ok += 1
        else:
            status = "ok"
            if stmt_match.kind == "ok_pn":
                message = f"RF + PN incasso {pn_reg} in scheda; reg PN {bank_reg} in banca"
            elif stmt_match.kind == "ok_pn_on_paypal":
                message = (
                    f"RF + PN incasso {pn_reg} in scheda; reg {bank_reg} su PayPal "
                    f"(su PayPal di norma va RF {num})"
                )
            else:
                message = f"RF {num} in scheda e su PayPal"
            summary.ok += 1
            summary.ok_bank += 1

        account_in_scheda = scheda_account
        client_name, partitario, source_file = _scheda_client_info(scheda_row)
        rf_amount = rf.dare if rf and rf.dare > 0 else (rf.avere if rf else None)
        pn_amount = pn.avere if pn and pn.avere > 0 else (pn.dare if pn else None)

        out.append(
            RegivaEvasionRow(
                regiva_year=year,
                regiva_number=num,
                regiva_display=regiva_display,
                order_label=order_label,
                shopify_order_id=shopify_order_id,
                payment_prefix=payment_prefix,
                payment_channel=payment_channel,
                expected_account=expected_label,
                account_in_scheda=account_in_scheda,
                client_name=client_name,
                partitario=partitario,
                source_file=source_file,
                rf_in_scheda=rf is not None,
                rf_date=rf.reg_date if rf else None,
                rf_amount=rf_amount,
                pn_incasso_reg=pn_reg,
                pn_incasso_date=pn.reg_date if pn else None,
                pn_incasso_amount=pn_amount,
                reg_pn_estratto=bank_reg,
                bank_channel=bank_ch,
                bank_tx_id=bank_tid,
                bank_reg=bank_reg,
                bank_date=bank_dt,
                status=status,
                message=message,
            )
        )

    return summary, out
