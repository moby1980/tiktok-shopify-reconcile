from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

ALLOWED_ARCHIVE_DIRS = frozenset(
    {
        "estratti_ba",
        "estratti_cc",
        "estratti_pp",
        "credit_card",
        "income_kl",
        "income_tt",
        "ordini_kl",
        "ordini_sh",
        "ordini_tt",
        "goodbarber",
        "stripe_payouts",
        "shopify_payments",
        "raw",
    }
)

ALLOWED_SUFFIXES = frozenset({".pdf", ".csv", ".xlsx", ".xls"})

KIND_ARCHIVE_DIR = {
    "bank": "estratti_ba",
    "paypal": "estratti_pp",
    "credit_card": "credit_card",
    "klarna": "income_kl",
    "klarna_orders": "ordini_kl",
    "tiktok": "income_tt",
    "tiktok_orders": "ordini_tt",
    "shopify": "ordini_sh",
    "goodbarber": "goodbarber",
    "stripe": "stripe_payouts",
    "shopify_payments": "shopify_payments",
}

KIND_TITLES = {
    "bank": "Estratti conto banca",
    "paypal": "Estratti conto PayPal",
    "credit_card": "File carta di credito",
    "klarna": "File Klarna settlement",
    "klarna_orders": "File ordini Klarna",
    "tiktok": "File pagamenti TikTok",
    "tiktok_orders": "File ordini TikTok",
    "shopify": "File ordini Shopify",
    "goodbarber": "File GoodBarber",
    "stripe": "File Stripe payouts",
    "shopify_payments": "File Shopify Payments",
}

KIND_NOTES = {
    "paypal": (
        "I movimenti in tabella arrivano dalla sync API PayPal. "
        "Qui restano gli estratti PDF archiviati, se presenti."
    ),
    "bank": "I PDF restano in data/estratti_ba. Clicca il nome per aprirli.",
}

_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_filename(name: str) -> str:
    base = Path(str(name or "")).name.strip()
    base = _UNSAFE_NAME.sub("_", base).strip(" .")
    return base or "file"


def _is_paypal_name(name: str) -> bool:
    return "paypal" in name.lower()


def _is_card_name(name: str) -> bool:
    n = name.lower()
    return "listamovimenti" in n or "credit_card" in n or n.startswith("carta")


def archive_dir_for_kind(kind: str, original_name: str = "") -> str:
    if kind == "tiktok":
        suffix = Path(original_name).suffix.lower()
        if suffix == ".csv":
            return "ordini_tt"
        return "income_tt"
    folder = KIND_ARCHIVE_DIR.get(kind)
    if not folder:
        raise ValueError(f"tipo archivio sconosciuto: {kind}")
    return folder


def _file_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def archive_bytes(
    data_dir: Path,
    kind: str,
    original_name: str,
    data: bytes,
) -> Path:
    folder = data_dir / archive_dir_for_kind(kind, original_name)
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / safe_filename(original_name)
    if dest.exists():
        existing = dest.read_bytes()
        if existing == data or _file_digest(existing) == _file_digest(data):
            return dest
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = folder / f"{dest.stem}_{stamp}{dest.suffix}"
    dest.write_bytes(data)
    return dest


def archive_existing_file(data_dir: Path, kind: str, src: Path) -> Path:
    src = Path(src).resolve()
    folder = (data_dir / archive_dir_for_kind(kind, src.name)).resolve()
    if src.parent == folder and src.is_file():
        return src
    return archive_bytes(data_dir, kind, src.name, src.read_bytes())


def _fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _fmt_mtime(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%d/%m/%Y %H:%M")


def _rel_posix(data_dir: Path, path: Path) -> str:
    return path.resolve().relative_to(data_dir.resolve()).as_posix()


def file_download_url(rel: str) -> str:
    return "/archivio/file?rel=" + quote(rel, safe="/")


def _iter_dir_files(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    out: list[Path] = []
    for path in folder.iterdir():
        if not path.is_file():
            continue
        if path.name.startswith("."):
            continue
        if path.suffix.lower() not in ALLOWED_SUFFIXES:
            continue
        out.append(path)
    return out


def _matches_kind(kind: str, path: Path) -> bool:
    name = path.name
    parent = path.parent.name
    if kind == "bank":
        return parent == "estratti_ba" and not _is_paypal_name(name) and not _is_card_name(name)
    if kind == "paypal":
        return parent == "estratti_pp" or _is_paypal_name(name)
    if kind == "credit_card":
        return parent in {"credit_card", "estratti_cc"} or (
            parent == "estratti_ba" and _is_card_name(name)
        )
    if kind == "klarna":
        return parent == "income_kl"
    if kind == "klarna_orders":
        return parent == "ordini_kl"
    if kind == "tiktok":
        return parent == "income_tt"
    if kind == "tiktok_orders":
        return parent == "ordini_tt"
    if kind == "shopify":
        return parent == "ordini_sh"
    if kind == "goodbarber":
        return parent == "goodbarber"
    if kind == "stripe":
        return parent == "stripe_payouts"
    if kind == "shopify_payments":
        return parent == "shopify_payments"
    return False


def _scan_dirs_for_kind(kind: str) -> list[str]:
    if kind == "bank":
        return ["estratti_ba"]
    if kind == "paypal":
        return ["estratti_pp", "estratti_ba"]
    if kind == "credit_card":
        return ["credit_card", "estratti_cc", "estratti_ba"]
    folder = KIND_ARCHIVE_DIR.get(kind)
    return [folder] if folder else []


def list_source_files(
    data_dir: Path,
    kind: str,
    *,
    work_year: int | None = None,
) -> list[dict[str, object]]:
    seen: set[str] = set()
    rows: list[dict[str, object]] = []
    for dirname in _scan_dirs_for_kind(kind):
        for path in _iter_dir_files(data_dir / dirname):
            if not _matches_kind(kind, path):
                continue
            rel = _rel_posix(data_dir, path)
            if rel in seen:
                continue
            seen.add(rel)
            st = path.stat()
            year_hit = bool(work_year) and str(work_year) in path.name
            rows.append(
                {
                    "name": path.name,
                    "rel": rel,
                    "url": file_download_url(rel),
                    "size_label": _fmt_size(st.st_size),
                    "mtime_label": _fmt_mtime(st.st_mtime),
                    "year_hit": year_hit,
                    "kind": kind,
                    "kind_title": KIND_TITLES.get(kind, kind),
                }
            )
    rows.sort(key=lambda r: (str(r["name"]).lower(), str(r["rel"])))
    return rows


def list_all_source_files(
    data_dir: Path,
    *,
    work_year: int | None = None,
) -> list[dict[str, object]]:
    kinds = [
        "bank",
        "paypal",
        "credit_card",
        "klarna",
        "klarna_orders",
        "shopify",
        "tiktok_orders",
        "tiktok",
        "shopify_payments",
        "goodbarber",
        "stripe",
    ]
    out: list[dict[str, object]] = []
    for kind in kinds:
        out.extend(list_source_files(data_dir, kind, work_year=work_year))
    return out


def resolve_archive_file(data_dir: Path, rel: str) -> Path | None:
    raw = (rel or "").replace("\\", "/").strip().lstrip("/")
    if not raw or ".." in Path(raw).parts:
        return None
    path = (data_dir / raw).resolve()
    try:
        path.relative_to(data_dir.resolve())
    except ValueError:
        return None
    if not path.is_file():
        return None
    if path.parent.name not in ALLOWED_ARCHIVE_DIRS:
        return None
    if path.suffix.lower() not in ALLOWED_SUFFIXES:
        return None
    return path


def media_type_for_path(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return "application/pdf"
    if suffix == ".csv":
        return "text/csv"
    if suffix == ".xlsx":
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if suffix == ".xls":
        return "application/vnd.ms-excel"
    return "application/octet-stream"


def missing_bank_source_files(db_path: Path) -> list[dict[str, object]]:
    if not db_path.is_file():
        return []
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT statement_period, source_pdf, COUNT(*) AS n
            FROM bank_transactions
            GROUP BY statement_period, source_pdf
            ORDER BY statement_period, source_pdf
            """
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    by_period: dict[str, int] = {}
    for period, source_pdf, n in rows:
        src = str(source_pdf or "").strip()
        exists = bool(src) and Path(src).is_file()
        if exists:
            continue
        key = str(period or "sconosciuto")
        by_period[key] = by_period.get(key, 0) + int(n or 0)
    return [
        {"period": period, "movements": movements, "source_name": ""}
        for period, movements in by_period.items()
    ]


def source_files_template_context(
    data_dir: Path,
    kind: str,
    *,
    work_year: int | None = None,
    db_path: Path | None = None,
) -> dict[str, object]:
    if kind == "all":
        files = list_all_source_files(data_dir, work_year=work_year)
        title = "Storico file caricati"
        note = (
            "I file originali restano in archivio, raggruppati per fonte "
            "(banca, PayPal, carta, Klarna e così via). Clicca il nome per aprirli."
        )
        missing: list[dict[str, object]] = []
        if db_path is not None:
            missing = missing_bank_source_files(db_path)
        return {
            "source_files": files,
            "source_files_title": title,
            "source_files_note": note,
            "source_files_missing": missing,
            "source_files_grouped": True,
        }
    files = list_source_files(data_dir, kind, work_year=work_year)
    missing = missing_bank_source_files(db_path) if kind == "bank" and db_path else []
    return {
        "source_files": files,
        "source_files_title": KIND_TITLES.get(kind, "File in archivio"),
        "source_files_note": KIND_NOTES.get(kind, "Clicca il nome per aprire o scaricare il file."),
        "source_files_missing": missing,
        "source_files_grouped": False,
    }
