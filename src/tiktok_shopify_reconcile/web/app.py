from __future__ import annotations

import logging
import os
import re
import sqlite3
import tempfile
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

import pandas as pd
from urllib.parse import quote, unquote, urlencode, urlparse

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from tiktok_shopify_reconcile.bank_match import (
    _shopify_order_labels_from_payout_ids,
    parse_shopify_payout_ids,
    run_bank_payment_match,
)
from tiktok_shopify_reconcile.database import (
    ensure_shopify_payments_table,
    ensure_shopify_table,
    quote_ident,
)
from tiktok_shopify_reconcile.pipeline import (
    BROWSE_OMIT_COLUMNS,
    fetch_table_page,
    reconciliation_summary,
    run_import,
    table_counts,
    table_counts_for_year,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.shopify_api import credentials_from_env, load_env_file
from tiktok_shopify_reconcile.shopify_bonifica import run_shopify_api_sync
from tiktok_shopify_reconcile.paypal_api import credentials_from_env as paypal_credentials_from_env
from tiktok_shopify_reconcile.paypal_import import (
    MAX_HISTORY_YEARS,
    resolve_since_date,
    run_paypal_statement_sync,
)
from tiktok_shopify_reconcile.paypal_match import run_paypal_order_match
from tiktok_shopify_reconcile.goodbarber_import import (
    fetch_goodbarber_orders_page,
    import_goodbarber_csv,
    rematch_all_goodbarber_regiva,
)
from tiktok_shopify_reconcile.goodbarber_suggest import enrich_payment_rows_goodbarber_suggest
from tiktok_shopify_reconcile.stripe_payout_import import (
    fetch_stripe_payouts_page,
    import_stripe_payouts_csv,
    match_stripe_payouts_to_bank,
)
from tiktok_shopify_reconcile.goodbarber_stripe_match import rematch_goodbarber_payment_chain
from tiktok_shopify_reconcile.pn_notes import (
    MAX_ATTACHMENT_BYTES as PN_MAX_ATTACHMENT_BYTES,
    STATEMENT_LABELS,
    PnNoteUpload,
    clear_pn_note_attachment,
    create_pn_note,
    delete_pn_note,
    get_pn_note,
    list_pn_notes,
    parse_amount_field,
    pn_note_attachment_path,
    pn_note_ids_by_reg,
    save_pn_note_attachment,
    update_pn_note,
)
from tiktok_shopify_reconcile.activities import (
    STATUS_IN_CORSO,
    STATUS_NUOVO,
    STATUS_TERMINATO,
    AttachmentUpload,
    add_attachments_to_event,
    add_note,
    add_standalone_attachments,
    attachment_file_path,
    board_counts,
    collect_attachment_uploads,
    complete_reminder,
    create_activity,
    delete_attachment,
    delete_note,
    event_type_label,
    get_activity,
    get_attachment,
    is_overdue,
    list_activity_attachments,
    list_attachments_by_activity,
    list_board_activities,
    list_events,
    list_reminders,
    parse_activity_note_form,
    set_activity_status,
    split_timeline,
    update_activity_fields,
    update_note,
)
from tiktok_shopify_reconcile.klarna_import import import_klarna_settlements_csv
from tiktok_shopify_reconcile.klarna_match import (
    confirm_klarna_order_suggestion,
    klarna_settlement_shopify_preview,
    link_klarna_order_manual,
    reject_klarna_order_suggestion,
    run_klarna_match,
)
from tiktok_shopify_reconcile.shopify_payments import run_shopify_payments_sync
from tiktok_shopify_reconcile.receipt_build import RECEIPT_FORMAT_FROM_YEAR
from tiktok_shopify_reconcile.receipts import (
    create_receipts_batch,
    generate_missing_receipts_for_year,
    fetch_receipt_order_rows,
    resolve_receipt_pdf_path,
)
from tiktok_shopify_reconcile.receipt_archive_import import (
    backfill_bank_regiva_from_index,
    effective_order_labels,
    import_receipt_archive_directory,
    suggest_regiva_for_bank_row,
)
from tiktok_shopify_reconcile.bank_bonifico_suggest import (
    bonifico_suggestion_detail,
    extract_bonifico_payer_name,
    format_bonifico_order_suggestion,
    is_private_incoming_bonifico,
    regiva_suggest_for_bonifico_candidates,
    suggest_shopify_orders_for_bonifico,
)
from tiktok_shopify_reconcile.reconciliation_bookmark import (
    SOURCE_BANK,
    SOURCE_CREDIT_CARD,
    SOURCE_PAYPAL,
    bookmark_view,
    save_bookmark_manual,
    update_bookmark_from_regiva_saves,
)
from tiktok_shopify_reconcile.tiktok import _parse_amount_eur_like

PKG_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(PKG_DIR / "templates"))
_log = logging.getLogger(__name__)

from tiktok_shopify_reconcile.gls_labelservice import (
    build_gls_send_preview,
    close_work_day,
    create_label_from_shipping,
    gls_labelservice_config_from_env,
    list_sped_on_gls,
    mark_label_created,
    save_label_pdf,
)
from tiktok_shopify_reconcile.shipping import (
    FORM_FIELDS as SHIPPING_FORM_FIELDS,
    GLS_ZONE_EXTRA_CEE,
    STATUS_DRAFT,
    STATUS_PRINTED,
    STATUS_VALIDATED,
    build_shipping_defaults,
    delete_shipping,
    get_shipping_by_id,
    get_shipping_by_order,
    gls_shipping_zone,
    gls_zone_label,
    list_printable,
    list_shipping,
    list_shopify_orders_pending_shipping,
    save_shipping,
    validate_shipping,
)
from tiktok_shopify_reconcile.shipping_shopify import push_shipping_tracking_to_shopify


def _shipping_gls_context(*, status: str | None, shipping_id: int | None) -> dict[str, object]:
    cfg = gls_labelservice_config_from_env()
    st = (status or "").strip().lower()
    sid = int(shipping_id) if shipping_id is not None else None
    return {
        "gls_mu162_ready": cfg.is_ready,
        "can_create_gls_label": bool(
            cfg.is_ready and st == STATUS_VALIDATED and sid is not None
        ),
        "status_norm": st,
    }


def _shipping_order_matches_query(row: dict[str, object], query: str) -> bool:
    q = str(query or "").strip().lower().lstrip("#")
    if not q:
        return True
    haystacks = [
        str(row.get("order_name") or ""),
        str(row.get("shopify_order_id") or ""),
        str(row.get("recipient_name") or ""),
        str(row.get("bda_ddt") or ""),
    ]
    return any(q in h.lower() or f"#{q}" in h.lower() for h in haystacks)


def _filter_shipping_rows(
    rows: list[dict[str, object]], query: str
) -> list[dict[str, object]]:
    q = str(query or "").strip()
    if not q:
        return rows
    return [r for r in rows if _shipping_order_matches_query(r, q)]


def _do_shipping_create_label(shipping_id: int) -> RedirectResponse:
    """Crea etichetta MU162 per una riga ``validata``."""
    db = _db_path()
    cfg = gls_labelservice_config_from_env()
    if not cfg.is_ready:
        return RedirectResponse(
            url=f"/shipping?{urlencode({'err': 'MU162 non configurato in .env'})}",
            status_code=303,
        )
    if not db.exists():
        return RedirectResponse(url="/shipping", status_code=303)
    conn = sqlite3.connect(db)
    try:
        row = get_shipping_by_id(conn, shipping_id)
        if not row:
            return RedirectResponse(
                url=f"/shipping?{urlencode({'err': 'Etichetta inesistente.'})}",
                status_code=303,
            )
        st = (row.get("status") or "").strip().lower()
        oid = row.get("shopify_order_id")
        if st == STATUS_PRINTED:
            tracking = (row.get("tracking_number") or "").strip()
            msg = "Etichetta già creata su GLS."
            if tracking:
                msg += f" Tracking: {tracking}."
            return RedirectResponse(
                url=f"/shipping/order/{oid}?{urlencode({'ok': msg})}",
                status_code=303,
            )
        if st == STATUS_DRAFT:
            draft_err = "Valida l'etichetta (Salva e valida) prima di crearla su GLS."
            return RedirectResponse(
                url=f"/shipping/order/{oid}?{urlencode({'err': draft_err})}",
                status_code=303,
            )
        if st != STATUS_VALIDATED:
            invalid_err = f"Stato etichetta non valido: {st or '?'}."
            return RedirectResponse(
                url=f"/shipping?{urlencode({'err': invalid_err})}",
                status_code=303,
            )
        res = create_label_from_shipping(row, cfg, conn=conn)
        if not res.success:
            return RedirectResponse(
                url=f"/shipping/order/{oid}?{urlencode({'err': res.error or 'errore GLS'})}",
                status_code=303,
            )
        if res.label_pdf:
            save_label_pdf(shipping_id, res.label_pdf)
        mark_label_created(conn, shipping_id, res)
        conn.commit()
        push = push_shipping_tracking_to_shopify(conn, shipping_id)
        conn.commit()
        msg = f"Etichetta creata: {res.numero_spedizione or 'OK'}"
        if push.success:
            msg += f" · Shopify: {push.message}"
        else:
            msg += f" · Shopify non aggiornato: {push.message}"
        return RedirectResponse(
            url=f"/shipping/order/{oid}?{urlencode({'ok': msg})}",
            status_code=303,
        )
    except Exception as e:
        _log.exception("shipping_create_label failed id=%s", shipping_id)
        return RedirectResponse(
            url=f"/shipping?{urlencode({'err': str(e)})}",
            status_code=303,
        )
    finally:
        conn.close()


def _shipping_gls_preview_for_label(
    conn: sqlite3.Connection,
    shipping_id: int,
    *,
    cfg=None,
) -> tuple[dict[str, object] | None, RedirectResponse | None]:
    cfg = cfg or gls_labelservice_config_from_env()
    if not cfg.is_ready:
        return None, RedirectResponse(
            url=f"/shipping?{urlencode({'err': 'MU162 non configurato in .env'})}",
            status_code=303,
        )
    row = get_shipping_by_id(conn, shipping_id)
    if not row:
        return None, RedirectResponse(
            url=f"/shipping?{urlencode({'err': 'Etichetta inesistente.'})}",
            status_code=303,
        )
    st = (row.get("status") or "").strip().lower()
    oid = row.get("shopify_order_id")
    if st == STATUS_PRINTED:
        tracking = (row.get("tracking_number") or "").strip()
        msg = "Etichetta già creata su GLS."
        if tracking:
            msg += f" Tracking: {tracking}."
        return None, RedirectResponse(
            url=f"/shipping/order/{oid}?{urlencode({'ok': msg})}",
            status_code=303,
        )
    if st == STATUS_DRAFT:
        draft_err = "Valida l'etichetta (Salva e valida) prima di crearla su GLS."
        return None, RedirectResponse(
            url=f"/shipping/order/{oid}?{urlencode({'err': draft_err})}",
            status_code=303,
        )
    if st != STATUS_VALIDATED:
        invalid_err = f"Stato etichetta non valido: {st or '?'}."
        return None, RedirectResponse(
            url=f"/shipping?{urlencode({'err': invalid_err})}",
            status_code=303,
        )
    return build_gls_send_preview(row, cfg, conn=conn), None


from tiktok_shopify_reconcile.web.web_labels import (
    browse_column_labels,
    recon_browse_col_label,
    shopify_browse_col_label,
    tiktok_browse_col_label,
)
from tiktok_shopify_reconcile.work_year import (
    APP_DISPLAY_NAME,
    BANK_APPLY_FILTER_QS,
    BROWSE_CLEAR_FILTER_QS,
    WORK_YEAR_COOKIE_LEGACY,
    WORK_YEAR_COOKIE_MAX_AGE,
    WORK_YEAR_COOKIE_NAME,
    append_work_year_query,
    apply_browse_filter_cookies,
    bank_browse_dates,
    browse_filter_cookie_name,
    browse_skip_work_year_cookie,
    clear_all_browse_filter_cookies,
    effective_browse_dates,
    effective_order_year,
    get_work_year_from_request,
    next_url_after_work_year_change,
    normalize_browse_date,
    query_dates_fully_within_work_year,
    saved_browse_query,
    work_year_bounds,
)

BROWSE_FILTER_TABLE_SECTION = {
    "bank_transactions": "bank",
    "paypal_transactions": "paypal",
    "credit_card_transactions": "credit_card",
}


def _db_path() -> Path:
    raw = os.environ.get("TSR_DB", "data/reconcile.db")
    return Path(raw)


def _data_dir() -> Path:
    db = _db_path()
    parent = db.parent
    if parent.name and str(parent) not in (".", ""):
        return parent
    return Path("data")


app = FastAPI(title=APP_DISPLAY_NAME)
load_env_file()
templates.env.globals["APP_NAME"] = APP_DISPLAY_NAME
templates.env.globals["gls_shipping_zone"] = gls_shipping_zone
templates.env.globals["gls_zone_label"] = gls_zone_label
templates.env.globals["GLS_ZONE_EXTRA_CEE"] = GLS_ZONE_EXTRA_CEE


def _activity_priority_label(priority: str | None) -> str:
    labels = {"alta": "Alta", "media": "Media", "bassa": "Bassa"}
    return labels.get((priority or "").strip().lower(), priority or "—")


def _activity_status_label(status: str | None) -> str:
    labels = {"nuovo": "Nuovo", "in_corso": "In corso", "terminato": "Terminato"}
    return labels.get((status or "").strip().lower(), status or "—")


templates.env.globals["activity_priority_label"] = _activity_priority_label
templates.env.globals["activity_status_label"] = _activity_status_label
templates.env.globals["activity_event_type_label"] = event_type_label


def _work_year_template_context(request: Request) -> dict[str, object]:
    wy = get_work_year_from_request(request)
    skip = browse_skip_work_year_cookie(request)
    path = request.url.path.rstrip("/")
    if path.endswith("/browse/bank_transactions"):
        fd, td, _ = bank_browse_dates(request, section="bank")
    elif path.endswith("/browse/paypal_transactions"):
        fd, td, _ = bank_browse_dates(request, section="paypal")
    elif path.endswith("/browse/credit_card_transactions"):
        fd, td, _ = bank_browse_dates(request, section="credit_card")
    elif path.endswith("/note-pn"):
        fd, td = effective_browse_dates(
            request,
            (request.query_params.get("from_date") or "").strip() or None,
            (request.query_params.get("to_date") or "").strip() or None,
        )
    else:
        fd, td = effective_browse_dates(
            request,
            (request.query_params.get("from_date") or "").strip() or None,
            (request.query_params.get("to_date") or "").strip() or None,
        )
    return {
        "work_year": wy,
        "work_year_str": str(wy) if wy is not None else "",
        "work_year_filter_active": wy is not None and not skip,
        "work_year_from_date": fd or "",
        "work_year_to_date": td or "",
    }


def _reconciliation_bookmark_context(request: Request) -> dict[str, object]:
    path = (request.url.path or "/").rstrip("/") or "/"
    show = path == "/" or path.startswith("/browse/")
    base = {
        "bookmark_ok": unquote(request.query_params.get("bookmark_ok") or ""),
    }
    if not show:
        return base
    db = _db_path()
    if not db.exists():
        return {**base, "reconciliation_bookmark": None}
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        return {
            **base,
            "reconciliation_bookmark": bookmark_view(
                conn, work_year=get_work_year_from_request(request)
            ),
        }
    except Exception:
        _log.exception("reconciliation_bookmark context failed")
        return {**base, "reconciliation_bookmark": None}
    finally:
        conn.close()


def _parse_resume_id(request: Request) -> int | None:
    raw = (request.query_params.get("resume_id") or "").strip()
    if raw.isdigit():
        return int(raw)
    return None


def _display_browse_dates(request: Request) -> tuple[str, str]:
    fd, td = effective_browse_dates(
        request,
        (request.query_params.get("from_date") or "").strip() or None,
        (request.query_params.get("to_date") or "").strip() or None,
    )
    return fd or "", td or ""


def _browse_filter_clear_redirect(
    request: Request,
    table: str,
) -> RedirectResponse | None:
    if (request.query_params.get(BROWSE_CLEAR_FILTER_QS) or "").strip() != "1":
        return None
    section = BROWSE_FILTER_TABLE_SECTION.get(table)
    if section is None:
        return None
    page_size = min(200, max(10, int(request.query_params.get("page_size") or 50)))
    query = (request.query_params.get("q") or "").strip()
    qs: dict[str, str] = {
        "page": "1",
        "page_size": str(page_size),
        "q": query,
    }
    resp = RedirectResponse(
        f"/browse/{table}?" + urlencode(append_work_year_query(qs, request)),
        status_code=302,
    )
    resp.delete_cookie(browse_filter_cookie_name(section), path="/")
    return resp


def _bulk_save_redirect_url(request: Request, form, default: str) -> str:
    """Dopo Salva dal dialog «modifiche non salvate», torna al link richiesto."""
    raw = str(form.get("next_url") or "").strip()
    if not raw:
        return default
    parsed = urlparse(raw)
    if parsed.netloc and parsed.netloc != request.url.netloc:
        return default
    if parsed.netloc:
        target = parsed.path + ("?" + parsed.query if parsed.query else "")
    else:
        target = raw
    safe = _safe_internal_next_url(target, default="")
    return safe or default


def _redirect_after_form_save(
    request: Request,
    form,
    default_url: str,
    *,
    ok: str = "",
    err: str = "",
) -> str:
    target = _bulk_save_redirect_url(request, form, default_url)
    params: dict[str, str] = {}
    if ok:
        params["ok"] = ok
    if err:
        params["err"] = err
    if not params:
        return target
    sep = "&" if "?" in target else "?"
    return target + sep + urlencode(params)


def _browse_filter_response(
    request: Request,
    name: str,
    context: dict,
    *,
    section: str,
    from_date: str,
    to_date: str,
    custom: bool,
    q: str,
):
    resp = templates.TemplateResponse(request, name, context)
    return apply_browse_filter_cookies(
        request,
        resp,
        section=section,
        from_date=from_date,
        to_date=to_date,
        custom=custom,
        q=q,
    )


_tr_orig = templates.TemplateResponse


def _template_response(request: Request, name: str, context: dict, *args, **kwargs):
    ctx = {
        **_work_year_template_context(request),
        **_reconciliation_bookmark_context(request),
        **context,
    }
    return _tr_orig(request, name, ctx, *args, **kwargs)


templates.TemplateResponse = _template_response


def _format_iso_date_to_it(value: object) -> object:
    if isinstance(value, str) and len(value) == 10 and value[4] == "-" and value[7] == "-":
        try:
            dt = datetime.strptime(value, "%Y-%m-%d")
            return dt.strftime("%d/%m/%Y")
        except ValueError:
            return value
    return value


def _paypal_tariffa_netto(
    credit: object, debit: object, fee_amount: object
) -> tuple[float | None, float | None]:
    """Lordo = credit/debit; tariffa = |fee|; netto = lordo + fee (fee PayPal è negativo)."""
    fee_f: float | None
    try:
        fee_f = float(fee_amount) if fee_amount is not None else None
    except (TypeError, ValueError):
        fee_f = None
    tariffa = round(abs(fee_f), 2) if fee_f is not None else None
    try:
        if credit is not None:
            return tariffa, round(float(credit) + (fee_f or 0), 2)
        if debit is not None:
            return tariffa, round(float(debit) + (fee_f or 0), 2)
    except (TypeError, ValueError):
        pass
    return tariffa, None


def _browse_datetime_cell_to_it(val: object) -> object:
    """Qualsiasi data/ora parsabile → solo gg/mm/aaaa (IT)."""
    if val is None:
        return None
    s0 = str(val).strip()
    if not s0:
        return None
    if len(s0) >= 10 and s0[4] == "-" and s0[7] == "-":
        return _format_iso_date_to_it(s0[:10])
    dt = pd.to_datetime(s0, errors="coerce", utc=False, dayfirst=False, format="mixed")
    if pd.notna(dt):
        return _format_iso_date_to_it(dt.strftime("%Y-%m-%d"))
    return s0


def _normalize_order_search_pattern(order_search: str) -> str:
    """Rimuove spazi/tab per match affidabile su ID lunghi (TikTok, Shopify, tag)."""
    compact = re.sub(r"[\s\t]+", "", order_search.strip())
    return f"%{compact}%"


def _shopify_order_ids_from_reconcile_ref(ref: object) -> list[int]:
    """Riferimenti `SH:<id>` separati da `|` (stesso incasso banca, più ordini Shopify)."""
    if ref is None:
        return []
    s = str(ref).strip()
    if not s:
        return []
    out: list[int] = []
    for part in s.split("|"):
        p = part.strip()
        if len(p) < 4 or p[:3].upper() != "SH:":
            continue
        tail = p[3:].strip()
        if not tail.isdigit():
            continue
        try:
            out.append(int(tail))
        except ValueError:
            continue
    return out


def _shopify_order_id_from_reconcile_ref(ref: object) -> int | None:
    """Primo segmento `SH:<id>` (match banca); per più ordini usare `_shopify_order_ids_from_reconcile_ref`."""
    ids = _shopify_order_ids_from_reconcile_ref(ref)
    return ids[0] if ids else None


def _shopify_order_links_from_payout_ids(
    db_path: Path,
    payout_ids: list[str],
) -> list[tuple[int, str]]:
    """Link ordine da righe ``shopify_payout_transactions`` (match payout SP:)."""
    if not payout_ids:
        return []
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_payout_transactions'",
        )
        if cur.fetchone() is None:
            return []
        placeholders = ",".join("?" * len(payout_ids))
        rows = conn.execute(
            f"""
            SELECT DISTINCT shopify_order_id, order_name
            FROM shopify_payout_transactions
            WHERE shopify_payout_id IN ({placeholders})
              AND shopify_order_id IS NOT NULL
              AND TRIM(CAST(shopify_order_id AS TEXT)) != ''
            ORDER BY order_name, shopify_order_id
            """,
            payout_ids,
        ).fetchall()
    finally:
        conn.close()
    out: list[tuple[int, str]] = []
    seen: set[int] = set()
    for oid_raw, order_name in rows:
        try:
            oid = int(str(oid_raw).strip())
        except (TypeError, ValueError):
            continue
        if oid in seen:
            continue
        seen.add(oid)
        label = str(order_name).strip() if order_name else f"#{oid}"
        out.append((oid, label))
    return out


def _payout_ids_for_bank_order_links(
    reconcile_ref: str,
    shopify_payout_ids: str | None,
) -> list[str]:
    """Payout Shopify solo se il rif. banca è SP: (non residui su match TikTok SH:)."""
    ref = (reconcile_ref or "").strip()
    ref_u = ref.upper()
    if ref_u.startswith("TT:") or ref_u.startswith("KL:"):
        return []
    if ref_u.startswith("SH:") and "SP:" not in ref_u:
        return []
    return parse_shopify_payout_ids(
        reconcile_ref=ref,
        shopify_payout_ids=shopify_payout_ids,
    )


def _shopify_order_links_for_bank_row(
    db_path: Path,
    *,
    reconcile_ref: str,
    shopify_payout_ids: str | None,
    shopify_order_labels: str | None,
) -> list[tuple[int, str]]:
    """Collegamenti cliccabili: ordini SH: e ordini nei payout SP:."""
    ref = reconcile_ref or ""
    links: list[tuple[int, str]] = []
    seen_ids: set[int] = set()
    label_by_id = _shopify_order_labels_by_id(
        db_path,
        _shopify_order_ids_from_reconcile_ref(ref),
    )
    for oid in sorted(_shopify_order_ids_from_reconcile_ref(ref)):
        if oid not in seen_ids:
            seen_ids.add(oid)
            links.append((oid, label_by_id.get(oid, f"#{oid}")))
    payout_ids = _payout_ids_for_bank_order_links(ref, shopify_payout_ids)
    for oid, label in _shopify_order_links_from_payout_ids(db_path, payout_ids):
        if oid not in seen_ids:
            seen_ids.add(oid)
            links.append((oid, label))
    if links:
        return links
    # Solo testo salvato (es. backfill parziale): mostra etichette senza link
    if shopify_order_labels and str(shopify_order_labels).strip():
        for part in str(shopify_order_labels).split("|"):
            p = part.strip()
            if p:
                links.append((0, p))
    return links


def _shopify_order_labels_by_id(db_path: Path, order_ids: list[int]) -> dict[int, str]:
    """Mappa ID interno Shopify -> etichetta utente (`#2020`)."""
    if not order_ids:
        return {}
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'"
        )
        if cur.fetchone() is None:
            return {}
        unique_ids = sorted(set(order_ids))
        placeholders = ",".join("?" * len(unique_ids))
        cur = conn.execute(
            f"""
            SELECT shopify_order_id, order_label, order_name
            FROM shopify_orders
            WHERE shopify_order_id IN ({placeholders})
            """,
            unique_ids,
        )
        out: dict[int, str] = {}
        for sid_raw, order_label, order_name in cur.fetchall():
            try:
                sid = int(sid_raw)
            except (TypeError, ValueError):
                continue
            out[sid] = (
                (str(order_label).strip() if order_label else "")
                or (str(order_name).strip() if order_name else "")
                or f"#{sid}"
            )
        return out
    finally:
        conn.close()


def _safe_internal_next_url(next_url: str | None, default: str = "/") -> str:
    raw = (next_url or "").strip()
    if not raw.startswith("/"):
        return default
    if raw.startswith("//"):
        return default
    return raw


def _normalize_tiktok_order_id(val: object) -> str:
    if val is None:
        return ""
    return re.sub(r"[\s\t]+", "", str(val).strip())


def _shopify_orders_by_tiktok_ids(
    conn: sqlite3.Connection,
    tiktok_ids: list[str],
) -> dict[str, list[tuple[int, str]]]:
    """Mappa ID TikTok normalizzato → [(shopify_order_id, etichetta), …]."""
    out: dict[str, list[tuple[int, str]]] = defaultdict(list)
    norm_ids = sorted({_normalize_tiktok_order_id(t) for t in tiktok_ids if _normalize_tiktok_order_id(t)})
    if not norm_ids:
        return out
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'",
    )
    if cur.fetchone() is None:
        return out
    sh_cols = {r[1] for r in conn.execute("PRAGMA table_info(shopify_orders)").fetchall()}
    if "tiktok_order_id" not in sh_cols or "shopify_order_id" not in sh_cols:
        return out
    placeholders = ",".join("?" * len(norm_ids))
    cur = conn.execute(
        f"""
        SELECT {quote_ident('shopify_order_id')},
               {quote_ident('order_label')},
               {quote_ident('order_name')},
               {quote_ident('tiktok_order_id')}
        FROM {quote_ident('shopify_orders')}
        WHERE TRIM(REPLACE(REPLACE(
          CAST({quote_ident('tiktok_order_id')} AS TEXT), char(9), ''), ' ', ''))
        IN ({placeholders})
        """,
        norm_ids,
    )
    for sid_raw, ol, on, tid in cur.fetchall():
        if sid_raw is None:
            continue
        tid_n = _normalize_tiktok_order_id(tid)
        if not tid_n:
            continue
        try:
            sid = int(sid_raw)
        except (TypeError, ValueError):
            continue
        lab = (str(ol).strip() if ol else "") or (str(on).strip() if on else "") or f"#{sid}"
        out[tid_n].append((sid, lab))
    return out


# Campi Shopify salvati con ora/timezone (CSV / ISO): in UI solo gg/mm/aaaa.
SHOPIFY_UI_DATE_KEYS: frozenset[str] = frozenset(
    {
        "order_date",
        "paid_at",
        "order_created_at",
        "imported_at",
        "issued_at",
        "recon_payout_date",
        "transaction_date",
    }
)


def _shopify_date_only_display(value: object) -> object:
    """Es. 2026-05-09 16:35:38 +0200 o ISO completo → 09/05/2026."""
    if value is None:
        return None
    s = str(value).strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return _format_iso_date_to_it(s[:10])
    return value


def _parse_optional_float(s: str) -> float | None:
    t = (s or "").strip().replace(",", ".")
    if not t:
        return None
    try:
        return float(t)
    except ValueError:
        return None


# Intestazioni tabella browse Shopify (compatte)
# Colonne DB da non mostrare nel browse (nome/link già in prima colonna o ridondanti).
SHOPIFY_BROWSE_HIDE_COLS: frozenset[str] = frozenset(
    {"order_name", "order_label", "export_source"}
)

TIKTOK_BROWSE_HIDE_COLS: frozenset[str] = frozenset({"export_source"})

TIKTOK_DETAIL_HIDE_COLS: frozenset[str] = frozenset(
    {"row_hash", "imported_at", "export_source", "tiktok_order_id"}
)

TIKTOK_DETAIL_LINE_COLS: tuple[str, ...] = (
    "seller_sku",
    "sku_id",
    "product_name",
    "product_title",
    "quantity",
    "order_amount",
    "platform_commission",
    "platform_commission_amount",
    "shipping_fee",
    "currency",
)

TIKTOK_UI_DATE_KEYS: frozenset[str] = frozenset(
    {
        "recon_order_date",
        "paid_time",
        "created_time",
        "ship_by_date",
        "delivery_time",
        "rts_time",
        "cancelled_time",
        "imported_at",
    }
)


def _tiktok_column_is_datetimeish(col: str) -> bool:
    if col in TIKTOK_UI_DATE_KEYS:
        return True
    cl = col.lower()
    return cl.endswith("_time") or cl.endswith("_date") or cl.endswith("_at")


def _tiktok_detail_format_cell(col: str, val: object) -> object:
    if val is None:
        return None
    if _tiktok_column_is_datetimeish(col):
        d = _browse_datetime_cell_to_it(val)
        return str(d) if d is not None else val
    if col.endswith("_amount") or col in ("order_amount", "fees", "total_settlement_amount"):
        p = _parse_optional_float(str(val).replace("EUR", "").replace("€", ""))
        if p is not None:
            return round(p, 2)
    return val


TIKTOK_BROWSE_DATE_CANDIDATES: tuple[str, ...] = (
    "recon_order_date",
    "order_date",
    "order_created_date",
    "order_delivery_date",
    "statement_date",
    "created_time",
)


def _tiktok_browse_pick_date_column(
    conn: sqlite3.Connection,
    table: str,
    col_idx: dict[str, int],
) -> str | None:
    """Colonna data con almeno un valore (evita ``recon_order_date`` vuota che nasconde tutti gli ordini)."""
    t = quote_ident(table)
    for c in TIKTOK_BROWSE_DATE_CANDIDATES:
        if c not in col_idx:
            continue
        cur = conn.execute(
            f"SELECT 1 FROM {t} "
            f"WHERE {quote_ident(c)} IS NOT NULL AND TRIM({quote_ident(c)}) != '' LIMIT 1",
        )
        if cur.fetchone():
            return c
    return None


def _tiktok_sql_date_compare_expr(col: str) -> str:
    """Confronti ISO anche su date TikTok tipo ``2025/04/01``."""
    q = quote_ident(col)
    if col in (
        "order_created_date",
        "order_delivery_date",
        "statement_date",
        "payment_initiation_date",
        "payment_completion_date",
    ):
        return f"substr(replace({q}, '/', '-'), 1, 10)"
    return q


def _tiktok_browse_pick_amount_column(col_idx: dict[str, int]) -> str | None:
    for c in (
        "order_amount",
        "total_amount",
        "total_settlement_amount",
        "settlement_amount",
        "order_settlement_amount",
    ):
        if c in col_idx:
            return c
    return None


def _tiktok_sql_try_amount_real(col: str) -> str:
    """Espressione SQLite → REAL da celle tipo ``22,03 EUR``."""
    q = quote_ident(col)
    cleaned = (
        f"NULLIF(TRIM(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE({q}, ''), 'EUR', ''), "
        f"'€', ''), ' ', ''), ',', '.')), '')"
    )
    return f"CASE WHEN {cleaned} IS NULL THEN NULL ELSE CAST({cleaned} AS REAL) END"


def _fetch_tiktok_orders_browse(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    from_date: str | None,
    to_date: str | None,
    order_search: str | None,
    total_min: float | None,
    total_max: float | None,
    omit_columns: frozenset[str],
) -> tuple[list[str], list[tuple[object, object, object, list[tuple[int, str]], tuple]], bool]:
    """
    Stessa idea della browse Shopify: Ordine, Data, resto colonne; filtri data / testo / importo.
    """
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tiktok_order_details'",
        )
        if cur.fetchone() is None:
            return ["ID ordine", "Data", "Ordine Shopify"], [], False
        cols_all = [r[1] for r in conn.execute("PRAGMA table_info(tiktok_order_details)").fetchall()]
        col_idx = {c: i for i, c in enumerate(cols_all)}
        if "tiktok_order_id" not in col_idx:
            return ["ID ordine", "Data", "Ordine Shopify"], [], False

        date_col = _tiktok_browse_pick_date_column(conn, "tiktok_order_details", col_idx)
        amt_col = _tiktok_browse_pick_amount_column(col_idx)
        date_cmp = _tiktok_sql_date_compare_expr(date_col) if date_col else None

        rest = [
            c
            for c in cols_all
            if c not in omit_columns
            and c != date_col
            and c not in TIKTOK_BROWSE_HIDE_COLS
        ]
        if date_col == "recon_order_date":
            rest = [c for c in rest if c != "order_date"]
        elif date_col == "order_date":
            rest = [c for c in rest if c != "recon_order_date"]
        priority = (
            "order_status",
            "order_type",
            "order_amount",
            "currency",
            "payment_method",
            "quantity",
            "sku_id",
            "seller_sku",
            "product_name",
            "product_title",
            "recipient",
            "buyer_email",
        )
        rest_set = set(rest)
        pref = [c for c in priority if c in rest_set]
        pref.extend([c for c in rest if c not in pref])
        rest = pref
        rest = [c for c in rest if c not in ("tiktok_order_id", "order_id")]

        where_parts: list[str] = ["1 = 1"]
        params: list[object] = []
        if date_cmp and from_date and from_date.strip():
            where_parts.append(f"{date_cmp} >= ?")
            params.append(from_date.strip()[:10])
        if date_cmp and to_date and to_date.strip():
            where_parts.append(f"{date_cmp} <= ?")
            params.append(to_date.strip()[:10])
        if order_search and order_search.strip():
            qpat = _normalize_order_search_pattern(order_search)
            compact = re.sub(r"[\s\t]+", "", order_search.strip())
            search_keys = (
                "tiktok_order_id",
                "order_id",
                "product_name",
                "product_title",
                "seller_sku",
                "sku_id",
                "buyer_email",
                "recipient",
            )
            or_parts: list[str] = []
            for k in search_keys:
                if k in col_idx:
                    or_parts.append(
                        "REPLACE(REPLACE(CAST("
                        f"{quote_ident(k)} AS TEXT), char(9), ''), ' ', '') LIKE ?"
                    )
                    params.append(qpat)
            if compact.isdigit():
                for k in ("tiktok_order_id", "order_id"):
                    if k in col_idx:
                        or_parts.append(
                            "TRIM(REPLACE(REPLACE(CAST("
                            f"{quote_ident(k)} AS TEXT), char(9), ''), ' ', '')) = ?"
                        )
                        params.append(compact)
            if or_parts:
                where_parts.append("(" + " OR ".join(or_parts) + ")")
        if total_min is not None and amt_col:
            ax = _tiktok_sql_try_amount_real(amt_col)
            where_parts.append(f"({ax} IS NOT NULL AND {ax} >= ?)")
            params.append(total_min)
        if total_max is not None and amt_col:
            ax = _tiktok_sql_try_amount_real(amt_col)
            where_parts.append(f"({ax} IS NOT NULL AND {ax} <= ?)")
            params.append(total_max)
        tid_c = quote_ident("tiktok_order_id")
        if date_col:
            dc = quote_ident(date_col)
            order_clause = (
                f"ORDER BY (ranked.{dc} IS NULL), ranked.{dc} DESC, ranked.{tid_c} DESC"
            )
        else:
            order_clause = f"ORDER BY ranked.{tid_c} DESC"
        where_sql = " AND ".join(where_parts)
        t_tab = quote_ident("tiktok_order_details")
        row_rank_key = quote_ident("row_hash") if "row_hash" in col_idx else "rowid"
        inner_cols = ", ".join(f"base.{quote_ident(c)}" for c in cols_all)
        outer_cols = ", ".join(f"ranked.{quote_ident(c)}" for c in cols_all)
        sql = (
            f"WITH base AS (SELECT * FROM {t_tab} WHERE {where_sql}), "
            f"ranked AS (SELECT {inner_cols}, "
            f"ROW_NUMBER() OVER (PARTITION BY base.{tid_c} ORDER BY base.{row_rank_key}) AS __rn "
            f"FROM base) "
            f"SELECT {outer_cols} FROM ranked WHERE ranked.__rn = 1 "
            f"{order_clause} LIMIT ? OFFSET ?"
        )
        params.extend([limit + 1, offset])
        cur = conn.execute(sql, params)
        raw_rows = cur.fetchall()
        has_next = len(raw_rows) > limit
        raw_rows = raw_rows[:limit]

        oids_for_sh: list[str] = []
        for r in raw_rows:
            tid_n = _normalize_tiktok_order_id(r[col_idx["tiktok_order_id"]])
            if tid_n:
                oids_for_sh.append(tid_n)
        sh_by_tid = _shopify_orders_by_tiktok_ids(conn, oids_for_sh)

        def label_for(r: tuple) -> object:
            if "order_id" in col_idx:
                v = r[col_idx["order_id"]]
                if v is not None and str(v).strip():
                    return v
            for k in ("product_name", "product_title", "seller_sku"):
                if k in col_idx:
                    v = r[col_idx[k]]
                    if v is not None and str(v).strip():
                        return v
            return r[col_idx["tiktok_order_id"]]

        out: list[tuple[object, object, object, list[tuple[int, str]], tuple]] = []
        for r in raw_rows:
            oid = r[col_idx["tiktok_order_id"]]
            label = label_for(r)
            tid_n = _normalize_tiktok_order_id(oid)
            sh_links = sh_by_tid.get(tid_n, [])
            d_disp = ""
            if date_col and r[col_idx[date_col]] is not None:
                raw_d = _browse_datetime_cell_to_it(r[col_idx[date_col]])
                d_disp = str(raw_d) if raw_d is not None else ""
            if not d_disp and "paid_time" in col_idx and r[col_idx["paid_time"]]:
                raw_d = _browse_datetime_cell_to_it(r[col_idx["paid_time"]])
                d_disp = str(raw_d) if raw_d is not None else ""
            if not d_disp and "created_time" in col_idx and r[col_idx["created_time"]]:
                raw_d = _browse_datetime_cell_to_it(r[col_idx["created_time"]])
                d_disp = str(raw_d) if raw_d is not None else ""
            rest_vals_list: list[object] = []
            for c in rest:
                val = r[col_idx[c]]
                if _tiktok_column_is_datetimeish(c):
                    val = _browse_datetime_cell_to_it(val)
                elif amt_col and c == amt_col and val is not None:
                    p = _parse_optional_float(str(val).replace("EUR", "").replace("€", ""))
                    if p is not None:
                        val = round(p, 2)
                rest_vals_list.append(val)
            out.append((oid, label, d_disp if d_disp else "—", sh_links, tuple(rest_vals_list)))
        header_rest = [tiktok_browse_col_label(c) for c in rest]
        header = ["ID ordine", "Data", "Ordine Shopify"] + header_rest
        return header, out, has_next
    finally:
        conn.close()


TIKTOK_ORDER_FEE_COL_CANDIDATES: frozenset[str] = frozenset(
    {
        "platform_commission",
        "platform_commission_amount",
        "seller_commission",
        "affiliate_commission",
        "affiliate_commission_amount",
        "shipping_fee",
        "shipping_fee_amount",
        "dynamic_fee",
        "sfp_service_fee",
        "bonus_service_fee",
        "product_tax",
        "tax_amount",
        "taxes",
        "transaction_fee",
        "payment_fee",
        "service_fee",
    }
)

TIKTOK_ORDER_AMOUNT_COL_CANDIDATES: tuple[str, ...] = (
    "order_amount",
    "total_amount",
    "subtotal",
    "seller_price",
)


def _tiktok_pick_order_amount_and_fee_cols(order_cols: set[str]) -> tuple[str | None, list[str]]:
    amt = None
    for c in TIKTOK_ORDER_AMOUNT_COL_CANDIDATES:
        if c in order_cols:
            amt = c
            break
    fees = sorted(TIKTOK_ORDER_FEE_COL_CANDIDATES & order_cols)
    return amt, fees


def _aggregate_tiktok_order_economics(
    detail_rows: list[tuple],
    detail_cols: list[str],
    *,
    amount_col: str | None,
    fee_cols: list[str],
) -> dict[str, dict[str, object]]:
    """
    Per ``tiktok_order_id``: max importo ordine, fee (max per tipo di colonna poi somma), n. righe.
    Le fee duplicate su più SKU usano il massimo per colonna per ridurre il doppio conteggio.
    """
    idx = {c: i for i, c in enumerate(detail_cols)}
    if "tiktok_order_id" not in idx:
        return {}
    by_oid: dict[str, list[tuple]] = defaultdict(list)
    for r in detail_rows:
        oid = str(r[idx["tiktok_order_id"]]).strip()
        if oid:
            by_oid[oid].append(r)
    out: dict[str, dict[str, object]] = {}
    for oid, lines in by_oid.items():
        n_lines = len(lines)
        order_gross: float | None = None
        if amount_col and amount_col in idx:
            for ln in lines:
                v = _parse_amount_eur_like(ln[idx[amount_col]])
                if v is not None:
                    order_gross = v if order_gross is None else max(order_gross, v)
        fee_sum = 0.0
        for fc in fee_cols:
            if fc not in idx:
                continue
            col_max: float | None = None
            for ln in lines:
                v = _parse_amount_eur_like(ln[idx[fc]])
                if v is not None:
                    col_max = v if col_max is None else max(col_max, v)
            if col_max is not None:
                fee_sum += col_max
        expected = None
        if order_gross is not None:
            expected = round(order_gross - fee_sum, 2)
        out[oid] = {
            "order_gross": order_gross,
            "fee_sum": round(fee_sum, 2) if fee_sum else 0.0,
            "expected_net": expected,
            "lines": n_lines,
        }
    return out


def _fetch_tiktok_payments_browse(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    from_date: str | None,
    to_date: str | None,
    order_search: str | None,
) -> tuple[list[str], list[tuple[object, ...]], bool]:
    """
    Pagamenti TikTok collegati agli ordini: totali da ``tiktok_order_details``, congruenza pag. vs netto atteso.
    """
    tol = 0.05
    headers = (
        "ID TikTok",
        "ID Shopify",
        "Ordine SH",
        "ID pag. TT",
        "Data avvio pag.",
        "Data pag.",
        "Importo pag.",
        "Tot. ordine",
        "Fee (stim.)",
        "Atteso netto",
        "Delta €",
        "Congruenza",
        "Righe ord.",
    )
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tiktok_payments'",
        )
        if cur.fetchone() is None:
            return list(headers), [], False
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tiktok_order_details'",
        )
        have_orders = cur.fetchone() is not None
        od_cols: set[str] = set()
        if have_orders:
            od_cols = {
                r[1] for r in conn.execute("PRAGMA table_info(tiktok_order_details)").fetchall()
            }
        amount_col, fee_cols = _tiktok_pick_order_amount_and_fee_cols(od_cols)

        pay_cols = [r[1] for r in conn.execute("PRAGMA table_info(tiktok_payments)").fetchall()]
        if "tiktok_order_id" not in pay_cols:
            return list(headers), [], False
        select_pay = ", ".join(quote_ident(c) for c in pay_cols)
        where_parts: list[str] = ["1 = 1"]
        params: list[object] = []
        if order_search and order_search.strip():
            compact = re.sub(r"[\s\t]+", "", order_search.strip())
            qpat = _normalize_order_search_pattern(order_search)
            w_oid_like = (
                "REPLACE(REPLACE(CAST("
                f"{quote_ident('tiktok_order_id')} AS TEXT), char(9), ''), ' ', '') LIKE ?"
            )
            or_parts: list[str] = [w_oid_like]
            or_params: list[object] = [qpat]
            if compact.isdigit():
                w_oid_eq = (
                    "TRIM(REPLACE(REPLACE(CAST("
                    f"{quote_ident('tiktok_order_id')} AS TEXT), char(9), ''), ' ', '')) = ?"
                )
                or_parts.append(w_oid_eq)
                or_params.append(compact)
            if "tiktok_payment_id" in pay_cols:
                w_pid_like = (
                    "REPLACE(REPLACE(CAST("
                    f"{quote_ident('tiktok_payment_id')} AS TEXT), char(9), ''), ' ', '') LIKE ?"
                )
                or_parts.append(w_pid_like)
                or_params.append(qpat)
                if compact.isdigit():
                    w_pid_eq = (
                        "TRIM(REPLACE(REPLACE(CAST("
                        f"{quote_ident('tiktok_payment_id')} AS TEXT), char(9), ''), ' ', '')) = ?"
                    )
                    or_parts.append(w_pid_eq)
                    or_params.append(compact)
            where_parts.append("(" + " OR ".join(or_parts) + ")")
            params.extend(or_params)
        pay_date_col = "recon_payment_date" if "recon_payment_date" in pay_cols else None
        if not pay_date_col and "payment_completion_date" in pay_cols:
            pay_date_col = "payment_completion_date"
        if pay_date_col:
            date_cmp = _tiktok_sql_date_compare_expr(pay_date_col)
            if from_date and from_date.strip():
                where_parts.append(f"{date_cmp} >= ?")
                params.append(from_date.strip()[:10])
            if to_date and to_date.strip():
                where_parts.append(f"{date_cmp} <= ?")
                params.append(to_date.strip()[:10])
        where_sql = " AND ".join(where_parts)
        date_order = ""
        if "recon_payment_date" in pay_cols:
            date_order = (
                f"ORDER BY ({quote_ident('recon_payment_date')} IS NULL), "
                f"{quote_ident('recon_payment_date')} DESC, "
                f"{quote_ident('tiktok_order_id')} DESC"
            )
        else:
            date_order = f"ORDER BY {quote_ident('tiktok_order_id')} DESC"
        sql = (
            f"SELECT {select_pay} FROM {quote_ident('tiktok_payments')} "
            f"WHERE {where_sql} {date_order} LIMIT ? OFFSET ?"
        )
        params.extend([limit + 1, offset])
        cur = conn.execute(sql, params)
        raw = cur.fetchall()
        has_next = len(raw) > limit
        raw = raw[:limit]
        pidx = {c: i for i, c in enumerate(pay_cols)}
        oids = []
        for r in raw:
            oid = str(r[pidx["tiktok_order_id"]]).strip() if r[pidx["tiktok_order_id"]] is not None else ""
            if oid:
                oids.append(oid)
        agg: dict[str, dict[str, object]] = {}
        if have_orders and oids:
            placeholders = ",".join("?" * len(oids))
            cur = conn.execute(
                f"SELECT * FROM {quote_ident('tiktok_order_details')} "
                f"WHERE {quote_ident('tiktok_order_id')} IN ({placeholders})",
                oids,
            )
            drows = cur.fetchall()
            dcols = [d[0] for d in cur.description] if cur.description else []
            agg = _aggregate_tiktok_order_economics(
                drows, dcols, amount_col=amount_col, fee_cols=fee_cols
            )

        sh_by_tid = _shopify_orders_by_tiktok_ids(conn, oids)

        out_rows: list[tuple[object, ...]] = []
        for r in raw:
            oid = str(r[pidx["tiktok_order_id"]]).strip() if r[pidx["tiktok_order_id"]] is not None else ""
            pay_date = r[pidx["recon_payment_date"]] if "recon_payment_date" in pidx else None
            pay_amt_raw = r[pidx["recon_payment_amount"]] if "recon_payment_amount" in pidx else None
            pay_amt = _parse_amount_eur_like(pay_amt_raw)
            pay_date_disp = ""
            if pay_date is not None:
                d = _browse_datetime_cell_to_it(pay_date)
                pay_date_disp = str(d) if d is not None else str(pay_date).strip()[:10]

            pay_id_disp: object = "—"
            if "tiktok_payment_id" in pidx:
                raw_pid = r[pidx["tiktok_payment_id"]]
                if raw_pid is not None and str(raw_pid).strip():
                    pay_id_disp = str(raw_pid).strip()
            elif "payment_id" in pidx:
                raw_pid = r[pidx["payment_id"]]
                if raw_pid is not None and str(raw_pid).strip():
                    pay_id_disp = str(raw_pid).strip()

            init_src = None
            if "recon_payment_initiation_date" in pidx:
                init_src = r[pidx["recon_payment_initiation_date"]]
            elif "payment_initiation_date" in pidx:
                init_src = r[pidx["payment_initiation_date"]]
            init_disp: object = "—"
            if init_src is not None:
                d0 = _browse_datetime_cell_to_it(init_src)
                init_disp = str(d0) if d0 is not None else str(init_src).strip()[:16]

            a = agg.get(oid, {})
            og = a.get("order_gross")
            fs = float(a.get("fee_sum") or 0.0)
            exp = a.get("expected_net")
            nlines = int(a.get("lines") or 0)
            delta: float | None = None
            congr: str
            tot_ord: object
            fee_disp: object
            atteso_disp: object
            delta_disp: object
            nlines_disp: object = nlines if nlines else "—"

            sh_list = sh_by_tid.get(_normalize_tiktok_order_id(oid), [])
            if len(sh_list) == 1:
                sh_sid: object = sh_list[0][0]
                sh_lbl: object = sh_list[0][1]
            elif len(sh_list) > 1:
                sh_sid = "multipli"
                sh_lbl = ", ".join(f"{s}:{t[:20]}" for s, t in sh_list[:5])
                if len(sh_list) > 5:
                    sh_lbl += "…"
            else:
                sh_sid = "—"
                sh_lbl = "—"

            if not have_orders:
                congr = "Importa ordini TikTok per il controllo"
                tot_ord = fee_disp = atteso_disp = delta_disp = "—"
            elif og is None:
                tot_ord = fee_disp = atteso_disp = delta_disp = "—"
                if nlines > 0 and amount_col is None:
                    congr = "Colonna importo ordine assente"
                elif nlines > 0:
                    congr = "Importo ordine non calcolabile"
                else:
                    congr = "Ordine non in DB"
            elif pay_amt is None:
                congr = "Importo pag. mancante"
                tot_ord = round(float(og), 2)
                fee_disp = round(fs, 2)
                atteso_disp = round(float(exp), 2) if exp is not None else "—"
                delta_disp = "—"
            else:
                tot_ord = round(float(og), 2)
                fee_disp = round(fs, 2)
                atteso_disp = (
                    round(float(exp), 2) if exp is not None else "—"
                )
                if exp is None:
                    congr = "—"
                    delta_disp = "—"
                else:
                    atteso_f = float(exp)
                    delta = round(pay_amt - atteso_f, 2)
                    delta_disp = delta
                    if abs(delta) <= tol:
                        congr = "OK"
                    else:
                        congr = f"Verificare (Δ {delta:+.2f} €)"

            out_rows.append(
                (
                    oid,
                    sh_sid,
                    sh_lbl,
                    pay_id_disp,
                    init_disp,
                    pay_date_disp or "—",
                    round(pay_amt, 2) if pay_amt is not None else "—",
                    tot_ord,
                    fee_disp,
                    atteso_disp,
                    delta_disp,
                    congr,
                    nlines_disp,
                )
            )
        return list(headers), out_rows, has_next
    finally:
        conn.close()


def _fetch_shopify_payments_browse(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    from_date: str | None,
    to_date: str | None,
    omit_columns: frozenset[str] | None = None,
) -> tuple[list[str], list[tuple], bool]:
    conn = sqlite3.connect(db_path)
    try:
        ensure_shopify_payments_table(conn)
        conn.commit()
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_payments'"
        )
        if cur.fetchone() is None:
            return [], [], False
        where: list[str] = []
        params: list[object] = []
        if from_date and from_date.strip():
            where.append(f"p.{quote_ident('recon_payout_date')} >= ?")
            params.append(from_date.strip()[:10])
        if to_date and to_date.strip():
            where.append(f"p.{quote_ident('recon_payout_date')} <= ?")
            params.append(to_date.strip()[:10])
        wsql = ("WHERE " + " AND ".join(where)) if where else ""
        cur = conn.execute(
            f"""
            SELECT
              p.*,
              (
                SELECT GROUP_CONCAT(DISTINCT t.order_name)
                FROM {quote_ident('shopify_payout_transactions')} t
                WHERE t.shopify_payout_id = p.shopify_payout_id
                  AND t.order_name IS NOT NULL
                  AND TRIM(t.order_name) != ''
              ) AS order_names
            FROM {quote_ident('shopify_payments')} p
            {wsql}
            ORDER BY (p.{quote_ident('recon_payout_date')} IS NULL),
              p.{quote_ident('recon_payout_date')} DESC,
              p.{quote_ident('shopify_payout_id')} DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit + 1, offset],
        )
        rows_raw = cur.fetchall()
        has_next = len(rows_raw) > limit
        rows_raw = rows_raw[:limit]
        cols = [d[0] for d in cur.description] if cur.description else []
        if omit_columns:
            keep = [i for i, c in enumerate(cols) if c not in omit_columns]
            cols = [cols[i] for i in keep]
            rows = [tuple(row[i] for i in keep) for row in rows_raw]
        else:
            rows = [tuple(row) for row in rows_raw]
        date_indexes = {i for i, c in enumerate(cols) if c in SHOPIFY_UI_DATE_KEYS}
        if date_indexes:
            rows = [
                tuple(_format_iso_date_to_it(cell) if i in date_indexes else cell for i, cell in enumerate(row))
                for row in rows
            ]
    finally:
        conn.close()
    return cols, rows, has_next


def _fetch_shopify_payout_transactions_browse(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    from_date: str | None,
    to_date: str | None,
    payout_id: str | None,
    order_q: str | None,
    omit_columns: frozenset[str] | None = None,
) -> tuple[list[str], list[tuple], bool]:
    conn = sqlite3.connect(db_path)
    try:
        ensure_shopify_payments_table(conn)
        conn.commit()
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_payout_transactions'"
        )
        if cur.fetchone() is None:
            return [], [], False
        where: list[str] = []
        params: list[object] = []
        if from_date and from_date.strip():
            where.append(f"{quote_ident('transaction_date')} >= ?")
            params.append(from_date.strip()[:10])
        if to_date and to_date.strip():
            where.append(f"{quote_ident('transaction_date')} <= ?")
            params.append(to_date.strip()[:10] + "T23:59:59")
        if payout_id and payout_id.strip():
            where.append(f"{quote_ident('shopify_payout_id')} = ?")
            params.append(payout_id.strip())
        if order_q and order_q.strip():
            q = f"%{order_q.strip()}%"
            where.append(
                f"({quote_ident('order_name')} LIKE ? OR "
                f"{quote_ident('shopify_order_id')} LIKE ? OR "
                f"{quote_ident('source_order_transaction_id')} LIKE ?)"
            )
            params.extend([q, q, q])
        wsql = ("WHERE " + " AND ".join(where)) if where else ""
        cur = conn.execute(
            f"""
            SELECT * FROM {quote_ident('shopify_payout_transactions')}
            {wsql}
            ORDER BY ({quote_ident('transaction_date')} IS NULL),
              {quote_ident('transaction_date')} DESC,
              {quote_ident('balance_transaction_id')} DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit + 1, offset],
        )
        rows_raw = cur.fetchall()
        has_next = len(rows_raw) > limit
        rows_raw = rows_raw[:limit]
        cols = [d[0] for d in cur.description] if cur.description else []
        preferred = [
            "order_name",
            "source_order_transaction_id",
            "shopify_order_id",
            "shopify_payout_id",
            "transaction_type",
            "net_amount",
            "amount",
            "fee_amount",
            "transaction_date",
            "currency",
            "source_type",
            "source_id",
            "adjustment_reason",
            "balance_transaction_id",
            "export_source",
        ]
        ordered = [c for c in preferred if c in cols] + [c for c in cols if c not in preferred]
        if ordered and ordered != cols:
            idx_map = [cols.index(c) for c in ordered]
            cols = ordered
            rows_raw = [tuple(row[i] for i in idx_map) for row in rows_raw]
        if omit_columns:
            keep = [i for i, c in enumerate(cols) if c not in omit_columns]
            cols = [cols[i] for i in keep]
            rows = [tuple(row[i] for i in keep) for row in rows_raw]
        else:
            rows = [tuple(row) for row in rows_raw]
        date_indexes = {i for i, c in enumerate(cols) if c in SHOPIFY_UI_DATE_KEYS}
        if date_indexes:
            rows = [
                tuple(_format_iso_date_to_it(cell) if i in date_indexes else cell for i, cell in enumerate(row))
                for row in rows
            ]
    finally:
        conn.close()
    return cols, rows, has_next


def _fetch_bank_transactions_page(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    query: str = "",
    bank_id: int | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
) -> tuple[list[str], list[tuple]]:
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        where_parts: list[str] = []
        params: list[object] = []
        if bank_id is not None:
            where_parts.append("id = ?")
            params.append(bank_id)
        else:
            if from_date and from_date.strip():
                where_parts.append("substr(booking_date, 1, 10) >= ?")
                params.append(from_date.strip()[:10])
            if to_date and to_date.strip():
                where_parts.append("substr(booking_date, 1, 10) <= ?")
                params.append(to_date.strip()[:10])
        if query and bank_id is None:
            q = f"%{query}%"
            where_parts.append(
                """(
              booking_date LIKE ? OR
              value_date LIKE ? OR
              COALESCE(statement_period, '') LIKE ? OR
              COALESCE(description, '') LIKE ? OR
              COALESCE(reconcile_ref, '') LIKE ? OR
              COALESCE(reg_iva, '') LIKE ? OR
              COALESCE(shopify_order_labels, '') LIKE ? OR
              COALESCE(tiktok_payment_ids, '') LIKE ? OR
              COALESCE(shopify_payout_ids, '') LIKE ? OR
              CAST(COALESCE(tiktok_fee_amount, '') AS TEXT) LIKE ? OR
              CAST(COALESCE(debit, '') AS TEXT) LIKE ? OR
              CAST(COALESCE(credit, '') AS TEXT) LIKE ?
            )"""
            )
            params.extend([q] * 12)
        where = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
        cur = conn.execute(
            f"""
            WITH ordered AS (
              SELECT
                ROW_NUMBER() OVER (
                  ORDER BY substr(booking_date, 1, 10) ASC, id ASC
                ) AS progressivo,
                id,
                booking_date,
                value_date,
                statement_period,
                description,
                debit,
                credit,
                shopify_order_labels,
                tiktok_payment_ids,
                shopify_payout_ids,
                tiktok_fee_amount,
                COALESCE(reconcile_ref, '') AS reconcile_ref,
                COALESCE(reg_iva, '') AS reg_iva,
                COALESCE(order_label, '') AS order_label
              FROM bank_transactions
              {where}
            )
            SELECT
              progressivo,
              id,
              booking_date,
              value_date,
              statement_period,
              description,
              debit,
              credit,
              shopify_order_labels,
              tiktok_payment_ids,
              shopify_payout_ids,
              tiktok_fee_amount,
              reconcile_ref,
              reg_iva,
              order_label
            FROM ordered
            ORDER BY substr(booking_date, 1, 10) ASC, id ASC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        )
        rows = cur.fetchall()
        cols = [d[0] for d in cur.description] if cur.description else []
    finally:
        conn.close()
        return cols, rows


def _fetch_paypal_transactions_page(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    query: str = "",
    from_date: str | None = None,
    to_date: str | None = None,
) -> tuple[list[str], list[tuple]]:
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        where_parts: list[str] = []
        params: list[object] = []
        if from_date and from_date.strip():
            where_parts.append("substr(booking_date, 1, 10) >= ?")
            params.append(from_date.strip()[:10])
        if to_date and to_date.strip():
            where_parts.append("substr(booking_date, 1, 10) <= ?")
            params.append(to_date.strip()[:10])
        if query:
            q = f"%{query}%"
            where_parts.append(
                """(
              booking_date LIKE ? OR
              value_date LIKE ? OR
              COALESCE(description, '') LIKE ? OR
              COALESCE(reconcile_ref, '') LIKE ? OR
              COALESCE(reg_iva, '') LIKE ? OR
              COALESCE(shopify_order_labels, '') LIKE ? OR
              COALESCE(invoice_id, '') LIKE ? OR
              COALESCE(paypal_transaction_id, '') LIKE ? OR
              COALESCE(transaction_event_code, '') LIKE ? OR
              CAST(COALESCE(debit, '') AS TEXT) LIKE ? OR
              CAST(COALESCE(credit, '') AS TEXT) LIKE ?
            )"""
            )
            params.extend([q] * 11)
        where = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
        cur = conn.execute(
            f"""
            WITH ordered AS (
              SELECT
                ROW_NUMBER() OVER (
                  ORDER BY booking_date ASC, id ASC
                ) AS progressivo,
                id,
                booking_date,
                value_date,
                description,
                debit,
                credit,
                fee_amount,
                transaction_event_code,
                invoice_id,
                paypal_transaction_id,
                is_payout_transfer,
                shopify_order_labels,
                COALESCE(reconcile_ref, '') AS reconcile_ref,
                COALESCE(reg_iva, '') AS reg_iva
              FROM paypal_transactions
              {where}
            )
            SELECT * FROM ordered
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        )
        rows = cur.fetchall()
        cols = [d[0] for d in cur.description] if cur.description else []
    finally:
        conn.close()
        return cols, rows


def _fetch_credit_card_transactions_page(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    query: str = "",
    from_date: str | None = None,
    to_date: str | None = None,
) -> tuple[list[str], list[tuple]]:
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        where_parts: list[str] = []
        params: list[object] = []
        fd = normalize_browse_date(from_date)
        td = normalize_browse_date(to_date)
        if fd:
            where_parts.append("substr(operation_date, 1, 10) >= ?")
            params.append(fd)
        if td:
            where_parts.append("substr(operation_date, 1, 10) <= ?")
            params.append(td)
        if query:
            q = f"%{query}%"
            where_parts.append(
                """(
              operation_date LIKE ? OR
              booking_date LIKE ? OR
              card_reference LIKE ? OR
              COALESCE(description, '') LIKE ? OR
              COALESCE(reconcile_ref, '') LIKE ? OR
              COALESCE(reg_iva, '') LIKE ? OR
              COALESCE(currency_original, '') LIKE ? OR
              CAST(amount_eur AS TEXT) LIKE ? OR
              CAST(COALESCE(debit, '') AS TEXT) LIKE ? OR
              CAST(COALESCE(credit, '') AS TEXT) LIKE ?
            )"""
            )
            params.extend([q] * 10)
        where = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
        cur = conn.execute(
            f"""
            WITH ordered AS (
              SELECT
                ROW_NUMBER() OVER (
                  ORDER BY COALESCE(booking_date, operation_date) ASC, id ASC
                ) AS progressivo,
                id,
                operation_date,
                booking_date,
                card_reference,
                description,
                amount_eur,
                debit,
                credit,
                currency_original,
                amount_original,
                COALESCE(reg_iva, '') AS reg_iva,
                COALESCE(reconcile_ref, '') AS reconcile_ref
              FROM credit_card_transactions
              {where}
            )
            SELECT * FROM ordered
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        )
        rows = cur.fetchall()
        cols = [d[0] for d in cur.description] if cur.description else []
    finally:
        conn.close()
    return cols, rows


def _fetch_klarna_settlements_page(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    query: str = "",
    from_date: str | None = None,
    to_date: str | None = None,
) -> tuple[list[str], list[tuple]]:
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        where_parts: list[str] = []
        params: list[object] = []
        if from_date and from_date.strip():
            where_parts.append("substr(ks.payout_date, 1, 10) >= ?")
            params.append(from_date.strip()[:10])
        if to_date and to_date.strip():
            where_parts.append("substr(ks.payout_date, 1, 10) <= ?")
            params.append(to_date.strip()[:10])
        if query:
            q = f"%{query}%"
            where_parts.append(
                """(
              ks.payment_reference LIKE ? OR
              COALESCE(ks.merchant_id, '') LIKE ? OR
              COALESCE(ks.reconcile_ref, '') LIKE ? OR
              COALESCE(ks.shopify_order_labels, '') LIKE ? OR
              CAST(ks.total_settlement_amount AS TEXT) LIKE ?
            )"""
            )
            params.extend([q] * 5)
        where = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
        cur = conn.execute(
            f"""
            SELECT
              ks.id,
              ks.payment_reference,
              ks.payout_date,
              ks.merchant_id,
              ks.total_sale_amount,
              ks.total_fee_amount,
              ks.total_settlement_amount,
              ks.bank_transaction_id,
              bt.booking_date AS bank_booking_date,
              bt.credit AS bank_credit,
              ks.reconcile_ref,
              ks.shopify_order_labels,
              (SELECT COUNT(*) FROM klarna_orders ko WHERE ko.settlement_id = ks.id) AS n_orders,
              (SELECT COUNT(*) FROM klarna_orders ko
               WHERE ko.settlement_id = ks.id AND ko.shopify_order_id IS NOT NULL) AS n_shopify_linked,
              (SELECT COUNT(*) FROM klarna_orders ko
               WHERE ko.settlement_id = ks.id
                 AND ko.shopify_order_id IS NULL
                 AND ko.shopify_candidate_id IS NOT NULL
                 AND COALESCE(ko.shopify_match_status, '') IN ('suggested', 'ambiguous_suggested')
              ) AS n_shopify_suggested
            FROM klarna_settlements ks
            LEFT JOIN bank_transactions bt ON bt.id = ks.bank_transaction_id
            {where}
            ORDER BY ks.payout_date DESC, ks.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        )
        rows = cur.fetchall()
        cols = [
            "id",
            "payment_reference",
            "payout_date",
            "merchant_id",
            "total_sale_amount",
            "total_fee_amount",
            "total_settlement_amount",
            "bank_transaction_id",
            "bank_booking_date",
            "bank_credit",
            "reconcile_ref",
            "shopify_order_labels",
            "n_orders",
            "n_shopify_linked",
            "n_shopify_suggested",
        ]
        return cols, rows
    finally:
        conn.close()


def _fetch_klarna_orders_page(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    query: str = "",
    filter_suggested: bool = False,
) -> tuple[list[str], list[tuple]]:
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        where_parts: list[str] = []
        params: list[object] = []
        if filter_suggested:
            where_parts.append(
                "ko.shopify_order_id IS NULL AND ko.shopify_candidate_id IS NOT NULL "
                "AND COALESCE(ko.shopify_match_status, '') IN ('suggested', 'ambiguous_suggested')"
            )
        if query:
            q = f"%{query}%"
            where_parts.append(
                """(
              ko.klarna_order_id LIKE ? OR
              COALESCE(ko.shopify_order_name, '') LIKE ? OR
              COALESCE(ko.short_order_id, '') LIKE ? OR
              CAST(ko.sale_amount AS TEXT) LIKE ?
            )"""
            )
            params.extend([q] * 4)
        where = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
        cur = conn.execute(
            f"""
            SELECT
              ko.id,
              ks.payment_reference,
              ks.payout_date,
              ko.shopify_order_name,
              ko.short_order_id,
              ko.sale_amount,
              ko.fee_amount,
              ko.net_amount,
              substr(COALESCE(ko.sale_date, ko.capture_date), 1, 10) AS sale_day,
              ko.shopify_order_id,
              ko.shopify_candidate_id,
              ko.shopify_match_status,
              so_c.order_name AS cand_order_name,
              so_c.total_sales AS cand_total_sales,
              substr(COALESCE(so_c.paid_at, so_c.order_date, so_c.order_created_at), 1, 10) AS cand_day,
              so_l.order_name AS linked_order_name
            FROM klarna_orders ko
            JOIN klarna_settlements ks ON ks.id = ko.settlement_id
            LEFT JOIN shopify_orders so_c ON so_c.shopify_order_id = ko.shopify_candidate_id
            LEFT JOIN shopify_orders so_l ON so_l.shopify_order_id = ko.shopify_order_id
            {where}
            ORDER BY ks.payout_date DESC, ko.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        )
        cols = [
            "id",
            "payment_reference",
            "payout_date",
            "shopify_order_name",
            "short_order_id",
            "sale_amount",
            "fee_amount",
            "net_amount",
            "sale_day",
            "shopify_order_id",
            "shopify_candidate_id",
            "shopify_match_status",
            "cand_order_name",
            "cand_total_sales",
            "cand_day",
            "linked_order_name",
        ]
        return cols, cur.fetchall()
    finally:
        conn.close()


def _fetch_shopify_orders_browse(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    from_date: str | None,
    to_date: str | None,
    order_search: str | None,
    total_min: float | None,
    total_max: float | None,
    omit_columns: frozenset[str],
) -> tuple[list[str], list[tuple[object, object, object, tuple]], bool]:
    """
    Colonne: Dettaglio (link), Data ordine, poi il resto della tabella.
    Ogni riga: (shopify_order_id, etichetta link, data_it o —, tuple altre celle).
    """
    conn = sqlite3.connect(db_path)
    try:
        ensure_shopify_table(conn)
        conn.commit()
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'",
        )
        if cur.fetchone() is None:
            return ["Ordine", "Data"], [], False
        cols_all = [r[1] for r in conn.execute("PRAGMA table_info(shopify_orders)").fetchall()]
        col_idx = {c: i for i, c in enumerate(cols_all)}
        rest = [
            c
            for c in cols_all
            if c not in omit_columns
            and c not in ("order_date", "order_created_at")
            and c not in SHOPIFY_BROWSE_HIDE_COLS
        ]
        priority = (
            "payment_method",
            "paid_at",
            "total_sales",
            "subtotal",
            "shipping_amount",
            "taxes",
            "discount_code",
            "discount_amount",
            "shipping_method",
            "financial_status",
            "fulfillment_status",
            "currency",
        )
        rest_set = set(rest)
        pref = [c for c in priority if c in rest_set]
        pref.extend([c for c in rest if c not in pref])
        rest = pref
        select_list = ", ".join(quote_ident(c) for c in cols_all)
        where_parts: list[str] = ["1 = 1"]
        params: list[object] = []
        if from_date and from_date.strip() and "order_date" in col_idx:
            where_parts.append(f"{quote_ident('order_date')} >= ?")
            params.append(from_date.strip()[:10])
        if to_date and to_date.strip() and "order_date" in col_idx:
            where_parts.append(f"{quote_ident('order_date')} <= ?")
            params.append(to_date.strip()[:10])
        if order_search and order_search.strip():
            qpat = _normalize_order_search_pattern(order_search)
            search_specs: list[tuple[str, bool]] = [
                ("shopify_order_id", True),
                ("order_label", False),
                ("order_name", False),
                ("tiktok_order_id", False),
                ("tags_concat", False),
                ("customer_email", False),
                ("note", False),
            ]
            or_sql: list[str] = []
            for col_name, as_cast_int in search_specs:
                if col_name not in col_idx:
                    continue
                qc = quote_ident(col_name)
                if as_cast_int:
                    or_sql.append(
                        "REPLACE(REPLACE(CAST(" + qc + " AS TEXT), char(9), ''), ' ', '') LIKE ?"
                    )
                else:
                    or_sql.append(
                        "REPLACE(REPLACE(COALESCE(" + qc + ", ''), char(9), ''), ' ', '') LIKE ?"
                    )
                params.append(qpat)
            compact = re.sub(r"[\s\t]+", "", order_search.strip())
            if compact.isdigit():
                if "tiktok_order_id" in col_idx:
                    qc = quote_ident("tiktok_order_id")
                    or_sql.append(
                        f"TRIM(REPLACE(REPLACE(COALESCE({qc}, ''), char(9), ''), ' ', '')) = ?"
                    )
                    params.append(compact)
                if "shopify_order_id" in col_idx and len(compact) <= 12:
                    try:
                        sid = int(compact)
                        or_sql.append(f"{quote_ident('shopify_order_id')} = ?")
                        params.append(sid)
                    except ValueError:
                        pass
            if or_sql:
                where_parts.append("(" + " OR ".join(or_sql) + ")")
        if total_min is not None and "total_sales" in col_idx:
            where_parts.append(
                f"({quote_ident('total_sales')} IS NOT NULL AND "
                f"{quote_ident('total_sales')} >= ?)"
            )
            params.append(total_min)
        if total_max is not None and "total_sales" in col_idx:
            where_parts.append(
                f"({quote_ident('total_sales')} IS NOT NULL AND "
                f"{quote_ident('total_sales')} <= ?)"
            )
            params.append(total_max)
        if "order_date" in col_idx:
            order_clause = (
                f"ORDER BY ({quote_ident('order_date')} IS NULL), "
                f"{quote_ident('order_date')} DESC, {quote_ident('shopify_order_id')} DESC"
            )
        else:
            order_clause = f"ORDER BY {quote_ident('shopify_order_id')} DESC"
        where_sql = " AND ".join(where_parts)
        sql = (
            f"SELECT {select_list} FROM {quote_ident('shopify_orders')} "
            f"WHERE {where_sql} {order_clause} LIMIT ? OFFSET ?"
        )
        params.extend([limit + 1, offset])
        cur = conn.execute(sql, params)
        raw_rows = cur.fetchall()
        has_next = len(raw_rows) > limit
        raw_rows = raw_rows[:limit]

        def label_for(r: tuple) -> object:
            for k in ("order_label", "order_name"):
                if k in col_idx:
                    v = r[col_idx[k]]
                    if v is not None and str(v).strip():
                        return v
            return r[col_idx["shopify_order_id"]]

        out: list[tuple[object, object, object, tuple]] = []
        for r in raw_rows:
            oid = r[col_idx["shopify_order_id"]]
            label = label_for(r)
            d_disp = ""
            if "order_date" in col_idx and r[col_idx["order_date"]] is not None:
                raw_d = _browse_datetime_cell_to_it(r[col_idx["order_date"]])
                d_disp = str(raw_d) if raw_d is not None else ""
            if not d_disp and "order_created_at" in col_idx and r[col_idx["order_created_at"]]:
                raw_d = _browse_datetime_cell_to_it(r[col_idx["order_created_at"]])
                d_disp = str(raw_d) if raw_d is not None else ""
            rest_vals_list: list[object] = []
            for c in rest:
                val = r[col_idx[c]]
                if c in SHOPIFY_UI_DATE_KEYS:
                    val = _browse_datetime_cell_to_it(val)
                elif c == "total_sales" and val is not None:
                    try:
                        val = round(float(val), 2)
                    except (TypeError, ValueError):
                        pass
                rest_vals_list.append(val)
            rest_vals = tuple(rest_vals_list)
            out.append((oid, label, d_disp if d_disp else "—", rest_vals))
        header_rest = [shopify_browse_col_label(c) for c in rest]
        header = ["Ordine", "Data"] + header_rest
        return header, out, has_next
    finally:
        conn.close()


def _fetch_shopify_line_items_browse(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    order_search: str | None,
    omit_columns: frozenset[str],
    from_date: str | None = None,
    to_date: str | None = None,
) -> tuple[list[str], list[tuple], bool]:
    """
    Righe articolo: ricerca su campi riga e sull'ordine padre (ID Shopify, TikTok da tag, nome, email).
    """
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_order_line_items'",
        )
        if cur.fetchone() is None:
            return [], [], False
        cols_all = [r[1] for r in conn.execute("PRAGMA table_info(shopify_order_line_items)").fetchall()]
        col_idx = {c: i for i, c in enumerate(cols_all)}
        join_col = quote_ident("shopify_order_id")
        select_list = ", ".join(f"li.{quote_ident(c)}" for c in cols_all)
        from_sql = f"{quote_ident('shopify_order_line_items')} AS li"
        where_parts: list[str] = ["1 = 1"]
        params: list[object] = []
        if order_search and order_search.strip():
            qpat = _normalize_order_search_pattern(order_search)
            or_blocks: list[str] = []
            for k in ("shopify_order_id", "lineitem_sku", "lineitem_name", "vendor"):
                if k not in col_idx:
                    continue
                qk = quote_ident(k)
                if k == "shopify_order_id":
                    or_blocks.append(
                        "REPLACE(REPLACE(CAST(li." + qk + " AS TEXT), char(9), ''), ' ', '') LIKE ?"
                    )
                else:
                    or_blocks.append(
                        "REPLACE(REPLACE(COALESCE(li." + qk + ", ''), char(9), ''), ' ', '') LIKE ?"
                    )
                params.append(qpat)
            compact_li = re.sub(r"[\s\t]+", "", order_search.strip())
            if compact_li.isdigit():
                if "shopify_order_id" in col_idx:
                    qk = quote_ident("shopify_order_id")
                    or_blocks.append(
                        f"TRIM(REPLACE(REPLACE(CAST(li.{qk} AS TEXT), char(9), ''), ' ', '')) = ?"
                    )
                    params.append(compact_li)
            cur_o = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'",
            )
            if cur_o.fetchone():
                ocols = {r[1] for r in conn.execute("PRAGMA table_info(shopify_orders)").fetchall()}
                exists_parts: list[str] = []
                for col_name, as_cast in (
                    ("shopify_order_id", True),
                    ("order_name", False),
                    ("order_label", False),
                    ("tiktok_order_id", False),
                    ("tags_concat", False),
                    ("customer_email", False),
                ):
                    if col_name not in ocols:
                        continue
                    oc = quote_ident(col_name)
                    if as_cast:
                        exists_parts.append(
                            "REPLACE(REPLACE(CAST(o." + oc + " AS TEXT), char(9), ''), ' ', '') LIKE ?"
                        )
                    else:
                        exists_parts.append(
                            "REPLACE(REPLACE(COALESCE(o." + oc + ", ''), char(9), ''), ' ', '') LIKE ?"
                        )
                    params.append(qpat)
                if compact_li.isdigit() and "tiktok_order_id" in ocols:
                    oc = quote_ident("tiktok_order_id")
                    exists_parts.append(
                        f"TRIM(REPLACE(REPLACE(COALESCE(o.{oc}, ''), char(9), ''), ' ', '')) = ?"
                    )
                    params.append(compact_li)
                if exists_parts:
                    or_blocks.append(
                        "EXISTS (SELECT 1 FROM "
                        f"{quote_ident('shopify_orders')} AS o WHERE "
                        f"o.{join_col} = li.{join_col} AND ("
                        + " OR ".join(exists_parts)
                        + "))"
                    )
            if or_blocks:
                where_parts.append("(" + " OR ".join(or_blocks) + ")")
        if from_date and from_date.strip() or to_date and to_date.strip():
            cur_o = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'",
            )
            if cur_o.fetchone():
                date_expr = (
                    "COALESCE(NULLIF(TRIM(o.paid_at), ''), NULLIF(TRIM(o.order_date), ''), "
                    "NULLIF(TRIM(o.order_created_at), ''))"
                )
                o_parts: list[str] = []
                if from_date and from_date.strip():
                    o_parts.append(f"substr({date_expr}, 1, 10) >= ?")
                    params.append(from_date.strip()[:10])
                if to_date and to_date.strip():
                    o_parts.append(f"substr({date_expr}, 1, 10) <= ?")
                    params.append(to_date.strip()[:10])
                if o_parts:
                    where_parts.append(
                        "EXISTS (SELECT 1 FROM "
                        f"{quote_ident('shopify_orders')} AS o WHERE "
                        f"o.{join_col} = li.{join_col} AND "
                        + " AND ".join(o_parts)
                        + ")"
                    )
        if "line_index" in col_idx:
            order_clause = f"ORDER BY li.{join_col} DESC, li.{quote_ident('line_index')} ASC"
        else:
            order_clause = f"ORDER BY li.{join_col} DESC"
        where_sql = " AND ".join(where_parts)
        sql = f"SELECT {select_list} FROM {from_sql} WHERE {where_sql} {order_clause} LIMIT ? OFFSET ?"
        params.extend([limit + 1, offset])
        cur = conn.execute(sql, params)
        raw_rows = cur.fetchall()
        has_next = len(raw_rows) > limit
        raw_rows = raw_rows[:limit]
        keep = [i for i, c in enumerate(cols_all) if c not in omit_columns]
        cols = [cols_all[i] for i in keep]
        dt_j = [j for j, c in enumerate(cols) if _tiktok_column_is_datetimeish(c)]
        rows: list[tuple] = []
        for tup in raw_rows:
            slim = tuple(tup[i] for i in keep)
            if dt_j:
                lst = list(slim)
                for j in dt_j:
                    lst[j] = _browse_datetime_cell_to_it(lst[j])
                slim = tuple(lst)
            rows.append(slim)
        return cols, rows, has_next
    finally:
        conn.close()


def _fetch_reconciliation_detail_browse(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    from_date: str | None,
    to_date: str | None,
) -> tuple[list[str], list[tuple], bool]:
    """Dettaglio riconciliazione filtrato per anno (date TT, banca o ordine Shopify)."""
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='reconciliation_detail'",
        )
        if cur.fetchone() is None:
            return [], [], False
        cur = conn.execute("SELECT * FROM reconciliation_detail LIMIT 0")
        cols_all = [d[0] for d in cur.description] if cur.description else []
        if not cols_all:
            return [], [], False
        select_list = ", ".join(quote_ident(c) for c in cols_all)
        where_parts: list[str] = ["1 = 1"]
        params: list[object] = []
        od = (
            "COALESCE(NULLIF(TRIM(order_date), ''), NULLIF(TRIM(paid_at), ''), "
            "NULLIF(TRIM(order_created_at), ''))"
        )
        if from_date and from_date.strip() and to_date and to_date.strip():
            fd, td = from_date.strip()[:10], to_date.strip()[:10]
            where_parts.append(
                f"""(shopify_order_id IN (
                  SELECT shopify_order_id FROM shopify_orders
                  WHERE substr({od}, 1, 10) >= ? AND substr({od}, 1, 10) <= ?
                ) OR (
                  substr(COALESCE(tiktok_principal_payment_date, ''), 1, 10) >= ?
                  AND substr(COALESCE(tiktok_principal_payment_date, ''), 1, 10) <= ?
                ))"""
            )
            params.extend([fd, td, fd, td])
        where_sql = " AND ".join(where_parts)
        sql = (
            f"SELECT {select_list} FROM {quote_ident('reconciliation_detail')} "
            f"WHERE {where_sql} ORDER BY shopify_order_id DESC LIMIT ? OFFSET ?"
        )
        params.extend([limit + 1, offset])
        raw = conn.execute(sql, params).fetchall()
        has_next = len(raw) > limit
        raw = raw[:limit]
        return cols_all, [tuple(r) for r in raw], has_next
    finally:
        conn.close()


def _fetch_receipts_browse(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    regiva_year: int | None,
) -> tuple[list[str], list[tuple], bool]:
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute("SELECT * FROM receipts LIMIT 0")
        cols_all = [d[0] for d in cur.description] if cur.description else []
        if not cols_all:
            return [], [], False
        keep = [i for i, c in enumerate(cols_all) if c not in BROWSE_OMIT_COLUMNS]
        cols = [cols_all[i] for i in keep]
        select_list = ", ".join(quote_ident(c) for c in cols_all)
        where = "WHERE regiva_year = ?" if regiva_year is not None else ""
        params: list[object] = [regiva_year] if regiva_year is not None else []
        sql = (
            f"SELECT {select_list} FROM receipts {where} "
            f"ORDER BY id DESC LIMIT ? OFFSET ?"
        )
        params.extend([limit + 1, offset])
        raw = conn.execute(sql, params).fetchall()
        has_next = len(raw) > limit
        raw = raw[:limit]
        rows = [tuple(row[i] for i in keep) for row in raw]
        return cols, rows, has_next
    finally:
        conn.close()


RECON_BROWSE_DATE_COLS: frozenset[str] = frozenset(
    {"order_date", "tiktok_principal_payment_date"}
)


def _fetch_reconciliation_orders_browse(
    db_path: Path,
    *,
    limit: int,
    offset: int,
    from_date: str | None,
    to_date: str | None,
    order_year: int | None,
) -> tuple[list[str], list[tuple], bool]:
    """Vista riconciliazione: ordine per data ordine decrescente; filtri anno e intervallo date."""
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='reconciliation_orders'",
        )
        if not cur.fetchone():
            return [], [], False
        cur = conn.execute("PRAGMA table_info(reconciliation_orders)")
        pragma_rows = cur.fetchall()
        cols_all = [r[1] for r in pragma_rows] if pragma_rows else []
        if not cols_all:
            cur = conn.execute("SELECT * FROM reconciliation_orders LIMIT 0")
            cols_all = [d[0] for d in cur.description] if cur.description else []
        if not cols_all:
            return [], [], False
        col_idx = {c: i for i, c in enumerate(cols_all)}
        select_list = ", ".join(quote_ident(c) for c in cols_all)
        where_parts: list[str] = ["1 = 1"]
        params: list[object] = []
        od = "order_date"
        if od in col_idx:
            if order_year is not None:
                where_parts.append(
                    f"({quote_ident(od)} >= ? AND {quote_ident(od)} <= ?)"
                )
                params.extend([f"{order_year:04d}-01-01", f"{order_year:04d}-12-31"])
            if from_date and from_date.strip():
                where_parts.append(f"{quote_ident(od)} >= ?")
                params.append(from_date.strip()[:10])
            if to_date and to_date.strip():
                where_parts.append(f"{quote_ident(od)} <= ?")
                params.append(to_date.strip()[:10])
        if od in col_idx:
            order_clause = (
                f"ORDER BY (CASE WHEN {quote_ident(od)} IS NULL OR "
                f"TRIM(CAST({quote_ident(od)} AS TEXT)) = '' THEN 1 ELSE 0 END), "
                f"{quote_ident(od)} DESC, {quote_ident('shopify_order_id')} DESC"
            )
        else:
            order_clause = f"ORDER BY {quote_ident('shopify_order_id')} DESC"
        where_sql = " AND ".join(where_parts)
        sql = (
            f"SELECT {select_list} FROM {quote_ident('reconciliation_orders')} "
            f"WHERE {where_sql} {order_clause} LIMIT ? OFFSET ?"
        )
        params.extend([limit + 1, offset])
        cur = conn.execute(sql, params)
        raw_rows = cur.fetchall()
        has_next = len(raw_rows) > limit
        raw_rows = raw_rows[:limit]

        headers = [recon_browse_col_label(c) for c in cols_all]
        out_rows: list[tuple] = []
        for r in raw_rows:
            cells: list[object] = []
            for i, c in enumerate(cols_all):
                val = r[i]
                if c in RECON_BROWSE_DATE_COLS:
                    val = _shopify_date_only_display(val)
                elif c in ("shopify_total_sales", "tiktok_principal_payment_amount") and val is not None:
                    try:
                        val = round(float(val), 2)
                    except (TypeError, ValueError):
                        pass
                cells.append(val)
            out_rows.append(tuple(cells))
        return headers, out_rows, has_next
    finally:
        conn.close()


def _fetch_bank_transactions_print(
    db_path: Path,
    *,
    query: str,
    from_date: str | None = None,
    to_date: str | None = None,
) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        ensure_extended_schema(conn)
        clauses: list[str] = []
        params: list[object] = []
        if from_date and from_date.strip():
            clauses.append("substr(booking_date, 1, 10) >= ?")
            params.append(from_date.strip()[:10])
        if to_date and to_date.strip():
            clauses.append("substr(booking_date, 1, 10) <= ?")
            params.append(to_date.strip()[:10])
        if query:
            q = f"%{query}%"
            clauses.append("""
            (
              booking_date LIKE ? OR
              value_date LIKE ? OR
              COALESCE(statement_period, '') LIKE ? OR
              COALESCE(description, '') LIKE ? OR
              COALESCE(reconcile_ref, '') LIKE ? OR
              COALESCE(reg_iva, '') LIKE ? OR
              COALESCE(shopify_order_labels, '') LIKE ? OR
              COALESCE(tiktok_payment_ids, '') LIKE ? OR
              CAST(COALESCE(tiktok_fee_amount, '') AS TEXT) LIKE ? OR
              CAST(COALESCE(debit, '') AS TEXT) LIKE ? OR
              CAST(COALESCE(credit, '') AS TEXT) LIKE ?
            )
            """)
            params.extend([q] * 10)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        cur = conn.execute(
            f"""
            SELECT
              ROW_NUMBER() OVER (
                ORDER BY substr(booking_date, 1, 10) ASC, id ASC
              ) AS progressivo,
              id,
              booking_date,
              value_date,
              statement_period,
              description,
              debit,
              credit,
              shopify_order_labels,
              tiktok_payment_ids,
              shopify_payout_ids,
              tiktok_fee_amount,
              COALESCE(reconcile_ref, '') AS reconcile_ref,
              COALESCE(reg_iva, '') AS reg_iva,
              COALESCE(order_label, '') AS order_label
            FROM bank_transactions
            {where}
            ORDER BY substr(booking_date, 1, 10) ASC, id ASC
            """,
            params,
        )
        return cur.fetchall()
    finally:
        conn.close()


def _bank_canonical_redirect(
    request: Request,
    *,
    page: int,
    page_size: int,
    query: str,
    bank_id: int | None = None,
) -> RedirectResponse | None:
    """Rimuove date stale in URL senza apply_filter (es. luglio da vecchio link)."""
    raw_from = (request.query_params.get("from_date") or "").strip()
    raw_to = (request.query_params.get("to_date") or "").strip()
    if not raw_from and not raw_to:
        return None
    if (request.query_params.get(BANK_APPLY_FILTER_QS) or "").strip() == "1":
        return None
    bank_from, bank_to, _ = bank_browse_dates(request, section="bank")
    if raw_from == bank_from and raw_to == bank_to:
        return None
    qs: dict[str, str] = {
        "page": str(page),
        "page_size": str(page_size),
        "q": query,
    }
    if bank_id is not None:
        qs["bank_id"] = str(bank_id)
    return RedirectResponse(
        "/browse/bank_transactions?" + urlencode(append_work_year_query(qs, request)),
        status_code=302,
    )


def _resolve_bank_id_from_numeric_query(db_path: Path, query: str) -> int | None:
    """Vecchi link `?q=466`: solo se è l'id esatto di un movimento (non ricerca testuale)."""
    q = query.strip()
    if not q.isdigit():
        return None
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT id FROM bank_transactions WHERE id = ? LIMIT 1",
            (int(q),),
        ).fetchone()
        return int(row[0]) if row else None
    finally:
        conn.close()


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    db = _db_path()
    counts: dict[str, int] = {}
    summary = None
    work_year = get_work_year_from_request(request)
    counts_year_note = ""
    if db.exists():
        try:
            if work_year is not None:
                counts = table_counts_for_year(db, work_year)
                if not counts:
                    counts = table_counts(db)
                counts_year_note = f"Conteggi limitati all'anno {work_year} (cookie anno di lavoro)."
            else:
                counts = table_counts(db)
        except Exception:
            _log.exception("table_counts failed for %s", db)
            counts = {}
        try:
            summary = reconciliation_summary(db)
        except Exception:
            _log.exception("reconciliation_summary failed for %s", db)
            summary = None
    err_q = request.query_params.get("err")
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "db_path": str(db.resolve()) if db.exists() else str(db),
            "db_exists": db.exists(),
            "counts": counts,
            "counts_year_note": counts_year_note,
            "summary": summary,
            "flash_err": unquote(err_q) if err_q else None,
            "flash_bm": unquote(request.query_params.get("bm") or ""),
            "flash_bme": unquote(request.query_params.get("bme") or ""),
            "flash_ssync": unquote(request.query_params.get("ssync") or ""),
            "flash_ssync_err": unquote(request.query_params.get("ssync_err") or ""),
            "flash_spsync": unquote(request.query_params.get("spsync") or ""),
            "flash_spsync_err": unquote(request.query_params.get("spsync_err") or ""),
            "flash_ppsync": unquote(request.query_params.get("ppsync") or ""),
            "flash_ppsync_err": unquote(request.query_params.get("ppsync_err") or ""),
            "flash_pm": unquote(request.query_params.get("pm") or ""),
            "flash_pme": unquote(request.query_params.get("pme") or ""),
            "flash_ok": request.query_params.get("ok"),
            "flash_si": request.query_params.get("si"),
            "flash_ss": request.query_params.get("ss"),
            "flash_oi": request.query_params.get("oi"),
            "flash_os": request.query_params.get("os"),
            "flash_pi": request.query_params.get("pi"),
            "flash_ps": request.query_params.get("ps"),
            "flash_sli": request.query_params.get("sli"),
            "flash_sls": request.query_params.get("sls"),
            "flash_ttp": request.query_params.get("ttp"),
            "flash_kim": unquote(request.query_params.get("kim") or ""),
            "flash_km": unquote(request.query_params.get("km") or ""),
            "flash_kme": unquote(request.query_params.get("kme") or ""),
            "flash_ccm": unquote(request.query_params.get("ccm") or ""),
            "work_year": work_year,
            "work_year_str": str(work_year) if work_year is not None else "",
            "bookmark_ok": unquote(request.query_params.get("bookmark_ok") or ""),
            "receipt_archive_dir": _default_receipt_archive_dir(),
            "flash_rarch": unquote(request.query_params.get("rarch") or ""),
            "flash_rarch_err": unquote(request.query_params.get("rarch_err") or ""),
            "flash_gb": unquote(request.query_params.get("gbok") or ""),
            "flash_gb_err": unquote(request.query_params.get("gberr") or ""),
        },
    )


def _default_receipt_archive_dir() -> str:
    return (
        os.environ.get("RECEIPT_ARCHIVE_DIR") or r"C:\Users\User\Documents\2025\FAT 2025"
    ).strip()


@app.post("/reconciliation-bookmark/update")
async def reconciliation_bookmark_update(request: Request):
    db = _db_path()
    form = await request.form()
    next_url = str(form.get("next_url") or "/").strip()
    if not next_url.startswith("/"):
        next_url = "/"
    if db.exists():
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            save_bookmark_manual(
                conn,
                work_month=str(form.get("work_month") or ""),
                next_source=str(form.get("next_source") or SOURCE_BANK),
                last_reg_pn=str(form.get("last_reg_pn") or ""),
                note=str(form.get("note") or ""),
            )
            conn.commit()
        finally:
            conn.close()
    sep = "&" if "?" in next_url else "?"
    return RedirectResponse(
        url=f"{next_url}{sep}{urlencode({'bookmark_ok': 'Segnalibro salvato.'})}",
        status_code=303,
    )


@app.post("/set-work-year")
async def set_work_year(
    request: Request,
    year: str = Form(""),
    next_url: str = Form("/"),
):
    """Imposta o rimuove l'anno di lavoro globale (cookie). Non influenza /upload."""
    t = (year or "").strip()
    new_year: int | None = None
    if t:
        try:
            y = int(t)
            if 1990 <= y <= 2100:
                new_year = y
        except ValueError:
            pass
    target = next_url_after_work_year_change(
        _safe_internal_next_url(next_url, default="/"),
        work_year=new_year,
    )
    resp = RedirectResponse(url=target, status_code=303)
    resp.delete_cookie(WORK_YEAR_COOKIE_LEGACY, path="/")
    clear_all_browse_filter_cookies(resp)
    if new_year is None:
        resp.delete_cookie(WORK_YEAR_COOKIE_NAME, path="/")
    else:
        resp.set_cookie(
            WORK_YEAR_COOKIE_NAME,
            str(new_year),
            max_age=WORK_YEAR_COOKIE_MAX_AGE,
            path="/",
            httponly=False,
            samesite="lax",
        )
    return resp


@app.post("/bank/run-match")
async def bank_run_match(next_url: str = Form("/")):
    db = _db_path()
    target = _safe_internal_next_url(next_url, default="/")
    try:
        if not db.exists():
            raise ValueError("Database non trovato. Importa prima Shopify/TikTok e banca.")
        s = run_bank_payment_match(db)
        msg = (
            f"Riconciliazione banca completata: {s.matched} incassi aggiornati "
            f"(TikTok: {s.matched_tt_payment_only}, Shopify payout: {s.matched_shopify_payout}), "
            f"{s.ambiguous} ambigui, {s.skipped_no_tiktok_payment} senza match."
        )
        qs = urlencode({"bm": msg})
    except Exception as e:
        _log.exception("bank_run_match failed for %s", db)
        qs = urlencode({"bme": str(e)})
    sep = "&" if "?" in target else "?"
    return RedirectResponse(url=f"{target}{sep}{qs}", status_code=303)


@app.post("/bank/apply-regiva")
async def bank_apply_regiva(next_url: str = Form("/browse/bank_transactions")):
    """Applica reg IVA da indice ricevute alle righe banca già abbinate."""
    db = _db_path()
    target = _safe_internal_next_url(next_url, default="/browse/bank_transactions")
    try:
        if not db.exists():
            raise ValueError("Database non trovato.")
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            n = backfill_bank_regiva_from_index(conn)
            conn.commit()
        finally:
            conn.close()
        qs = urlencode({"regiva_apply": f"Etichette ordine ripristinate su {n} movimenti."})
    except Exception as e:
        _log.exception("bank_apply_regiva failed")
        qs = urlencode({"regiva_apply_err": str(e)})
    sep = "&" if "?" in target else "?"
    return RedirectResponse(url=f"{target}{sep}{qs}", status_code=303)


@app.post("/shopify/sync-orders")
async def shopify_sync_orders(request: Request, next_url: str = Form("/")):
    """Scarica ordini da Shopify Admin API (nuovi inseriti, duplicati saltati)."""
    db = _db_path()
    target = _safe_internal_next_url(next_url, default="/")
    try:
        if not db.exists():
            db.parent.mkdir(parents=True, exist_ok=True)
        work_year = get_work_year_from_request(request)
        since_year = work_year if work_year is not None else 2026
        since_date = f"{since_year}-01-01"
        store = (os.environ.get("SHOPIFY_STORE") or "").strip() or None
        creds = credentials_from_env()
        s = run_shopify_api_sync(
            db,
            creds,
            since_date=since_date,
            export_source=store,
            data_dir=_data_dir(),
        )
        msg = (
            f"Shopify API (da {since_date}): letti {s.fetched}, "
            f"nuovi ordini {s.orders_inserted}, già presenti {s.orders_skipped}, "
            f"aggiornati {s.orders_enriched} (totali/resi inclusi), "
            f"righe articolo {s.lines_replaced} riscritte."
        )
        if s.receipts_regenerated:
            msg += f" Ricevute rigenerate: {s.receipts_regenerated}."
        if s.receipts_regen_errors:
            msg += f" Errori rigenerazione PDF: {s.receipts_regen_errors}."
        qs = urlencode({"ssync": msg})
    except Exception as e:
        _log.exception("shopify_sync_orders failed for %s", db)
        qs = urlencode({"ssync_err": str(e)})
    sep = "&" if "?" in target else "?"
    return RedirectResponse(url=f"{target}{sep}{qs}", status_code=303)


@app.post("/shopify/sync-payments")
async def shopify_sync_payments(request: Request, next_url: str = Form("/")):
    """Scarica payout Shopify Payments (dedupe per payout id)."""
    db = _db_path()
    target = _safe_internal_next_url(next_url, default="/")
    try:
        if not db.exists():
            db.parent.mkdir(parents=True, exist_ok=True)
        work_year = get_work_year_from_request(request)
        since_year = work_year if work_year is not None else 2026
        since_date = f"{since_year}-01-01"
        store = (os.environ.get("SHOPIFY_STORE") or "").strip() or None
        creds = credentials_from_env()
        s = run_shopify_payments_sync(
            db,
            creds,
            since_date=since_date,
            export_source=store,
        )
        msg = (
            f"Shopify payout (da {since_date}): letti {s.fetched}, "
            f"inseriti {s.inserted}, aggiornati {s.updated}, invariati {s.skipped}; "
            f"righe balance tx {s.lines_fetched} "
            f"(+{s.lines_inserted} nuove, {s.lines_updated} agg., {s.lines_skipped} invar.)."
        )
        qs = urlencode({"spsync": msg})
    except Exception as e:
        _log.exception("shopify_sync_payments failed for %s", db)
        qs = urlencode({"spsync_err": str(e)})
    sep = "&" if "?" in target else "?"
    return RedirectResponse(url=f"{target}{sep}{qs}", status_code=303)


@app.post("/paypal/sync-statement")
async def paypal_sync_statement(request: Request, next_url: str = Form("/")):
    """Scarica movimenti PayPal (estratto conto API)."""
    db = _db_path()
    target = _safe_internal_next_url(next_url, default="/")
    try:
        if not db.exists():
            db.parent.mkdir(parents=True, exist_ok=True)
        form = await request.form()
        since_raw = str(form.get("since_date") or "").strip()
        full_history = str(form.get("full_history") or "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        years_raw = str(form.get("years") or "").strip()
        years: int | None = None
        if full_history:
            years = MAX_HISTORY_YEARS
        elif years_raw.isdigit():
            years = int(years_raw)
        work_year = get_work_year_from_request(request)
        since_date = resolve_since_date(
            since=since_raw[:10] if len(since_raw) >= 10 else None,
            years=years,
            work_year=work_year,
        )
        creds = paypal_credentials_from_env()
        s = run_paypal_statement_sync(db, creds, since_date=since_date)
        msg = (
            f"PayPal estratto (da {since_date}): letti {s.fetched}, "
            f"inseriti {s.inserted}, aggiornati {s.updated}, invariati {s.skipped}."
        )
        qs = urlencode({"ppsync": msg})
    except Exception as e:
        _log.exception("paypal_sync_statement failed for %s", db)
        qs = urlencode({"ppsync_err": str(e)})
    sep = "&" if "?" in target else "?"
    return RedirectResponse(url=f"{target}{sep}{qs}", status_code=303)


@app.post("/paypal/run-match")
async def paypal_run_match(next_url: str = Form("/")):
    db = _db_path()
    target = _safe_internal_next_url(next_url, default="/")
    try:
        if not db.exists():
            raise ValueError("Database non trovato.")
        s = run_paypal_order_match(db)
        msg = (
            f"Riconciliazione PayPal: {s.matched} righe abbinate, "
            f"{s.ambiguous} ambigue, {s.skipped_no_order_same_day_amount} senza ordine; "
            f"ordini pool {s.paypal_orders_pool}, credit {s.paypal_credits_total}."
        )
        qs = urlencode({"pm": msg})
    except Exception as e:
        _log.exception("paypal_run_match failed for %s", db)
        qs = urlencode({"pme": str(e)})
    sep = "&" if "?" in target else "?"
    return RedirectResponse(url=f"{target}{sep}{qs}", status_code=303)


@app.post("/klarna/run-match")
async def klarna_run_match(next_url: str = Form("/browse/klarna_settlements")):
    db = _db_path()
    target = _safe_internal_next_url(next_url, default="/browse/klarna_settlements")
    try:
        if not db.exists():
            raise ValueError("Database non trovato.")
        s = run_klarna_match(db)
        msg = (
            f"Klarna: Shopify collegati {s.shopify_linked}, proposti (da confermare) "
            f"{s.shopify_suggested}, senza match {s.shopify_unlinked}; "
            f"banca {s.bank_matched}/{s.settlements_total} payout, "
            f"{s.bank_unmatched_settlements} senza incasso banca."
        )
        qs = urlencode({"km": msg})
    except Exception as e:
        _log.exception("klarna_run_match failed for %s", db)
        qs = urlencode({"kme": str(e)})
    sep = "&" if "?" in target else "?"
    return RedirectResponse(url=f"{target}{sep}{qs}", status_code=303)


@app.post("/klarna/confirm-order")
async def klarna_confirm_order(
    request: Request,
    klarna_order_id: int = Form(...),
    next_url: str = Form("/browse/klarna_orders?suggested=1"),
):
    db = _db_path()
    target = _safe_internal_next_url(next_url, default="/browse/klarna_orders")
    try:
        if not db.exists() or not confirm_klarna_order_suggestion(db, klarna_order_id):
            raise ValueError("Conferma non riuscita (già collegato o nessun candidato).")
        qs = urlencode({"km": "Ordine Klarna confermato."})
    except Exception as e:
        qs = urlencode({"kme": str(e)})
    sep = "&" if "?" in target else "?"
    return RedirectResponse(url=f"{target}{sep}{qs}", status_code=303)


@app.post("/klarna/link-order")
async def klarna_link_order(
    klarna_order_id: int = Form(...),
    shopify_ref: str = Form(...),
    next_url: str = Form("/browse/klarna_orders"),
):
    db = _db_path()
    target = _safe_internal_next_url(next_url, default="/browse/klarna_orders")
    ref = shopify_ref.strip()
    try:
        if not ref:
            raise ValueError("Indica un ordine Shopify (es. VS-1004 o id numerico).")
        if not db.exists() or not link_klarna_order_manual(db, klarna_order_id, ref):
            raise ValueError(f"Ordine non trovato: {ref!r}")
        qs = urlencode({"km": f"Collegato a {ref}."})
    except Exception as e:
        qs = urlencode({"kme": str(e)})
    sep = "&" if "?" in target else "?"
    return RedirectResponse(url=f"{target}{sep}{qs}", status_code=303)


@app.post("/klarna/reject-order")
async def klarna_reject_order(
    request: Request,
    klarna_order_id: int = Form(...),
    next_url: str = Form("/browse/klarna_orders?suggested=1"),
):
    db = _db_path()
    target = _safe_internal_next_url(next_url, default="/browse/klarna_orders")
    reject_klarna_order_suggestion(db, klarna_order_id)
    qs = urlencode({"km": "Proposta scartata."})
    sep = "&" if "?" in target else "?"
    return RedirectResponse(url=f"{target}{sep}{qs}", status_code=303)


def _receipts_return_url(request: Request, *, page: int, page_size: int) -> str:
    q = request.query_params
    fp: dict[str, str] = {"page": str(page), "page_size": str(page_size)}
    for key in ("order_q", "from_date", "to_date", "only_missing"):
        v = (q.get(key) or "").strip()
        if v:
            fp[key] = v
    return "/receipts?" + urlencode(fp)


@app.get("/receipts", response_class=HTMLResponse)
def receipts_page(
    request: Request,
    page: int = 1,
    page_size: int = 50,
):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    page = max(1, page)
    page_size = min(200, max(10, page_size))
    offset = (page - 1) * page_size
    from_date = (request.query_params.get("from_date") or "").strip() or None
    to_date = (request.query_params.get("to_date") or "").strip() or None
    order_q = (request.query_params.get("order_q") or "").strip() or None
    only_missing = (request.query_params.get("only_missing") or "").strip() in (
        "1",
        "true",
        "yes",
    )
    from_date, to_date = effective_browse_dates(request, from_date, to_date)
    wy = get_work_year_from_request(request)
    rows, has_next, stats = fetch_receipt_order_rows(
        db,
        from_date=from_date,
        to_date=to_date,
        order_search=order_q,
        only_missing=only_missing,
        limit=page_size,
        offset=offset,
    )
    fp: dict[str, str] = {"page_size": str(page_size)}
    if from_date:
        fp["from_date"] = from_date
    if to_date:
        fp["to_date"] = to_date
    if order_q:
        fp["order_q"] = order_q
    if only_missing:
        fp["only_missing"] = "1"
    filter_qs = urlencode(fp)
    return templates.TemplateResponse(
        request,
        "receipts.html",
        {
            "rows": rows,
            "page": page,
            "page_size": page_size,
            "has_prev": page > 1,
            "has_next": has_next,
            "from_date": from_date or "",
            "to_date": to_date or "",
            "order_q": order_q or "",
            "only_missing": only_missing,
            "filter_qs": filter_qs,
            "work_year": wy,
            "stats": stats,
            "receipt_format_from_year": RECEIPT_FORMAT_FROM_YEAR,
            "flash_ok": unquote(request.query_params.get("rok") or ""),
            "flash_err": unquote(request.query_params.get("rerr") or ""),
            "db_path": str(db.resolve()),
        },
    )


@app.post("/receipts/generate-year")
async def receipts_generate_year(request: Request):
    """Genera tutte le ricevute mancanti dell'anno (ordine cronologico dal primo ordine)."""
    db = _db_path()
    data_dir = _data_dir()
    form = await request.form()
    page = max(1, int(str(form.get("page") or "1")))
    page_size = min(200, max(10, int(str(form.get("page_size") or "50"))))
    return_base = _receipts_return_url(request, page=page, page_size=page_size)
    try:
        if not db.exists():
            raise ValueError("Database non trovato")
        yr_raw = str(form.get("regiva_year") or form.get("from_date") or "").strip()[:4]
        if not yr_raw.isdigit():
            raise ValueError("Specifica l'anno (filtro «Da» o campo anno)")
        year = int(yr_raw)
        if year < 1990 or year > 2100:
            raise ValueError("Anno non valido")
        force_regenerate = str(form.get("force_regenerate") or "").strip() in (
            "1",
            "true",
            "yes",
        )
        ok, err = generate_missing_receipts_for_year(
            db_path=db,
            year=year,
            data_dir=data_dir,
            force_regenerate=force_regenerate,
        )
        created = sum(1 for r in ok if r.created)
        parts: list[str] = []
        if created:
            parts.append(f"{created} ricevute generate (anno {year}, ordine cronologico)")
        elif ok and force_regenerate:
            parts.append(f"{len(ok)} PDF rigenerati per l'anno {year}")
        elif not ok and not err:
            parts.append(f"Nessuna ricevuta mancante per {year}")
        if err:
            parts.append(f"{len(err)} errori")
        msg = "; ".join(parts) if parts else "Nessuna operazione"
        qs = urlencode({"rok": msg})
        if err:
            detail = "; ".join(f"#{oid}: {em}" for oid, em in err[:5])
            if len(err) > 5:
                detail += f" … (+{len(err) - 5})"
            qs += "&" + urlencode({"rerr": detail})
    except Exception as e:
        _log.exception("receipts_generate_year failed")
        qs = urlencode({"rerr": str(e)})
    sep = "&" if "?" in return_base else "?"
    return RedirectResponse(url=f"{return_base}{sep}{qs}", status_code=303)


@app.post("/receipts/generate")
async def receipts_generate(request: Request):
    db = _db_path()
    data_dir = _data_dir()
    form = await request.form()
    page = max(1, int(str(form.get("page") or "1")))
    page_size = min(200, max(10, int(str(form.get("page_size") or "50"))))
    return_base = _receipts_return_url(request, page=page, page_size=page_size)
    try:
        if not db.exists():
            raise ValueError("Database non trovato")
        ids: list[int] = []
        single = str(form.get("shopify_order_id") or "").strip()
        if single.isdigit():
            ids.append(int(single))
        for raw in form.getlist("order_ids"):
            s = str(raw).strip()
            if s.isdigit():
                ids.append(int(s))
        if not ids:
            raise ValueError("Seleziona almeno un ordine")
        regiva_year: int | None = None
        yr_raw = str(form.get("regiva_year") or "").strip()
        if yr_raw.isdigit():
            y = int(yr_raw)
            if 1990 <= y <= 2100:
                regiva_year = y
        force_regenerate = str(form.get("force_regenerate") or "").strip() in (
            "1",
            "true",
            "yes",
        )
        ok, err = create_receipts_batch(
            db_path=db,
            shopify_order_ids=ids,
            data_dir=data_dir,
            regiva_year=regiva_year,
            force_regenerate=force_regenerate,
        )
        created = sum(1 for r in ok if r.created)
        existing = len(ok) - created
        parts: list[str] = []
        if created:
            if force_regenerate:
                parts.append(f"{created} PDF rigenerati")
            else:
                parts.append(f"{created} ricevute generate")
        if existing and not force_regenerate:
            parts.append(f"{existing} già presenti (PDF esistente)")
        if err:
            parts.append(f"{len(err)} errori")
        msg = "; ".join(parts) if parts else "Nessuna operazione"
        qs = urlencode({"rok": msg})
        if err:
            detail = "; ".join(f"#{oid}: {em}" for oid, em in err[:5])
            if len(err) > 5:
                detail += f" … (+{len(err) - 5})"
            qs += "&" + urlencode({"rerr": detail})
    except Exception as e:
        _log.exception("receipts_generate failed")
        qs = urlencode({"rerr": str(e)})
    sep = "&" if "?" in return_base else "?"
    return RedirectResponse(url=f"{return_base}{sep}{qs}", status_code=303)


@app.post("/receipts/import-archive")
async def receipts_import_archive(request: Request):
    """Importa PDF ricevute da cartella archivio (REGIVA ↔ ordine Shopify)."""
    form = await request.form()
    target = _safe_internal_next_url(str(form.get("next_url") or "/"), default="/")
    archive_dir = str(form.get("archive_dir") or _default_receipt_archive_dir()).strip()
    year_raw = str(form.get("regiva_year") or "").strip()
    work_year = get_work_year_from_request(request)
    regiva_year = work_year if work_year is not None else 2025
    if year_raw:
        try:
            regiva_year = int(year_raw)
        except ValueError:
            pass
    db = _db_path()
    try:
        if not db.exists():
            raise ValueError("Database non trovato.")
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            summary = import_receipt_archive_directory(
                conn,
                Path(archive_dir),
                regiva_year=regiva_year,
            )
            conn.commit()
        finally:
            conn.close()
        if summary.errors:
            raise ValueError("; ".join(summary.errors))
        msg = (
            f"Import ricevute {regiva_year}: {summary.parsed}/{summary.scanned} PDF letti, "
            f"+{summary.inserted} nuovi, {summary.updated} aggiornati, "
            f"{summary.shopify_linked} collegati a Shopify, "
            f"{summary.receipts_synced} allineati in receipts, "
            f"{summary.bank_rows_updated} ordini banca ripristinati."
        )
        if summary.skipped_no_order:
            msg += f" {summary.skipped_no_order} senza ordine nel PDF."
        qs = urlencode({"rarch": msg})
    except Exception as e:
        _log.exception("receipts_import_archive failed")
        qs = urlencode({"rarch_err": str(e)})
    sep = "&" if "?" in target else "?"
    return RedirectResponse(url=f"{target}{sep}{qs}", status_code=303)


@app.get("/receipts/pdf/{receipt_id:int}")
def receipts_pdf_download(receipt_id: int, download: int = 0):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    try:
        path = resolve_receipt_pdf_path(db, receipt_id, data_dir=_data_dir())
    except Exception as e:
        return RedirectResponse(
            url="/receipts?" + urlencode({"rerr": str(e)}),
            status_code=303,
        )
    inline = download == 0
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=path.name,
        content_disposition_type="inline" if inline else "attachment",
        headers={
            # Evita che il browser mostri il PDF in cache dopo una rigenerazione.
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


def _goodbarber_stats(db: Path) -> dict[str, int]:
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        total = conn.execute("SELECT COUNT(*) FROM goodbarber_orders").fetchone()[0]
        matched = conn.execute(
            "SELECT COUNT(*) FROM goodbarber_orders WHERE regiva_number IS NOT NULL AND regiva_number > 0"
        ).fetchone()[0]
        return {
            "total": int(total),
            "matched": int(matched),
            "unmatched": int(total) - int(matched),
        }
    except sqlite3.Error:
        return {"total": 0, "matched": 0, "unmatched": 0}
    finally:
        conn.close()


@app.get("/goodbarber", response_class=HTMLResponse)
def goodbarber_page(
    request: Request,
    page: int = 1,
    page_size: int = 50,
):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    page = max(1, page)
    page_size = min(200, max(10, page_size))
    offset = (page - 1) * page_size
    from_date = (request.query_params.get("from_date") or "").strip() or None
    to_date = (request.query_params.get("to_date") or "").strip() or None
    query = (request.query_params.get("q") or "").strip()
    only_unmatched = (request.query_params.get("only_unmatched") or "").strip() in (
        "1",
        "true",
        "yes",
    )
    from_date, to_date = effective_browse_dates(request, from_date, to_date)
    rows, has_next = fetch_goodbarber_orders_page(
        db,
        limit=page_size,
        offset=offset,
        from_date=from_date,
        to_date=to_date,
        query=query,
        only_unmatched=only_unmatched,
    )
    fp: dict[str, str] = {"page_size": str(page_size)}
    if from_date:
        fp["from_date"] = from_date
    if to_date:
        fp["to_date"] = to_date
    if query:
        fp["q"] = query
    if only_unmatched:
        fp["only_unmatched"] = "1"
    filter_qs = urlencode(fp)
    return templates.TemplateResponse(
        request,
        "goodbarber_orders.html",
        {
            "rows": rows,
            "page": page,
            "page_size": page_size,
            "has_prev": page > 1,
            "has_next": has_next,
            "from_date": from_date or "",
            "to_date": to_date or "",
            "q": query,
            "only_unmatched": only_unmatched,
            "filter_qs": filter_qs,
            "stats": _goodbarber_stats(db),
            "flash_ok": unquote(request.query_params.get("gbok") or ""),
            "flash_err": unquote(request.query_params.get("gberr") or ""),
        },
    )


@app.post("/goodbarber/import")
async def goodbarber_import_post(request: Request):
    form = await request.form()
    upload = form.get("goodbarber_csv")
    next_url = str(form.get("next_url") or "/goodbarber").strip() or "/goodbarber"
    year_raw = str(form.get("regiva_year") or "").strip()
    regiva_year: int | None = None
    if year_raw.isdigit():
        regiva_year = int(year_raw)
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/?gberr=" + quote("Database non trovato", safe=""), status_code=303)
    if upload is None or not getattr(upload, "filename", None):
        return RedirectResponse(next_url + "?" + urlencode({"gberr": "Nessun file CSV"}), status_code=303)
    fname = str(upload.filename or "").strip()
    data = await upload.read()
    if not fname or not data:
        return RedirectResponse(next_url + "?" + urlencode({"gberr": "File CSV vuoto"}), status_code=303)
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / f"goodbarber{Path(fname).suffix or '.csv'}"
        path.write_bytes(data)
        summary = import_goodbarber_csv(db, path, regiva_year=regiva_year)
    if summary.errors:
        return RedirectResponse(
            next_url + "?" + urlencode({"gberr": summary.errors[0]}),
            status_code=303,
        )
    msg = (
        f"GoodBarber: {summary.inserted} nuovi, {summary.updated} aggiornati; "
        f"reg IVA trovata {summary.regiva_matched}, mancante {summary.regiva_unmatched}."
    )
    return RedirectResponse(next_url + "?" + urlencode({"gbok": msg}), status_code=303)


@app.post("/goodbarber/rematch")
async def goodbarber_rematch_post(request: Request):
    form = await request.form()
    next_url = str(form.get("next_url") or "/goodbarber").strip() or "/goodbarber"
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/?gberr=" + quote("Database non trovato", safe=""), status_code=303)
    wy = get_work_year_from_request(request)
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        matched, unmatched = rematch_all_goodbarber_regiva(
            conn, regiva_year=wy
        )
        conn.commit()
    finally:
        conn.close()
    msg = f"Reg IVA ricalcolata: {matched} trovate, {unmatched} ancora senza."
    sep = "&" if "?" in next_url else "?"
    return RedirectResponse(next_url + sep + urlencode({"gbok": msg}), status_code=303)


def _stripe_payout_stats(db: Path) -> dict[str, int]:
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        total = conn.execute("SELECT COUNT(*) FROM stripe_payouts").fetchone()[0]
        matched = conn.execute(
            "SELECT COUNT(*) FROM stripe_payouts WHERE COALESCE(bank_matched, 0) = 1"
        ).fetchone()[0]
        return {
            "total": int(total),
            "matched": int(matched),
            "unmatched": int(total) - int(matched),
        }
    except sqlite3.Error:
        return {"total": 0, "matched": 0, "unmatched": 0}
    finally:
        conn.close()


@app.get("/stripe-payouts", response_class=HTMLResponse)
def stripe_payouts_page(
    request: Request,
    page: int = 1,
    page_size: int = 50,
):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    page = max(1, page)
    page_size = min(200, max(10, page_size))
    offset = (page - 1) * page_size
    from_date = (request.query_params.get("from_date") or "").strip() or None
    to_date = (request.query_params.get("to_date") or "").strip() or None
    query = (request.query_params.get("q") or "").strip()
    only_unmatched_bank = (request.query_params.get("only_unmatched_bank") or "").strip() in (
        "1",
        "true",
        "yes",
    )
    from_date, to_date = effective_browse_dates(request, from_date, to_date)
    rows, has_next = fetch_stripe_payouts_page(
        db,
        limit=page_size,
        offset=offset,
        from_date=from_date,
        to_date=to_date,
        query=query,
        only_unmatched_bank=only_unmatched_bank,
    )
    display_rows: list[dict[str, object]] = []
    for row in rows:
        bank_day = _format_iso_date_to_it(row.get("bank_booking_date"))
        bank_credit = row.get("bank_credit")
        bank_label = ""
        if row.get("bank_transaction_id") and bank_day and bank_credit is not None:
            bank_label = f"{bank_day} · {float(bank_credit):g} €"
        elif row.get("bank_transaction_id"):
            bank_label = f"mov. #{row['bank_transaction_id']}"
        display_rows.append(
            {
                **row,
                "arrival_date_it": _format_iso_date_to_it(row.get("arrival_date")),
                "bank_label": bank_label,
            }
        )
    fp: dict[str, str] = {"page_size": str(page_size)}
    if from_date:
        fp["from_date"] = from_date
    if to_date:
        fp["to_date"] = to_date
    if query:
        fp["q"] = query
    if only_unmatched_bank:
        fp["only_unmatched_bank"] = "1"
    filter_qs = urlencode(fp)
    return templates.TemplateResponse(
        request,
        "stripe_payouts.html",
        {
            "rows": display_rows,
            "page": page,
            "page_size": page_size,
            "has_prev": page > 1,
            "has_next": has_next,
            "from_date": from_date or "",
            "to_date": to_date or "",
            "q": query,
            "only_unmatched_bank": only_unmatched_bank,
            "filter_qs": filter_qs,
            "stats": _stripe_payout_stats(db),
            "flash_ok": unquote(request.query_params.get("spok") or ""),
            "flash_err": unquote(request.query_params.get("sperr") or ""),
        },
    )


@app.post("/stripe-payouts/import")
async def stripe_payouts_import_post(request: Request):
    form = await request.form()
    upload = form.get("stripe_payouts_csv")
    next_url = str(form.get("next_url") or "/stripe-payouts").strip() or "/stripe-payouts"
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/?sperr=" + quote("Database non trovato", safe=""), status_code=303)
    if upload is None or not getattr(upload, "filename", None):
        return RedirectResponse(next_url + "?" + urlencode({"sperr": "Nessun file CSV"}), status_code=303)
    fname = str(upload.filename or "").strip()
    data = await upload.read()
    if not fname or not data:
        return RedirectResponse(next_url + "?" + urlencode({"sperr": "File CSV vuoto"}), status_code=303)
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / f"stripe_payouts{Path(fname).suffix or '.csv'}"
        path.write_bytes(data)
        summary = import_stripe_payouts_csv(db, path)
    if summary.errors:
        return RedirectResponse(
            next_url + "?" + urlencode({"sperr": summary.errors[0]}),
            status_code=303,
        )
    msg = (
        f"Stripe: {summary.inserted} nuovi, {summary.updated} aggiornati; "
        f"riscontro banca {summary.bank_matched}/{summary.rows_seen}."
    )
    return RedirectResponse(next_url + "?" + urlencode({"spok": msg}), status_code=303)


@app.post("/stripe-payouts/rematch-bank")
async def stripe_payouts_rematch_bank_post(request: Request):
    form = await request.form()
    next_url = str(form.get("next_url") or "/stripe-payouts").strip() or "/stripe-payouts"
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/?sperr=" + quote("Database non trovato", safe=""), status_code=303)
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        bm = match_stripe_payouts_to_bank(conn)
        rematch_goodbarber_payment_chain(conn)
        conn.commit()
    finally:
        conn.close()
    msg = f"Riscontro banca: {bm.matched} abbinati, {bm.unmatched} senza banca."
    sep = "&" if "?" in next_url else "?"
    return RedirectResponse(next_url + sep + urlencode({"spok": msg}), status_code=303)


@app.get("/upload", response_class=HTMLResponse)
def upload_form(request: Request):
    return templates.TemplateResponse(request, "upload.html", {})


@app.post("/upload")
async def upload_post(
    request: Request,
    shopify: UploadFile | None = File(None),
    tiktok: UploadFile | None = File(None),
    klarna: UploadFile | None = File(None),
    credit_card: UploadFile | None = File(None),
    goodbarber: UploadFile | None = File(None),
    stripe_payouts: UploadFile | None = File(None),
    order_sheet: str | None = Form(None),
    payments_sheet: str | None = Form(None),
    payments_date_column: str | None = Form(None),
    payments_amount_column: str | None = Form(None),
    payments_order_id_column: str | None = Form(None),
    replace_tiktok_payments: str | None = Form(None),
    order_year: str | None = Form("0"),
):
    db = _db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        shop_path: Path | None = None
        if shopify is not None:
            sname = (shopify.filename or "").strip()
            sbytes = await shopify.read()
            if sname and sbytes:
                suffix_csv = Path(sname).suffix or ".csv"
                shop_path = tdir / f"shopify{suffix_csv}"
                shop_path.write_bytes(sbytes)
        ttk_path: Path | None = None
        if tiktok is not None:
            ttk_name = (tiktok.filename or "").strip()
            ttk_bytes = await tiktok.read()
            if ttk_name and ttk_bytes:
                suffix_xlsx = Path(ttk_name).suffix or ".xlsx"
                ttk_path = tdir / f"tiktok{suffix_xlsx}"
                ttk_path.write_bytes(ttk_bytes)
        klarna_path: Path | None = None
        if klarna is not None:
            kname = (klarna.filename or "").strip()
            kbytes = await klarna.read()
            if kname and kbytes:
                klarna_path = tdir / f"klarna{Path(kname).suffix or '.csv'}"
                klarna_path.write_bytes(kbytes)
        cc_path: Path | None = None
        if credit_card is not None:
            cc_name = (credit_card.filename or "").strip()
            cc_bytes = await credit_card.read()
            if cc_name and cc_bytes:
                cc_path = tdir / f"credit_card{Path(cc_name).suffix or '.xlsx'}"
                cc_path.write_bytes(cc_bytes)
        gb_path: Path | None = None
        if goodbarber is not None:
            gb_name = (goodbarber.filename or "").strip()
            gb_bytes = await goodbarber.read()
            if gb_name and gb_bytes:
                gb_path = tdir / f"goodbarber{Path(gb_name).suffix or '.csv'}"
                gb_path.write_bytes(gb_bytes)
        stripe_path: Path | None = None
        if stripe_payouts is not None:
            sp_name = (stripe_payouts.filename or "").strip()
            sp_bytes = await stripe_payouts.read()
            if sp_name and sp_bytes:
                stripe_path = tdir / f"stripe_payouts{Path(sp_name).suffix or '.csv'}"
                stripe_path.write_bytes(sp_bytes)
        if (
            shop_path is None
            and ttk_path is None
            and klarna_path is None
            and cc_path is None
            and gb_path is None
            and stripe_path is None
        ):
            return RedirectResponse(
                url="/?err="
                + quote(
                    "Carica almeno un file: Shopify, TikTok, Klarna, carta, GoodBarber o Stripe payouts CSV.",
                    safe="",
                ),
                status_code=303,
            )
        oy_raw = (order_year or "").strip()
        try:
            y = int(oy_raw) if oy_raw != "" else 0
            shopify_order_year = None if y == 0 else y
        except ValueError:
            shopify_order_year = None
        replace_tt = (replace_tiktok_payments or "").strip().lower() in ("1", "on", "true", "yes")
        klarna_msg = ""
        cc_msg = ""
        gb_msg = ""
        stripe_msg = ""
        res = None
        if klarna_path is not None:
            try:
                ks = import_klarna_settlements_csv(db, klarna_path)
                klarna_msg = (
                    f"Klarna: {ks.settlements_inserted} settlement nuovi, "
                    f"{ks.settlements_updated} aggiornati; "
                    f"{ks.orders_inserted} ordini nuovi, {ks.orders_updated} aggiornati."
                )
            except Exception as e:
                msg = quote(str(e), safe="")
                return RedirectResponse(url=f"/?err={msg}", status_code=303)
        if cc_path is not None:
            try:
                cc = import_credit_card_file(db, cc_path)
                cc_msg = (
                    f"Carta di credito: {cc.movements_seen} movimenti nel file, "
                    f"{cc.inserted} nuovi, {cc.updated} aggiornati, {cc.skipped} invariati."
                )
            except Exception as e:
                msg = quote(str(e), safe="")
                return RedirectResponse(url=f"/?err={msg}", status_code=303)
        if gb_path is not None:
            try:
                gb = import_goodbarber_csv(db, gb_path, regiva_year=shopify_order_year)
                if gb.errors:
                    raise ValueError(gb.errors[0])
                gb_msg = (
                    f"GoodBarber: {gb.inserted} nuovi, {gb.updated} aggiornati; "
                    f"reg IVA {gb.regiva_matched}/{gb.rows_seen}."
                )
            except Exception as e:
                msg = quote(str(e), safe="")
                return RedirectResponse(url=f"/?gberr={msg}", status_code=303)
        if stripe_path is not None:
            try:
                sp = import_stripe_payouts_csv(db, stripe_path)
                if sp.errors:
                    raise ValueError(sp.errors[0])
                stripe_msg = (
                    f"Stripe payouts: {sp.inserted} nuovi, {sp.updated} aggiornati; "
                    f"riscontro banca {sp.bank_matched}/{sp.rows_seen}."
                )
            except Exception as e:
                msg = quote(str(e), safe="")
                return RedirectResponse(url=f"/?sperr={msg}", status_code=303)
        if shop_path is not None or ttk_path is not None:
            try:
                res = run_import(
                    shopify_csv=shop_path,
                    tiktok_xlsx=ttk_path,
                    db_path=db,
                    order_details_sheet=(order_sheet or None) if (order_sheet or "").strip() else None,
                    payments_sheet=(payments_sheet or None) if (payments_sheet or "").strip() else None,
                    payments_date_column=(payments_date_column or "").strip() or None,
                    payments_amount_column=(payments_amount_column or "").strip() or None,
                    payments_order_id_column=(payments_order_id_column or "").strip() or None,
                    replace_tiktok_payments=replace_tt,
                    shopify_order_year=shopify_order_year,
                )
            except Exception as e:
                msg = quote(str(e), safe="")
                return RedirectResponse(url=f"/?err={msg}", status_code=303)
            q = (
                f"ok=1&si={res.shopify.inserted}&ss={res.shopify.skipped}"
                f"&sli={res.shopify_lines.inserted}&sls={res.shopify_lines.skipped}"
                f"&oi={res.tiktok_orders.inserted}&os={res.tiktok_orders.skipped}"
                f"&pi={res.tiktok_payments.inserted}&ps={res.tiktok_payments.skipped}"
            )
        else:
            q = "ok=1&si=0&ss=0&sli=0&sls=0&oi=0&os=0&pi=0&ps=0"
        if klarna_msg:
            q += "&kim=" + quote(klarna_msg, safe="")
        if cc_msg:
            q += "&ccm=" + quote(cc_msg, safe="")
        if gb_msg:
            q += "&gbok=" + quote(gb_msg, safe="")
        if stripe_msg:
            q += "&spok=" + quote(stripe_msg, safe="")
        if (
            res is not None
            and ttk_path is not None
            and ttk_path.suffix.lower() == ".xlsx"
            and res.tiktok_payments.inserted == 0
            and res.tiktok_payments.skipped > 0
            and not replace_tt
        ):
            q += "&ttp=1"
    return RedirectResponse(url=f"/?{q}", status_code=303)


@app.get("/shopify/order/{shopify_order_id:int}", response_class=HTMLResponse)
def shopify_order_detail(request: Request, shopify_order_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    line_columns: list[str] = []
    line_rows: list[tuple] = []
    order: dict[str, object] = {}
    shipping_row: dict[str, object] | None = None
    conn = sqlite3.connect(db)
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'",
        )
        if cur.fetchone() is None:
            return RedirectResponse("/", status_code=302)
        cur = conn.execute(
            "SELECT * FROM shopify_orders WHERE shopify_order_id = ?",
            (shopify_order_id,),
        )
        row = cur.fetchone()
        if not row or cur.description is None:
            return RedirectResponse("/", status_code=302)
        cols = [d[0] for d in cur.description]
        order = dict(zip(cols, row, strict=True))
        shipping_row = get_shipping_by_order(conn, shopify_order_id)
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_order_line_items'",
        )
        if cur.fetchone() is not None:
            cur = conn.execute(
                """
                SELECT line_index, lineitem_quantity, lineitem_name, lineitem_price,
                  lineitem_compare_at_price, lineitem_sku, lineitem_fulfillment_status,
                  vendor, created_at, export_source
                FROM shopify_order_line_items
                WHERE shopify_order_id = ?
                ORDER BY line_index
                """,
                (shopify_order_id,),
            )
            line_columns = [d[0] for d in cur.description] if cur.description else []
            line_rows = cur.fetchall()
    finally:
        conn.close()
    display = order.get("order_label") or order.get("order_name") or str(shopify_order_id)
    tiktok_order_id = _normalize_tiktok_order_id(order.get("tiktok_order_id"))
    order_fields: list[tuple[str, object]] = []
    for k, v in sorted(order.items(), key=lambda kv: kv[0]):
        if k in SHOPIFY_UI_DATE_KEYS:
            order_fields.append((k, _shopify_date_only_display(v)))
        else:
            order_fields.append((k, v))
    line_rows_fmt = line_rows
    if line_columns and line_rows and "created_at" in line_columns:
        ci = line_columns.index("created_at")
        line_rows_fmt = [
            tuple(_shopify_date_only_display(row[i]) if i == ci else row[i] for i in range(len(row)))
            for row in line_rows
        ]
    return templates.TemplateResponse(
        request,
        "shopify_order_detail.html",
        {
            "shopify_order_id": shopify_order_id,
            "display_name": display,
            "order_fields": order_fields,
            "line_columns": line_columns,
            "line_rows": line_rows_fmt,
            "shipping_row": shipping_row,
            "tiktok_order_id": tiktok_order_id,
        },
    )


@app.get("/tiktok/order/{tiktok_order_id}", response_class=HTMLResponse)
def tiktok_order_detail(request: Request, tiktok_order_id: str):
    tid = _normalize_tiktok_order_id(tiktok_order_id)
    if not tid:
        return RedirectResponse("/", status_code=302)
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)

    order_fields: list[tuple[str, object]] = []
    line_columns: list[str] = []
    line_rows: list[tuple] = []
    payment_columns: list[str] = []
    payment_rows: list[tuple] = []
    shopify_links: list[tuple[int, str]] = []
    display_label = tid
    conn = sqlite3.connect(db)
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tiktok_order_details'",
        )
        if cur.fetchone() is None:
            return RedirectResponse("/", status_code=302)
        cols_all = [r[1] for r in conn.execute("PRAGMA table_info(tiktok_order_details)").fetchall()]
        if "tiktok_order_id" not in cols_all:
            return RedirectResponse("/", status_code=302)
        tid_cmp = (
            "TRIM(REPLACE(REPLACE(CAST("
            f"{quote_ident('tiktok_order_id')} AS TEXT), char(9), ''), ' ', ''))"
        )
        cur = conn.execute(
            f"SELECT * FROM {quote_ident('tiktok_order_details')} "
            f"WHERE {tid_cmp} = ? "
            f"ORDER BY {quote_ident('row_hash') if 'row_hash' in cols_all else 'rowid'}",
            (tid,),
        )
        raw_rows = cur.fetchall()
        if not raw_rows or cur.description is None:
            return RedirectResponse("/", status_code=302)
        col_idx = {d[0]: i for i, d in enumerate(cur.description)}

        if "order_id" in col_idx and raw_rows[0][col_idx["order_id"]] is not None:
            oid_disp = str(raw_rows[0][col_idx["order_id"]]).strip()
            if oid_disp:
                display_label = oid_disp

        line_set = set(TIKTOK_DETAIL_LINE_COLS)
        summary_cols = [
            c
            for c in cols_all
            if c not in TIKTOK_DETAIL_HIDE_COLS and c not in line_set
        ]
        if len(raw_rows) == 1:
            summary_cols = [c for c in cols_all if c not in TIKTOK_DETAIL_HIDE_COLS]

        first = raw_rows[0]
        for c in summary_cols:
            val = first[col_idx[c]]
            if val is None or str(val).strip() == "":
                continue
            order_fields.append((tiktok_browse_col_label(c), _tiktok_detail_format_cell(c, val)))

        line_cols = [c for c in TIKTOK_DETAIL_LINE_COLS if c in col_idx]
        if not line_cols:
            line_cols = [
                c
                for c in cols_all
                if c not in TIKTOK_DETAIL_HIDE_COLS and c not in summary_cols
            ]
        line_columns = [tiktok_browse_col_label(c) for c in line_cols]
        for r in raw_rows:
            line_rows.append(
                tuple(_tiktok_detail_format_cell(c, r[col_idx[c]]) for c in line_cols)
            )

        shopify_links = _shopify_orders_by_tiktok_ids(conn, [tid]).get(tid, [])

        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tiktok_payments'",
        )
        if cur.fetchone() is not None:
            pay_cols = [r[1] for r in conn.execute("PRAGMA table_info(tiktok_payments)").fetchall()]
            if "tiktok_order_id" in pay_cols:
                pay_pick = [
                    c
                    for c in (
                        "tiktok_payment_id",
                        "payment_id",
                        "recon_payment_date",
                        "recon_payment_amount",
                        "recon_payment_initiation_date",
                        "payment_completion_date",
                        "payment_status",
                    )
                    if c in pay_cols
                ]
                if pay_pick:
                    sel = ", ".join(quote_ident(c) for c in pay_pick)
                    cur = conn.execute(
                        f"SELECT {sel} FROM {quote_ident('tiktok_payments')} "
                        f"WHERE {tid_cmp} = ? "
                        f"ORDER BY {quote_ident('recon_payment_date') if 'recon_payment_date' in pay_cols else pay_pick[0]} DESC",
                        (tid,),
                    )
                    payment_columns = [tiktok_browse_col_label(c) for c in pay_pick]
                    payment_rows = [
                        tuple(_tiktok_detail_format_cell(c, row[i]) for i, c in enumerate(pay_pick))
                        for row in cur.fetchall()
                    ]
    finally:
        conn.close()

    return templates.TemplateResponse(
        request,
        "tiktok_order_detail.html",
        {
            "tiktok_order_id": tid,
            "display_label": display_label,
            "order_fields": order_fields,
            "line_columns": line_columns,
            "line_rows": line_rows,
            "payment_columns": payment_columns,
            "payment_rows": payment_rows,
            "shopify_links": shopify_links,
        },
    )


@app.get("/shipping", response_class=HTMLResponse)
def shipping_list(request: Request):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    pending_mode = (request.query_params.get("pending") or "unfulfilled").strip().lower()
    unfulfilled_only = pending_mode != "all"
    query = (request.query_params.get("q") or "").strip()
    pending_limit = 500 if query else 150
    from_date: str | None = None
    to_date: str | None = None
    if not query:
        wy = get_work_year_from_request(request)
        if wy is not None and not browse_skip_work_year_cookie(request):
            from_date, to_date = work_year_bounds(wy)
    conn = sqlite3.connect(db)
    try:
        cols, rows = list_shipping(conn, limit=300)
        pending = list_shopify_orders_pending_shipping(
            conn,
            limit=pending_limit,
            unfulfilled_only=unfulfilled_only,
            from_date=from_date,
            to_date=to_date,
        )
    finally:
        conn.close()
    ship_rows = [dict(zip(cols, r, strict=True)) for r in rows]
    to_ship_labels = [
        r
        for r in ship_rows
        if (r.get("status") or "").strip().lower() in (STATUS_DRAFT, STATUS_VALIDATED)
    ]
    created_rows = [
        r for r in ship_rows if (r.get("status") or "").strip().lower() == STATUS_PRINTED
    ]
    to_push_rows = [r for r in created_rows if not r.get("pushed_to_shopify")]
    if query:
        pending = _filter_shipping_rows(pending, query)
        to_ship_labels = _filter_shipping_rows(to_ship_labels, query)
        created_rows = _filter_shipping_rows(created_rows, query)
        to_push_rows = _filter_shipping_rows(to_push_rows, query)
    gls_open: list[dict[str, str]] = []
    if gls_labelservice_config_from_env().is_ready:
        gls_open = list_sped_on_gls(stato="0")
    return templates.TemplateResponse(
        request,
        "shipping_list.html",
        {
            "to_ship_pending": pending,
            "to_ship_labels": to_ship_labels,
            "created_rows": created_rows,
            "to_push_rows": to_push_rows,
            "gls_open_parcels": gls_open,
            "pending_mode": "all" if not unfulfilled_only else "unfulfilled",
            "shipping_q": query,
            "pending_limit": pending_limit,
            "flash_ok": unquote(request.query_params.get("ok") or ""),
            "flash_err": unquote(request.query_params.get("err") or ""),
            "gls_mu162_ready": gls_labelservice_config_from_env().is_ready,
        },
    )


@app.get("/shipping/order/{shopify_order_id:int}", response_class=HTMLResponse)
def shipping_form(request: Request, shopify_order_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    conn = sqlite3.connect(db)
    try:
        existing = get_shipping_by_order(conn, shopify_order_id)
        if existing is not None:
            data = dict(existing)
            defaults = build_shipping_defaults(conn, shopify_order_id)
            if defaults:
                if not str(data.get("recipient_phone") or "").strip() and defaults.get(
                    "recipient_phone"
                ):
                    data["recipient_phone"] = defaults["recipient_phone"]
                if not str(data.get("note") or "").strip() and defaults.get("note"):
                    data["note"] = defaults["note"]
        else:
            defaults = build_shipping_defaults(conn, shopify_order_id)
            if defaults is None:
                return RedirectResponse("/browse/shopify_orders", status_code=302)
            data = defaults
    finally:
        conn.close()
    status_raw = data.get("status") or "bozza"
    shipping_id = data.get("id")
    gls_ctx = _shipping_gls_context(status=str(status_raw), shipping_id=shipping_id)
    return templates.TemplateResponse(
        request,
        "shipping_form.html",
        {
            "shopify_order_id": shopify_order_id,
            "data": data,
            "status": gls_ctx["status_norm"] or "bozza",
            "shipping_id": shipping_id,
            "tracking_number": data.get("tracking_number") or "",
            "flash_err": unquote(request.query_params.get("err") or ""),
            "flash_ok": unquote(request.query_params.get("ok") or ""),
            **gls_ctx,
        },
    )


@app.post("/shipping/save")
async def shipping_save(request: Request):
    db = _db_path()
    form = await request.form()
    try:
        shopify_order_id = int(str(form.get("shopify_order_id") or "0"))
    except ValueError:
        return RedirectResponse("/browse/shopify_orders", status_code=303)
    if not db.exists() or shopify_order_id <= 0:
        return RedirectResponse("/browse/shopify_orders", status_code=303)
    data = {k: form.get(k) for k in SHIPPING_FORM_FIELDS}
    do_validate = str(form.get("action") or "").strip() == "validate"
    conn = sqlite3.connect(db)
    try:
        sid = save_shipping(
            conn, shopify_order_id, data, order_name=str(form.get("order_name") or "") or None
        )
        if do_validate:
            validate_shipping(conn, sid)
        conn.commit()
    except Exception as e:
        conn.close()
        _log.exception("shipping_save failed order=%s", shopify_order_id)
        qs = urlencode({"err": str(e)})
        return RedirectResponse(url=f"/shipping/order/{shopify_order_id}?{qs}", status_code=303)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
    if do_validate:
        qs = urlencode(
            {
                "ok": "Etichetta validata. Usa «Crea etichetta GLS» sopra per generare il PDF.",
            }
        )
        return RedirectResponse(
            url=f"/shipping/order/{shopify_order_id}?{qs}",
            status_code=303,
        )
    default_url = f"/shipping?{urlencode({'ok': 'Etichetta salvata (bozza).'})}"
    return RedirectResponse(
        url=_redirect_after_form_save(request, form, default_url),
        status_code=303,
    )


@app.post("/shipping/print-batch")
async def shipping_print_batch(request: Request):
    """Crea etichette via MU162 Label Service per tutte le righe ``validata``."""
    db = _db_path()
    cfg = gls_labelservice_config_from_env()
    if not cfg.is_ready:
        msg = (
            "MU162 non configurato: imposta GLS_SEDE, GLS_PASSWORD, "
            "GLS_CODICE_CLIENTE (o GLS_USER) e GLS_CODICE_CONTRATTO in .env"
        )
        return RedirectResponse(url=f"/shipping?{urlencode({'err': msg})}", status_code=303)
    if not db.exists():
        return RedirectResponse(
            url=f"/shipping?{urlencode({'err': 'Database non trovato.'})}",
            status_code=303,
        )

    ok_n = err_n = shopify_ok = shopify_err = 0
    errors: list[str] = []
    closed_rows: list[dict[str, object]] = []
    auto_close = (os.environ.get("GLS_AUTO_CLOSE_WORKDAY") or "").strip().lower() in {
        "1",
        "true",
        "yes",
    }

    conn = sqlite3.connect(db)
    try:
        rows = list_printable(conn)
        for row in rows:
            sid = int(row["id"])
            res = create_label_from_shipping(row, cfg, conn=conn)
            if res.success:
                if res.label_pdf:
                    save_label_pdf(sid, res.label_pdf)
                mark_label_created(conn, sid, res)
                conn.commit()
                push = push_shipping_tracking_to_shopify(conn, sid)
                if push.success:
                    shopify_ok += 1
                else:
                    shopify_err += 1
                    label = row.get("order_name") or sid
                    errors.append(f"{label} Shopify: {push.message}")
                ok_n += 1
                closed_rows.append(row)
                if res.warnings:
                    errors.append(f"#{sid}: {'; '.join(res.warnings)}")
            else:
                err_n += 1
                label = row.get("order_name") or row.get("shopify_order_id")
                errors.append(f"{label}: {res.error or 'errore'}")
        if auto_close and closed_rows:
            cwd_ok, cwd_msg = close_work_day(closed_rows, cfg)
            if not cwd_ok:
                errors.append(f"CloseWorkDay: {cwd_msg}")
        conn.commit()
    except Exception as e:
        _log.exception("shipping_print_batch failed")
        return RedirectResponse(
            url=f"/shipping?{urlencode({'err': str(e)})}",
            status_code=303,
        )
    finally:
        conn.close()

    parts = [f"Etichette GLS create: {ok_n}."]
    if shopify_ok:
        parts.append(f"Tracking su Shopify: {shopify_ok}.")
    if shopify_err:
        parts.append(f"Shopify non aggiornato: {shopify_err}.")
    if err_n:
        parts.append(f"Errori GLS: {err_n}.")
    if not auto_close and ok_n:
        parts.append("Esegui CloseWorkDay a fine giornata (pulsante in lista spedizioni).")
    if errors:
        parts.append(" ".join(errors[:3]))
        if len(errors) > 3:
            parts.append(f"(+{len(errors) - 3} altri)")
    qs_key = "ok" if err_n == 0 else "err"
    return RedirectResponse(url=f"/shipping?{urlencode({qs_key: ' '.join(parts)})}", status_code=303)


@app.post("/shipping/delete/{shipping_id:int}")
async def shipping_delete(shipping_id: int):
    """Elimina etichetta creata (Hub + tentativo annullo GLS)."""
    db = _db_path()
    if not db.exists():
        return RedirectResponse(url="/shipping", status_code=303)
    conn = sqlite3.connect(db)
    try:
        row = get_shipping_by_id(conn, shipping_id)
        if not row:
            return RedirectResponse(
                url=f"/shipping?{urlencode({'err': 'Spedizione non trovata.'})}",
                status_code=303,
            )
        st = (row.get("status") or "").strip().lower()
        if st != STATUS_PRINTED:
            oid = row.get("shopify_order_id")
            return RedirectResponse(
                url=f"/shipping/order/{oid}?{urlencode({'err': 'Eliminazione consentita solo per etichette già create (stampata).'})}",
                status_code=303,
            )
        ok, msg = delete_shipping(conn, shipping_id)
        conn.commit()
        key = "ok" if ok else "err"
        return RedirectResponse(url=f"/shipping?{urlencode({key: msg})}", status_code=303)
    except Exception as e:
        _log.exception("shipping_delete failed id=%s", shipping_id)
        return RedirectResponse(
            url=f"/shipping?{urlencode({'err': str(e)})}",
            status_code=303,
        )
    finally:
        conn.close()


@app.get("/shipping/create-label/{shipping_id:int}", response_class=HTMLResponse)
def shipping_create_label_confirm(request: Request, shipping_id: int):
    """Anteprima payload GLS e conferma prima di AddParcel."""
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    conn = sqlite3.connect(db)
    try:
        preview, redir = _shipping_gls_preview_for_label(conn, shipping_id)
        if redir is not None:
            return redir
        assert preview is not None
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "shipping_gls_confirm.html",
        {
            "batch": False,
            "previews": [preview],
            "shipping_id": shipping_id,
            "confirm_action": f"/shipping/create-label/{shipping_id}",
            "back_url": f"/shipping/order/{preview.get('shopify_order_id')}",
        },
    )


@app.post("/shipping/create-label/{shipping_id:int}")
async def shipping_create_label_post(shipping_id: int):
    return _do_shipping_create_label(shipping_id)


@app.get("/shipping/print-batch/confirm", response_class=HTMLResponse)
def shipping_print_batch_confirm(request: Request):
    """Anteprima batch etichette validate prima dell'invio a GLS."""
    db = _db_path()
    cfg = gls_labelservice_config_from_env()
    if not cfg.is_ready:
        return RedirectResponse(
            url=f"/shipping?{urlencode({'err': 'MU162 non configurato in .env'})}",
            status_code=303,
        )
    if not db.exists():
        return RedirectResponse(
            url=f"/shipping?{urlencode({'err': 'Database non trovato.'})}",
            status_code=303,
        )
    conn = sqlite3.connect(db)
    try:
        rows = list_printable(conn)
        previews = [build_gls_send_preview(row, cfg, conn=conn) for row in rows]
    finally:
        conn.close()
    if not previews:
        return RedirectResponse(
            url=f"/shipping?{urlencode({'err': 'Nessuna etichetta validata da inviare.'})}",
            status_code=303,
        )
    return templates.TemplateResponse(
        request,
        "shipping_gls_confirm.html",
        {
            "batch": True,
            "previews": previews,
            "shipping_id": None,
            "confirm_action": "/shipping/print-batch",
            "back_url": "/shipping#da-spedire",
        },
    )


@app.post("/shipping/push-shopify/{shipping_id:int}")
async def shipping_push_shopify(shipping_id: int):
    """Invia (o reinvia) il tracking GLS all'ordine Shopify."""
    db = _db_path()
    if not db.exists():
        return RedirectResponse(url="/shipping", status_code=303)
    conn = sqlite3.connect(db)
    try:
        row = get_shipping_by_id(conn, shipping_id)
        if not row:
            return RedirectResponse(
                url=f"/shipping?{urlencode({'err': 'Spedizione non trovata.'})}",
                status_code=303,
            )
        if (row.get("status") or "").strip().lower() != STATUS_PRINTED:
            return RedirectResponse(
                url=f"/shipping?{urlencode({'err': 'Solo etichette stampate con tracking.'})}",
                status_code=303,
            )
        push = push_shipping_tracking_to_shopify(
            conn, shipping_id, force=bool(row.get("pushed_to_shopify"))
        )
        conn.commit()
        oid = row.get("shopify_order_id")
        key = "ok" if push.success else "err"
        return RedirectResponse(
            url=f"/shipping/order/{oid}?{urlencode({key: push.message})}",
            status_code=303,
        )
    except Exception as e:
        _log.exception("shipping_push_shopify failed id=%s", shipping_id)
        return RedirectResponse(
            url=f"/shipping?{urlencode({'err': str(e)})}",
            status_code=303,
        )
    finally:
        conn.close()


@app.post("/shipping/close-workday")
async def shipping_close_workday(request: Request):
    """Invia CloseWorkDay MU162 per le etichette già create oggi (status stampata)."""
    db = _db_path()
    cfg = gls_labelservice_config_from_env()
    if not cfg.is_ready:
        return RedirectResponse(
            url=f"/shipping?{urlencode({'err': 'MU162 non configurato in .env'})}",
            status_code=303,
        )
    if not db.exists():
        return RedirectResponse(
            url=f"/shipping?{urlencode({'err': 'Database non trovato.'})}",
            status_code=303,
        )
    conn = sqlite3.connect(db)
    try:
        cur = conn.execute(
            "SELECT * FROM shipping WHERE status = 'stampata' ORDER BY id ASC"
        )
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
        ok, msg = close_work_day(rows, cfg)
    finally:
        conn.close()
    key = "ok" if ok else "err"
    return RedirectResponse(url=f"/shipping?{urlencode({key: msg})}", status_code=303)


@app.get("/shipping/label-pdf/{shipping_id:int}")
def shipping_label_pdf(shipping_id: int):
    """Scarica il PDF etichetta salvato localmente."""
    from fastapi.responses import FileResponse

    from tiktok_shopify_reconcile.gls_labelservice import shipping_labels_dir

    path = shipping_labels_dir() / f"shipping_{shipping_id}.pdf"
    if not path.is_file():
        return RedirectResponse(url="/shipping", status_code=303)
    return FileResponse(path, media_type="application/pdf", filename=path.name)


@app.get("/browse/{table}", response_class=HTMLResponse)
def browse(request: Request, table: str, page: int = 1, page_size: int = 50):
    allowed = {
        "shopify_orders",
        "shopify_order_line_items",
        "tiktok_order_details",
        "tiktok_payments",
        "shopify_payments",
        "shopify_payout_transactions",
        "reconciliation_orders",
        "reconciliation_detail",
        "bank_transactions",
        "paypal_transactions",
        "credit_card_transactions",
        "klarna_settlements",
        "klarna_orders",
        "receipts",
    }
    if table not in allowed:
        return RedirectResponse("/", status_code=302)
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    page = max(1, page)
    page_size = min(200, max(10, page_size))
    offset = (page - 1) * page_size
    query = (request.query_params.get("q") or "").strip()
    bank_id_raw = (request.query_params.get("bank_id") or "").strip()
    bank_id: int | None = None
    if bank_id_raw.isdigit():
        bank_id = int(bank_id_raw)
    if table == "bank_transactions" and bank_id is None and query.isdigit():
        if resolved := _resolve_bank_id_from_numeric_query(db, query):
            qs = {
                "page": str(page),
                "page_size": str(page_size),
                "bank_id": str(resolved),
            }
            return RedirectResponse(
                "/browse/bank_transactions?" + urlencode(append_work_year_query(qs, request)),
                status_code=302,
            )
    if table == "bank_transactions":
        if redir := _bank_canonical_redirect(
            request, page=page, page_size=page_size, query=query, bank_id=bank_id
        ):
            return redir
    if table in BROWSE_FILTER_TABLE_SECTION:
        if redir := _browse_filter_clear_redirect(request, table):
            return redir
        query = saved_browse_query(
            request, section=BROWSE_FILTER_TABLE_SECTION[table], query=query
        )
    shopify_has_next: bool | None = None
    line_items_has_next: bool | None = None
    tiktok_has_next: bool | None = None
    tt_pay_has_next: bool | None = None
    sp_tx_has_next: bool | None = None
    recon_has_next: bool | None = None
    recon_detail_has_next: bool | None = None
    receipts_has_next: bool | None = None
    try:
        year_from, year_to = effective_browse_dates(
            request,
            (request.query_params.get("from_date") or "").strip() or None,
            (request.query_params.get("to_date") or "").strip() or None,
        )
        if table == "bank_transactions":
            bank_from, bank_to, bank_custom = bank_browse_dates(request, section="bank")
            cols, rows = _fetch_bank_transactions_page(
                db,
                limit=page_size,
                offset=offset,
                query=query,
                bank_id=bank_id,
                from_date=bank_from or None,
                to_date=bank_to or None,
            )
        elif table == "paypal_transactions":
            pp_from, pp_to, pp_custom = bank_browse_dates(request, section="paypal")
            cols, rows = _fetch_paypal_transactions_page(
                db,
                limit=page_size,
                offset=offset,
                query=query,
                from_date=pp_from or None,
                to_date=pp_to or None,
            )
        elif table == "credit_card_transactions":
            cc_from, cc_to, cc_custom = bank_browse_dates(request, section="credit_card")
            cols, rows = _fetch_credit_card_transactions_page(
                db,
                limit=page_size,
                offset=offset,
                query=query,
                from_date=cc_from or None,
                to_date=cc_to or None,
            )
        elif table == "klarna_settlements":
            cols, rows = _fetch_klarna_settlements_page(
                db,
                limit=page_size,
                offset=offset,
                query=query,
                from_date=year_from,
                to_date=year_to,
            )
        elif table == "klarna_orders":
            suggested_only = (request.query_params.get("suggested") or "").strip() == "1"
            cols, rows = _fetch_klarna_orders_page(
                db,
                limit=page_size,
                offset=offset,
                query=query,
                filter_suggested=suggested_only,
            )
        elif table == "reconciliation_detail":
            cols, rows, recon_detail_has_next = _fetch_reconciliation_detail_browse(
                db,
                limit=page_size,
                offset=offset,
                from_date=year_from,
                to_date=year_to,
            )
        elif table == "shopify_orders":
            from_date = (request.query_params.get("from_date") or "").strip() or None
            to_date = (request.query_params.get("to_date") or "").strip() or None
            order_q = (request.query_params.get("order_q") or "").strip()
            total_min_raw = (request.query_params.get("total_min") or "").strip()
            total_max_raw = (request.query_params.get("total_max") or "").strip()
            from_date, to_date = effective_browse_dates(request, from_date, to_date)
            t_min = _parse_optional_float(total_min_raw)
            t_max = _parse_optional_float(total_max_raw)
            if t_min is not None and t_max is not None and t_min > t_max:
                t_min, t_max = t_max, t_min
            cols, rows, shopify_has_next = _fetch_shopify_orders_browse(
                db,
                limit=page_size,
                offset=offset,
                from_date=from_date,
                to_date=to_date,
                order_search=order_q or None,
                total_min=t_min,
                total_max=t_max,
                omit_columns=BROWSE_OMIT_COLUMNS,
            )
        elif table == "shopify_order_line_items":
            order_q_li = (request.query_params.get("order_q") or "").strip()
            cols, rows, line_items_has_next = _fetch_shopify_line_items_browse(
                db,
                limit=page_size,
                offset=offset,
                order_search=order_q_li or None,
                omit_columns=BROWSE_OMIT_COLUMNS,
                from_date=year_from,
                to_date=year_to,
            )
        elif table == "tiktok_order_details":
            from_date = (request.query_params.get("from_date") or "").strip() or None
            to_date = (request.query_params.get("to_date") or "").strip() or None
            order_q = (request.query_params.get("order_q") or "").strip()
            total_min_raw = (request.query_params.get("total_min") or "").strip()
            total_max_raw = (request.query_params.get("total_max") or "").strip()
            from_date, to_date = effective_browse_dates(request, from_date, to_date)
            t_min = _parse_optional_float(total_min_raw)
            t_max = _parse_optional_float(total_max_raw)
            if t_min is not None and t_max is not None and t_min > t_max:
                t_min, t_max = t_max, t_min
            cols, rows, tiktok_has_next = _fetch_tiktok_orders_browse(
                db,
                limit=page_size,
                offset=offset,
                from_date=from_date,
                to_date=to_date,
                order_search=order_q or None,
                total_min=t_min,
                total_max=t_max,
                omit_columns=BROWSE_OMIT_COLUMNS,
            )
        elif table == "tiktok_payments":
            order_q_pay = (request.query_params.get("order_q") or "").strip()
            from_date = (request.query_params.get("from_date") or "").strip() or None
            to_date = (request.query_params.get("to_date") or "").strip() or None
            from_date, to_date = effective_browse_dates(request, from_date, to_date)
            cols, rows, tt_pay_has_next = _fetch_tiktok_payments_browse(
                db,
                limit=page_size,
                offset=offset,
                from_date=from_date,
                to_date=to_date,
                order_search=order_q_pay or None,
            )
        elif table == "shopify_payments":
            from_date = (request.query_params.get("from_date") or "").strip() or None
            to_date = (request.query_params.get("to_date") or "").strip() or None
            from_date, to_date = effective_browse_dates(request, from_date, to_date)
            cols, rows, sp_has_next = _fetch_shopify_payments_browse(
                db,
                limit=page_size,
                offset=offset,
                from_date=from_date,
                to_date=to_date,
                omit_columns=BROWSE_OMIT_COLUMNS,
            )
        elif table == "shopify_payout_transactions":
            from_date = (request.query_params.get("from_date") or "").strip() or None
            to_date = (request.query_params.get("to_date") or "").strip() or None
            payout_id_q = (request.query_params.get("payout_id") or "").strip() or None
            order_q_tx = (request.query_params.get("order_q") or "").strip() or None
            from_date, to_date = effective_browse_dates(request, from_date, to_date)
            cols, rows, sp_tx_has_next = _fetch_shopify_payout_transactions_browse(
                db,
                limit=page_size,
                offset=offset,
                from_date=from_date,
                to_date=to_date,
                payout_id=payout_id_q,
                order_q=order_q_tx,
                omit_columns=BROWSE_OMIT_COLUMNS,
            )
        elif table == "reconciliation_orders":
            from_date = (request.query_params.get("from_date") or "").strip() or None
            to_date = (request.query_params.get("to_date") or "").strip() or None
            order_year: int | None = None
            oy_raw = (request.query_params.get("order_year") or "").strip()
            if oy_raw:
                try:
                    y = int(oy_raw)
                    if 1990 <= y <= 2100:
                        order_year = y
                except ValueError:
                    pass
            from_date, to_date = effective_browse_dates(request, from_date, to_date)
            order_year = effective_order_year(request, order_year)
            cols, rows, recon_has_next = _fetch_reconciliation_orders_browse(
                db,
                limit=page_size,
                offset=offset,
                from_date=from_date,
                to_date=to_date,
                order_year=order_year,
            )
        elif table == "receipts":
            regiva_year: int | None = None
            if (
                not browse_skip_work_year_cookie(request)
                and (wy := get_work_year_from_request(request)) is not None
            ):
                regiva_year = wy
            cols, rows, receipts_has_next = _fetch_receipts_browse(
                db,
                limit=page_size,
                offset=offset,
                regiva_year=regiva_year,
            )
        else:
            cols, rows = fetch_table_page(
                db,
                table,
                limit=page_size,
                offset=offset,
                omit_columns=BROWSE_OMIT_COLUMNS,
            )
        if table == "bank_transactions":
            rename_map = {
                "booking_date": "data_contabile",
                "value_date": "data_valuta",
            }
            original_cols = list(cols)
            cols = [rename_map.get(c, c) for c in cols]
            date_indexes = [i for i, c in enumerate(original_cols) if c in {"booking_date", "value_date"}]
            if date_indexes:
                rows = [
                    tuple(_format_iso_date_to_it(cell) if i in date_indexes else cell for i, cell in enumerate(row))
                    for row in rows
                ]
    except Exception as e:
        _log.exception("fetch_table_page failed table=%s", table)
        msg = quote(str(e), safe="")
        return RedirectResponse(url=f"/?err={msg}", status_code=303)
    if table == "bank_transactions":
        bank_from, bank_to, bank_custom = bank_browse_dates(request, section="bank")
        bank_qs: dict[str, str] = {
            "page": str(page),
            "page_size": str(page_size),
            "q": query,
        }
        if bank_id is not None:
            bank_qs["bank_id"] = str(bank_id)
        if bank_custom:
            bank_qs[BANK_APPLY_FILTER_QS] = "1"
            bank_qs["from_date"] = bank_from
            bank_qs["to_date"] = bank_to
        bank_return_url = "/browse/bank_transactions?" + urlencode(
            append_work_year_query(bank_qs, request)
        )
        reset_qs: dict[str, str] = {
            "page": "1",
            "page_size": str(page_size),
            "q": query,
            BROWSE_CLEAR_FILTER_QS: "1",
        }
        bank_reset_url = "/browse/bank_transactions?" + urlencode(
            append_work_year_query(reset_qs, request)
        )
        bank_rows: list[dict[str, object]] = []
        for row in rows:
            rec = dict(zip(cols, row))
            ref = str(rec.get("reconcile_ref") or "")
            order_links = _shopify_order_links_for_bank_row(
                db,
                reconcile_ref=ref,
                shopify_payout_ids=rec.get("shopify_payout_ids"),
                shopify_order_labels=rec.get("shopify_order_labels"),
            )
            bank_rows.append(
                {
                    "progressivo": rec.get("progressivo"),
                    "id": rec.get("id"),
                    "data_contabile": rec.get("data_contabile"),
                    "data_valuta": rec.get("data_valuta"),
                    "statement_period": rec.get("statement_period"),
                    "description": rec.get("description"),
                    "debit": rec.get("debit"),
                    "credit": rec.get("credit"),
                    "shopify_order_labels": rec.get("shopify_order_labels"),
                    "shopify_payout_ids": rec.get("shopify_payout_ids"),
                    "tiktok_payment_ids": rec.get("tiktok_payment_ids"),
                    "tiktok_fee_amount": (
                        round(fee_val, 2)
                        if (fee_val := _parse_amount_eur_like(rec.get("tiktok_fee_amount"))) is not None
                        else None
                    ),
                    "reconcile_ref": ref,
                    "reg_iva": str(rec.get("reg_iva") or ""),
                    "reg_iva_suggested": "",
                    "bonifico_order_suggested": "",
                    "bonifico_order_suggested_detail": "",
                    "goodbarber_order_suggested": "",
                    "goodbarber_order_suggested_detail": "",
                    "shopify_order_links": order_links,
                }
            )
        conn_pn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn_pn)
            _enrich_bank_rows_regiva_suggest(conn_pn, bank_rows)
            _enrich_bank_rows_bonifico_suggest(conn_pn, bank_rows)
            enrich_payment_rows_goodbarber_suggest(conn_pn, bank_rows, channel="bank")
            _enrich_pn_note_links(conn_pn, bank_rows)
        finally:
            conn_pn.close()
        return _browse_filter_response(
            request,
            "bank_transactions.html",
            {
                "rows": bank_rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": len(rows) >= page_size,
                "q": query,
                "bank_id": bank_id,
                "from_date": bank_from,
                "to_date": bank_to,
                "bank_custom_filter": bank_custom,
                "bank_reset_url": bank_reset_url,
                "bank_return_url": bank_return_url,
                "bank_match_msg": unquote(request.query_params.get("bm") or ""),
                "bank_match_err": unquote(request.query_params.get("bme") or ""),
                "bank_regiva_msg": unquote(request.query_params.get("regiva_apply") or ""),
                "bank_regiva_err": unquote(request.query_params.get("regiva_apply_err") or ""),
                "resume_id": _parse_resume_id(request),
            },
            section="bank",
            from_date=bank_from,
            to_date=bank_to,
            custom=bank_custom,
            q=query,
        )
    if table == "paypal_transactions":
        pp_from, pp_to, pp_custom = bank_browse_dates(request, section="paypal")
        pp_qs: dict[str, str] = {
            "page": str(page),
            "page_size": str(page_size),
            "q": query,
        }
        if pp_custom:
            pp_qs[BANK_APPLY_FILTER_QS] = "1"
            pp_qs["from_date"] = pp_from
            pp_qs["to_date"] = pp_to
        paypal_return_url = "/browse/paypal_transactions?" + urlencode(
            append_work_year_query(pp_qs, request)
        )
        pp_reset_url = "/browse/paypal_transactions?" + urlencode(
            append_work_year_query(
                {
                    "page": "1",
                    "page_size": str(page_size),
                    "q": query,
                    BROWSE_CLEAR_FILTER_QS: "1",
                },
                request,
            )
        )
        paypal_rows: list[dict[str, object]] = []
        for row in rows:
            rec = dict(zip(cols, row))
            ref = str(rec.get("reconcile_ref") or "")
            order_links = _shopify_order_links_for_bank_row(
                db,
                reconcile_ref=ref,
                shopify_payout_ids=None,
                shopify_order_labels=rec.get("shopify_order_labels"),
            )
            tariffa, netto = _paypal_tariffa_netto(
                rec.get("credit"), rec.get("debit"), rec.get("fee_amount")
            )
            paypal_rows.append(
                {
                    "progressivo": rec.get("progressivo"),
                    "id": rec.get("id"),
                    "booking_date_iso": str(rec.get("booking_date") or "")[:10],
                    "data_contabile": _format_iso_date_to_it(rec.get("booking_date")),
                    "data_valuta": _format_iso_date_to_it(rec.get("value_date")),
                    "description": rec.get("description"),
                    "debit": rec.get("debit"),
                    "credit": rec.get("credit"),
                    "tariffa": tariffa,
                    "netto": netto,
                    "transaction_event_code": rec.get("transaction_event_code"),
                    "invoice_id": rec.get("invoice_id"),
                    "paypal_transaction_id": rec.get("paypal_transaction_id"),
                    "is_payout_transfer": rec.get("is_payout_transfer"),
                    "shopify_order_labels": rec.get("shopify_order_labels"),
                    "reconcile_ref": ref,
                    "reg_iva": str(rec.get("reg_iva") or ""),
                    "reg_iva_suggested": "",
                    "goodbarber_order_suggested": "",
                    "goodbarber_order_suggested_detail": "",
                    "shopify_order_links": order_links,
                }
            )
        conn_pn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn_pn)
            _enrich_bank_rows_regiva_suggest(conn_pn, paypal_rows)
            enrich_payment_rows_goodbarber_suggest(conn_pn, paypal_rows, channel="paypal")
            _enrich_pn_note_links(conn_pn, paypal_rows)
        finally:
            conn_pn.close()
        return _browse_filter_response(
            request,
            "paypal_transactions.html",
            {
                "rows": paypal_rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": len(rows) >= page_size,
                "q": query,
                "from_date": pp_from,
                "to_date": pp_to,
                "pp_custom_filter": pp_custom,
                "pp_reset_url": pp_reset_url,
                "paypal_return_url": paypal_return_url,
                "paypal_match_msg": unquote(request.query_params.get("pm") or ""),
                "paypal_match_err": unquote(request.query_params.get("pme") or ""),
                "paypal_sync_msg": unquote(request.query_params.get("ppsync") or ""),
                "paypal_sync_err": unquote(request.query_params.get("ppsync_err") or ""),
                "resume_id": _parse_resume_id(request),
            },
            section="paypal",
            from_date=pp_from,
            to_date=pp_to,
            custom=pp_custom,
            q=query,
        )
    if table == "credit_card_transactions":
        cc_from, cc_to, cc_custom = bank_browse_dates(request, section="credit_card")
        cc_qs: dict[str, str] = {
            "page": str(page),
            "page_size": str(page_size),
            "q": query,
        }
        if cc_custom:
            cc_qs[BANK_APPLY_FILTER_QS] = "1"
            cc_qs["from_date"] = cc_from
            cc_qs["to_date"] = cc_to
        cc_reset_url = "/browse/credit_card_transactions?" + urlencode(
            append_work_year_query(
                {
                    "page": "1",
                    "page_size": str(page_size),
                    "q": query,
                    BROWSE_CLEAR_FILTER_QS: "1",
                },
                request,
            )
        )
        cc_rows: list[dict[str, object]] = []
        for row in rows:
            rec = dict(zip(cols, row))
            cc_rows.append(
                {
                    "progressivo": rec.get("progressivo"),
                    "id": rec.get("id"),
                    "operation_date_it": _format_iso_date_to_it(rec.get("operation_date")),
                    "booking_date_it": _format_iso_date_to_it(rec.get("booking_date")),
                    "card_reference": rec.get("card_reference"),
                    "description": rec.get("description"),
                    "amount_eur": rec.get("amount_eur"),
                    "debit": rec.get("debit"),
                    "credit": rec.get("credit"),
                    "currency_original": rec.get("currency_original"),
                    "amount_original": rec.get("amount_original"),
                    "reg_iva": str(rec.get("reg_iva") or ""),
                }
            )
        conn_pn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn_pn)
            _enrich_pn_note_links(conn_pn, cc_rows)
        finally:
            conn_pn.close()
        return _browse_filter_response(
            request,
            "credit_card_transactions.html",
            {
                "rows": cc_rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": len(rows) >= page_size,
                "q": query,
                "from_date": cc_from,
                "to_date": cc_to,
                "cc_custom_filter": cc_custom,
                "cc_reset_url": cc_reset_url,
                "cc_import_msg": unquote(request.query_params.get("ccm") or ""),
                "resume_id": _parse_resume_id(request),
            },
            section="credit_card",
            from_date=cc_from,
            to_date=cc_to,
            custom=cc_custom,
            q=query,
        )
    if table == "klarna_settlements":
        klarna_return_url = "/browse/klarna_settlements?" + urlencode(
            append_work_year_query(
                {"page": page, "page_size": page_size, "q": query},
                request,
            )
        )
        klarna_rows: list[dict[str, object]] = []
        conn_prev = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn_prev)
            for row in rows:
                rec = dict(zip(cols, row))
                ref = str(rec.get("reconcile_ref") or "")
                order_links = _shopify_order_links_for_bank_row(
                    db,
                    reconcile_ref=ref,
                    shopify_payout_ids=None,
                    shopify_order_labels=rec.get("shopify_order_labels"),
                )
                preview, preview_pending = klarna_settlement_shopify_preview(
                    conn_prev, int(rec["id"])
                )
                bank_id = rec.get("bank_transaction_id")
                bank_day = _format_iso_date_to_it(rec.get("bank_booking_date"))
                bank_credit = rec.get("bank_credit")
                bank_label = ""
                if bank_id and bank_day and bank_credit is not None:
                    bank_label = f"{bank_day} · {bank_credit:g} €"
                elif bank_id:
                    bank_label = f"mov. #{bank_id}"
                klarna_rows.append(
                    {
                        **rec,
                        "payout_date_it": _format_iso_date_to_it(rec.get("payout_date")),
                        "shopify_order_links": order_links,
                        "shopify_preview": preview,
                        "shopify_preview_pending": preview_pending,
                        "bank_link": f"/browse/bank_transactions?bank_id={bank_id}" if bank_id else None,
                        "bank_label": bank_label,
                    }
                )
        finally:
            conn_prev.close()
        return templates.TemplateResponse(
            request,
            "klarna_settlements.html",
            {
                "rows": klarna_rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": len(rows) >= page_size,
                "q": query,
                "klarna_return_url": klarna_return_url,
                "klarna_match_msg": unquote(request.query_params.get("km") or ""),
                "klarna_match_err": unquote(request.query_params.get("kme") or ""),
            },
        )
    if table == "klarna_orders":
        suggested_only = (request.query_params.get("suggested") or "").strip() == "1"
        return_qs: dict[str, str] = {
            "page": str(page),
            "page_size": str(page_size),
            "q": query,
        }
        if suggested_only:
            return_qs["suggested"] = "1"
        klarna_orders_return_url = "/browse/klarna_orders?" + urlencode(
            append_work_year_query(return_qs, request)
        )
        order_rows_ui: list[dict[str, object]] = []
        for row in rows:
            rec = dict(zip(cols, row))
            status = str(rec.get("shopify_match_status") or "")
            cand_id = rec.get("shopify_candidate_id")
            linked_id = rec.get("shopify_order_id")
            needs_review = (
                linked_id is None
                and cand_id is not None
                and status in ("suggested", "ambiguous_suggested")
            )
            order_rows_ui.append(
                {
                    **rec,
                    "payout_date_it": _format_iso_date_to_it(rec.get("payout_date")),
                    "needs_review": needs_review,
                    "is_ambiguous": status == "ambiguous_suggested",
                }
            )
        return templates.TemplateResponse(
            request,
            "klarna_orders.html",
            {
                "rows": order_rows_ui,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": len(rows) >= page_size,
                "q": query,
                "suggested_only": suggested_only,
                "klarna_orders_return_url": klarna_orders_return_url,
                "klarna_match_msg": unquote(request.query_params.get("km") or ""),
                "klarna_match_err": unquote(request.query_params.get("kme") or ""),
            },
        )
    if table == "reconciliation_detail":
        filter_qs = urlencode(
            append_work_year_query({"page_size": str(page_size)}, request)
        )
        return templates.TemplateResponse(
            request,
            "browse.html",
            {
                "table": table,
                "columns": cols,
                "rows": rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": recon_detail_has_next if recon_detail_has_next is not None else False,
                "filter_qs": filter_qs,
                "column_labels": browse_column_labels(table, cols),
            },
        )
    if table == "receipts":
        filter_qs = urlencode(
            append_work_year_query({"page_size": str(page_size)}, request)
        )
        return templates.TemplateResponse(
            request,
            "browse.html",
            {
                "table": table,
                "columns": cols,
                "rows": rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": receipts_has_next if receipts_has_next is not None else False,
                "filter_qs": filter_qs,
                "column_labels": browse_column_labels(table, cols),
            },
        )
    if table == "shopify_orders":
        from_date_q, to_date_q = _display_browse_dates(request)
        order_q = (request.query_params.get("order_q") or "").strip()
        total_min_q = (request.query_params.get("total_min") or "").strip()
        total_max_q = (request.query_params.get("total_max") or "").strip()
        fp: dict[str, str] = {"page_size": str(page_size)}
        if from_date_q:
            fp["from_date"] = from_date_q
        if to_date_q:
            fp["to_date"] = to_date_q
        if order_q:
            fp["order_q"] = order_q
        if total_min_q:
            fp["total_min"] = total_min_q
        if total_max_q:
            fp["total_max"] = total_max_q
        shopify_filter_qs = urlencode(fp)
        has_filters = bool(
            from_date_q or to_date_q or order_q or total_min_q or total_max_q
        )
        return templates.TemplateResponse(
            request,
            "shopify_orders_browse.html",
            {
                "columns": cols,
                "rows": rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": shopify_has_next if shopify_has_next is not None else False,
                "from_date": from_date_q,
                "to_date": to_date_q,
                "order_q": order_q,
                "total_min": total_min_q,
                "total_max": total_max_q,
                "shopify_filter_qs": shopify_filter_qs,
                "has_filters": has_filters,
                "flash_ssync": unquote(request.query_params.get("ssync") or ""),
                "flash_ssync_err": unquote(request.query_params.get("ssync_err") or ""),
            },
        )
    if table == "shopify_order_line_items":
        order_q_li = (request.query_params.get("order_q") or "").strip()
        fp_li: dict[str, str] = {"page_size": str(page_size)}
        if order_q_li:
            fp_li["order_q"] = order_q_li
        line_filter_qs = urlencode(fp_li)
        has_li_filters = bool(order_q_li)
        return templates.TemplateResponse(
            request,
            "shopify_line_items_browse.html",
            {
                "columns": cols,
                "rows": rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": line_items_has_next if line_items_has_next is not None else False,
                "order_q": order_q_li,
                "line_filter_qs": line_filter_qs,
                "has_filters": has_li_filters,
            },
        )
    if table == "tiktok_order_details":
        from_date_q, to_date_q = _display_browse_dates(request)
        order_q = (request.query_params.get("order_q") or "").strip()
        total_min_q = (request.query_params.get("total_min") or "").strip()
        total_max_q = (request.query_params.get("total_max") or "").strip()
        fp_tt: dict[str, str] = {"page_size": str(page_size)}
        if from_date_q:
            fp_tt["from_date"] = from_date_q
        if to_date_q:
            fp_tt["to_date"] = to_date_q
        if order_q:
            fp_tt["order_q"] = order_q
        if total_min_q:
            fp_tt["total_min"] = total_min_q
        if total_max_q:
            fp_tt["total_max"] = total_max_q
        tiktok_filter_qs = urlencode(fp_tt)
        has_tt_filters = bool(
            from_date_q or to_date_q or order_q or total_min_q or total_max_q
        )
        return templates.TemplateResponse(
            request,
            "tiktok_order_details_browse.html",
            {
                "columns": cols,
                "rows": rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": tiktok_has_next if tiktok_has_next is not None else False,
                "from_date": from_date_q,
                "to_date": to_date_q,
                "order_q": order_q,
                "total_min": total_min_q,
                "total_max": total_max_q,
                "tiktok_filter_qs": tiktok_filter_qs,
                "has_filters": has_tt_filters,
            },
        )
    if table == "tiktok_payments":
        order_q_pay = (request.query_params.get("order_q") or "").strip()
        from_date_q, to_date_q = _display_browse_dates(request)
        fp_pay: dict[str, str] = {"page_size": str(page_size)}
        if order_q_pay:
            fp_pay["order_q"] = order_q_pay
        if from_date_q:
            fp_pay["from_date"] = from_date_q
        if to_date_q:
            fp_pay["to_date"] = to_date_q
        pay_filter_qs = urlencode(fp_pay)
        has_pay_filters = bool(order_q_pay or from_date_q or to_date_q)
        return templates.TemplateResponse(
            request,
            "tiktok_payments_browse.html",
            {
                "columns": cols,
                "rows": rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": tt_pay_has_next if tt_pay_has_next is not None else False,
                "order_q": order_q_pay,
                "from_date": from_date_q,
                "to_date": to_date_q,
                "pay_filter_qs": pay_filter_qs,
                "has_filters": has_pay_filters,
            },
        )
    if table == "shopify_payments":
        from_date_q, to_date_q = _display_browse_dates(request)
        fp_sp: dict[str, str] = {"page_size": str(page_size)}
        if from_date_q:
            fp_sp["from_date"] = from_date_q
        if to_date_q:
            fp_sp["to_date"] = to_date_q
        sp_filter_qs = urlencode(fp_sp)
        has_sp_filters = bool(from_date_q or to_date_q)
        return templates.TemplateResponse(
            request,
            "shopify_payments_browse.html",
            {
                "columns": cols,
                "rows": rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": sp_has_next if sp_has_next is not None else False,
                "from_date": from_date_q,
                "to_date": to_date_q,
                "sp_filter_qs": sp_filter_qs,
                "has_filters": has_sp_filters,
                "column_labels": browse_column_labels("shopify_payments", cols),
                "flash_spsync": unquote(request.query_params.get("spsync") or ""),
                "flash_spsync_err": unquote(request.query_params.get("spsync_err") or ""),
            },
        )
    if table == "shopify_payout_transactions":
        from_date_q, to_date_q = _display_browse_dates(request)
        payout_id_q = (request.query_params.get("payout_id") or "").strip()
        order_q_tx = (request.query_params.get("order_q") or "").strip()
        fp_tx: dict[str, str] = {"page_size": str(page_size)}
        if from_date_q:
            fp_tx["from_date"] = from_date_q
        if to_date_q:
            fp_tx["to_date"] = to_date_q
        if payout_id_q:
            fp_tx["payout_id"] = payout_id_q
        if order_q_tx:
            fp_tx["order_q"] = order_q_tx
        tx_filter_qs = urlencode(fp_tx)
        has_tx_filters = bool(from_date_q or to_date_q or payout_id_q or order_q_tx)
        return templates.TemplateResponse(
            request,
            "shopify_payout_transactions_browse.html",
            {
                "columns": cols,
                "rows": rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": sp_tx_has_next if sp_tx_has_next is not None else False,
                "from_date": from_date_q,
                "to_date": to_date_q,
                "payout_id": payout_id_q,
                "order_q": order_q_tx,
                "tx_filter_qs": tx_filter_qs,
                "has_filters": has_tx_filters,
                "column_labels": browse_column_labels(table, cols),
            },
        )
    if table == "reconciliation_orders":
        from_date_q, to_date_q = _display_browse_dates(request)
        order_year: int | None = None
        oy_raw = (request.query_params.get("order_year") or "").strip()
        if oy_raw:
            try:
                y = int(oy_raw)
                if 1990 <= y <= 2100:
                    order_year = y
            except ValueError:
                pass
        order_year = effective_order_year(request, order_year)
        order_year_q = str(order_year) if order_year is not None else ""
        fp2: dict[str, str] = {"page_size": str(page_size)}
        if from_date_q:
            fp2["from_date"] = from_date_q
        if to_date_q:
            fp2["to_date"] = to_date_q
        if order_year_q:
            fp2["order_year"] = order_year_q
        recon_filter_qs = urlencode(fp2)
        has_recon_filters = bool(from_date_q or to_date_q or order_year_q)
        return templates.TemplateResponse(
            request,
            "reconciliation_orders_browse.html",
            {
                "columns": cols,
                "rows": rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": recon_has_next if recon_has_next is not None else False,
                "from_date": from_date_q,
                "to_date": to_date_q,
                "order_year": order_year_q,
                "recon_filter_qs": recon_filter_qs,
                "has_filters": has_recon_filters,
            },
        )
    filter_qs = urlencode(append_work_year_query({"page_size": str(page_size)}, request))
    return templates.TemplateResponse(
        request,
        "browse.html",
        {
            "table": table,
            "columns": cols,
            "rows": rows,
            "page": page,
            "page_size": page_size,
            "has_prev": page > 1,
            "has_next": len(rows) >= page_size,
            "filter_qs": filter_qs,
            "column_labels": browse_column_labels(table, cols),
        },
    )


@app.post("/credit-card/update-refs-bulk")
async def credit_card_update_refs_bulk(request: Request):
    form = await request.form()
    page = max(1, int(form.get("page") or 1))
    page_size = min(200, max(10, int(form.get("page_size") or 50)))
    q = str(form.get("q") or "")
    from_date = normalize_browse_date(str(form.get("from_date") or "").strip()) or ""
    to_date = normalize_browse_date(str(form.get("to_date") or "").strip()) or ""
    apply_filter = str(form.get("apply_filter") or "").strip()
    db = _db_path()
    if db.exists():
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            regiva_saves: list[tuple[int, str]] = []
            for key, value in form.items():
                if not isinstance(key, str):
                    continue
                val = str(value).strip() if value is not None else ""
                if key.startswith("regiva_"):
                    try:
                        tx_id = int(key[7:])
                    except ValueError:
                        continue
                    conn.execute(
                        "UPDATE credit_card_transactions SET reg_iva = ? WHERE id = ?",
                        (val or None, tx_id),
                    )
                    regiva_saves.append((tx_id, val))
            if regiva_saves:
                update_bookmark_from_regiva_saves(
                    conn, source=SOURCE_CREDIT_CARD, saves=regiva_saves
                )
            conn.commit()
        finally:
            conn.close()
    q_enc = quote(q, safe="")
    qs: dict[str, str] = {
        "page": str(page),
        "page_size": str(page_size),
        "q": q_enc,
    }
    if apply_filter == "1" and (from_date or to_date):
        qs[BANK_APPLY_FILTER_QS] = "1"
        if from_date:
            qs["from_date"] = from_date
        if to_date:
            qs["to_date"] = to_date
    return RedirectResponse(
        url=_bulk_save_redirect_url(
            request,
            form,
            "/browse/credit_card_transactions?" + urlencode(qs),
        ),
        status_code=303,
    )


@app.post("/paypal/update-refs-bulk")
async def paypal_update_refs_bulk(request: Request):
    form = await request.form()
    page = max(1, int(form.get("page") or 1))
    page_size = min(200, max(10, int(form.get("page_size") or 50)))
    q = str(form.get("q") or "")
    from_date = str(form.get("from_date") or "").strip()
    to_date = str(form.get("to_date") or "").strip()
    apply_filter = str(form.get("apply_filter") or "").strip()
    db = _db_path()
    if db.exists():
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            regiva_saves: list[tuple[int, str]] = []
            for key, value in form.items():
                if not isinstance(key, str) or not key.startswith("regiva_"):
                    continue
                try:
                    tx_id = int(key[7:])
                except ValueError:
                    continue
                val = str(value).strip() if value is not None else ""
                conn.execute(
                    "UPDATE paypal_transactions SET reg_iva = ? WHERE id = ?",
                    (val or None, tx_id),
                )
                regiva_saves.append((tx_id, val))
            if regiva_saves:
                update_bookmark_from_regiva_saves(
                    conn, source=SOURCE_PAYPAL, saves=regiva_saves
                )
            conn.commit()
        finally:
            conn.close()
    q_enc = quote(q, safe="")
    qs: dict[str, str] = {
        "page": str(page),
        "page_size": str(page_size),
        "q": q_enc,
    }
    if apply_filter == "1" and (from_date or to_date):
        qs[BANK_APPLY_FILTER_QS] = "1"
        if from_date:
            qs["from_date"] = from_date
        if to_date:
            qs["to_date"] = to_date
    return RedirectResponse(
        url=_bulk_save_redirect_url(
            request,
            form,
            "/browse/paypal_transactions?" + urlencode(qs),
        ),
        status_code=303,
    )


@app.post("/bank/update-refs-bulk")
async def bank_update_refs_bulk(request: Request):
    form = await request.form()
    page = max(1, int(form.get("page") or 1))
    page_size = min(200, max(10, int(form.get("page_size") or 50)))
    q = str(form.get("q") or "")
    from_date = str(form.get("from_date") or "").strip()
    to_date = str(form.get("to_date") or "").strip()
    db = _db_path()
    if db.exists():
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            regiva_saves: list[tuple[int, str]] = []
            for key, value in form.items():
                if not isinstance(key, str):
                    continue
                val = str(value).strip() if value is not None else ""
                if key.startswith("ref_"):
                    try:
                        tx_id = int(key[4:])
                    except ValueError:
                        continue
                    conn.execute(
                        "UPDATE bank_transactions SET reconcile_ref = ? WHERE id = ?",
                        (val or None, tx_id),
                    )
                elif key.startswith("regiva_"):
                    try:
                        tx_id = int(key[7:])
                    except ValueError:
                        continue
                    conn.execute(
                        "UPDATE bank_transactions SET reg_iva = ? WHERE id = ?",
                        (val or None, tx_id),
                    )
                    regiva_saves.append((tx_id, val))
            if regiva_saves:
                update_bookmark_from_regiva_saves(
                    conn, source=SOURCE_BANK, saves=regiva_saves
                )
            conn.commit()
        finally:
            conn.close()
    qs: dict[str, str] = {
        "page": str(page),
        "page_size": str(page_size),
        "q": q,
    }
    if from_date:
        qs["from_date"] = from_date
    if to_date:
        qs["to_date"] = to_date
    qs[BANK_APPLY_FILTER_QS] = "1"
    return RedirectResponse(
        url=_bulk_save_redirect_url(
            request,
            form,
            "/browse/bank_transactions?"
            + urlencode(append_work_year_query(qs, request)),
        ),
        status_code=303,
    )


@app.get("/bank/print", response_class=HTMLResponse)
def bank_print(request: Request, q: str = ""):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    bank_from, bank_to, _ = bank_browse_dates(request, section="bank")
    raw_rows = _fetch_bank_transactions_print(
        db,
        query=q.strip(),
        from_date=bank_from or None,
        to_date=bank_to or None,
    )
    rows: list[dict[str, object]] = []
    for r in raw_rows:
        ref = str(r["reconcile_ref"] or "")
        order_links = _shopify_order_links_for_bank_row(
            db,
            reconcile_ref=ref,
            shopify_payout_ids=r["shopify_payout_ids"],
            shopify_order_labels=r["shopify_order_labels"],
        )
        rows.append(
            {
                "progressivo": r["progressivo"],
                "data_contabile": _format_iso_date_to_it(r["booking_date"]),
                "data_valuta": _format_iso_date_to_it(r["value_date"]),
                "statement_period": r["statement_period"],
                "description": r["description"],
                "debit": r["debit"],
                "credit": r["credit"],
                "shopify_order_labels": r["shopify_order_labels"],
                "shopify_payout_ids": r["shopify_payout_ids"],
                "tiktok_payment_ids": r["tiktok_payment_ids"],
                "tiktok_fee_amount": (
                    round(fee_val, 2)
                    if (fee_val := _parse_amount_eur_like(r["tiktok_fee_amount"])) is not None
                    else None
                ),
                "reconcile_ref": ref,
                "reg_iva": str(r["reg_iva"] or ""),
                "shopify_order_links": order_links,
            }
        )
    return templates.TemplateResponse(
        request,
        "bank_print.html",
        {
            "rows": rows,
            "q": q.strip(),
            "generated_at": datetime.now().strftime("%d/%m/%Y %H:%M"),
        },
    )


def _pn_notes_redirect_qs(
    *,
    note_dates: list[str] | None = None,
    from_date: str = "",
    to_date: str = "",
    status: str = "all",
    q: str = "",
    ok: str = "",
    err: str = "",
    apply_filter: str = "1",
) -> dict[str, str]:
    """URL di ritorno: dopo creazione allinea l'anno al campo Data della nota."""
    fd, td = (from_date or "").strip(), (to_date or "").strip()
    if note_dates:
        iso_dates = [d.strip()[:10] for d in note_dates if d and len(d.strip()) >= 4]
        if iso_dates:
            years = sorted({int(d[:4]) for d in iso_dates})
            fd = f"{years[0]:04d}-01-01"
            td = f"{years[-1]:04d}-12-31"
    qs: dict[str, str] = {
        "apply_filter": (apply_filter or "1").strip() or "1",
        "status": status or "all",
    }
    if fd:
        qs["from_date"] = fd
    if td:
        qs["to_date"] = td
    if q.strip():
        qs["q"] = q.strip()
    if ok:
        qs["ok"] = ok
    if err:
        qs["err"] = err
    return qs


def _pn_notes_redirect_url(**kwargs: object) -> str:
    return "/note-pn?" + urlencode(_pn_notes_redirect_qs(**kwargs))  # type: ignore[arg-type]


def _pn_notes_list_url(request: Request, **extra: str) -> str:
    qs = _pn_notes_redirect_qs(
        from_date=extra.get("from_date") or (request.query_params.get("from_date") or ""),
        to_date=extra.get("to_date") or (request.query_params.get("to_date") or ""),
        status=extra.get("status") or (request.query_params.get("status") or "all"),
        q=extra.get("q") or (request.query_params.get("q") or ""),
        ok=extra.get("ok", ""),
        err=extra.get("err", ""),
    )
    for key, val in extra.items():
        if val and key not in qs:
            qs[key] = val
    return "/note-pn?" + urlencode(qs)


def _pn_notes_dates(request: Request) -> tuple[str, str, bool]:
    raw_from = (request.query_params.get("from_date") or "").strip()
    raw_to = (request.query_params.get("to_date") or "").strip()
    apply = (request.query_params.get(BANK_APPLY_FILTER_QS) or "").strip() == "1"

    if browse_skip_work_year_cookie(request):
        return raw_from or "", raw_to or "", apply and bool(raw_from or raw_to)

    # Con Filtra attivo e date in URL: rispetta il range (es. redirect dopo «Aggiungi»).
    if apply and raw_from and raw_to:
        wy = get_work_year_from_request(request)
        custom = wy is None or (raw_from, raw_to) != work_year_bounds(wy)
        return raw_from, raw_to, custom

    fd, td = effective_browse_dates(
        request,
        raw_from or None,
        raw_to or None,
    )
    return fd or "", td or "", False


def _format_pn_amount_display(val: object) -> str:
    if val is None:
        return ""
    try:
        f = float(val)
        if f == int(f):
            return str(int(f))
        return f"{f:.2f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return str(val)


async def _read_pn_upload(form, key: str) -> PnNoteUpload | None:
    item = form.get(key)
    if item is None:
        return None
    fname = str(getattr(item, "filename", None) or "").strip()
    if not fname:
        return None
    read_fn = getattr(item, "read", None)
    if read_fn is None:
        return None
    data = await read_fn()
    if not data:
        return None
    return PnNoteUpload(
        original_name=fname,
        content=data,
        mime_type=str(getattr(item, "content_type", None) or "") or None,
    )


def _pn_notes_filter_qs_dict(
    *,
    from_date: str = "",
    to_date: str = "",
    status: str = "all",
    q: str = "",
) -> dict[str, str]:
    qs: dict[str, str] = {"apply_filter": "1", "status": (status or "all").strip() or "all"}
    fd = (from_date or "").strip()
    td = (to_date or "").strip()
    if fd:
        qs["from_date"] = fd
    if td:
        qs["to_date"] = td
    qq = (q or "").strip()
    if qq:
        qs["q"] = qq
    return qs


def _pn_notes_filter_qs_from_request(request: Request) -> dict[str, str]:
    return _pn_notes_filter_qs_dict(
        from_date=(request.query_params.get("from_date") or "").strip(),
        to_date=(request.query_params.get("to_date") or "").strip(),
        status=(request.query_params.get("status") or "all").strip(),
        q=(request.query_params.get("q") or "").strip(),
    )


def _pn_notes_return_qs_from_form(form) -> dict[str, str]:
    qs: dict[str, str] = {}
    for key in form.keys():
        if isinstance(key, str) and key.startswith("_ret_"):
            val = str(form.get(key) or "").strip()
            if val:
                qs[key[5:]] = val
    if "apply_filter" not in qs:
        qs["apply_filter"] = "1"
    if "status" not in qs:
        qs["status"] = "all"
    return qs


def _pn_note_for_template(row: dict) -> dict[str, object]:
    src = str(row.get("statement_source") or "").strip()
    if src and src in STATEMENT_LABELS:
        label = STATEMENT_LABELS[src]
    elif src:
        label = src
    else:
        label = "—"
    nd = str(row.get("note_date") or "")
    return {
        "id": row["id"],
        "note_date": nd,
        "note_date_it": _format_iso_date_to_it(nd) if nd else "",
        "amount_display": _format_pn_amount_display(row.get("amount")),
        "statement_source": src,
        "statement_label": label,
        "reg_pn": row.get("reg_pn") or "",
        "notes": row.get("notes") or "",
        "resolved": bool(row.get("resolved")),
        "attachment_original_name": row.get("attachment_original_name") or "",
    }


def _pn_notes_rows_for_template(raw_rows: list[dict]) -> list[dict[str, object]]:
    return [_pn_note_for_template(row) for row in raw_rows]


def _order_labels_for_bank_regiva_suggest(
    conn: sqlite3.Connection,
    row: dict[str, object],
) -> list[str]:
    """Etichette ordine per suggerimento reg IVA (DB + ordini collegati / payout SP:)."""
    labels = effective_order_labels(
        row.get("shopify_order_labels"),
        row.get("order_label"),
    )
    if not labels:
        link_labels = [
            str(lbl).strip()
            for _oid, lbl in (row.get("shopify_order_links") or [])
            if str(lbl or "").strip()
        ]
        if link_labels:
            labels = link_labels
    payout_ids = _payout_ids_for_bank_order_links(
        str(row.get("reconcile_ref") or ""),
        row.get("shopify_payout_ids"),
    )
    if not payout_ids:
        return labels
    payout_text = _shopify_order_labels_from_payout_ids(conn, payout_ids) or ""
    payout_labels = effective_order_labels(payout_text, None)
    if not payout_labels:
        return labels
    seen = set(labels)
    merged = list(labels)
    for pl in payout_labels:
        if pl not in seen:
            merged.append(pl)
            seen.add(pl)
    return merged


def _enrich_bank_rows_regiva_suggest(
    conn: sqlite3.Connection,
    rows: list[dict[str, object]],
) -> None:
    """Suggerisce reg IVA da indice ricevute; colonna ordini resta sempre l'ordine Shopify."""
    for row in rows:
        order_lbls = _order_labels_for_bank_regiva_suggest(conn, row)
        if order_lbls:
            row["shopify_order_labels"] = "|".join(order_lbls)
        if not str(row.get("reg_iva") or "").strip():
            suggested = suggest_regiva_for_bank_row(
                conn,
                reconcile_ref=row.get("reconcile_ref"),
                shopify_order_labels=row.get("shopify_order_labels"),
                order_label=row.get("order_label"),
            )
            if suggested:
                row["reg_iva_suggested"] = suggested


def _bank_row_unmatched_for_bonifico(row: dict[str, object]) -> bool:
    if str(row.get("shopify_order_labels") or "").strip():
        return False
    ref = str(row.get("reconcile_ref") or "").strip()
    if "SH:" in ref:
        return False
    try:
        credit = float(row.get("credit") or 0)
    except (TypeError, ValueError):
        return False
    return credit > 0 and is_private_incoming_bonifico(row.get("description"))


def _enrich_bank_rows_bonifico_suggest(
    conn: sqlite3.Connection,
    rows: list[dict[str, object]],
) -> None:
    """Suggerisce ordini Shopify per bonifici privati non abbinate (solo UI)."""
    for row in rows:
        row.setdefault("bonifico_order_suggested", "")
        row.setdefault("bonifico_order_suggested_detail", "")
        if not _bank_row_unmatched_for_bonifico(row):
            continue
        candidates = suggest_shopify_orders_for_bonifico(
            conn,
            credit=row.get("credit"),
            booking_date=row.get("data_contabile") or row.get("booking_date"),
            description=row.get("description"),
        )
        text = format_bonifico_order_suggestion(candidates)
        if text:
            row["bonifico_order_suggested"] = text
            reg_s = regiva_suggest_for_bonifico_candidates(conn, candidates)
            if (
                reg_s
                and not str(row.get("reg_iva") or "").strip()
                and not str(row.get("reg_iva_suggested") or "").strip()
            ):
                row["reg_iva_suggested"] = reg_s
            row["bonifico_order_suggested_detail"] = bonifico_suggestion_detail(
                candidates,
                payer=extract_bonifico_payer_name(row.get("description")),
                regiva_display=reg_s or "",
            )


def _enrich_pn_note_links(conn: sqlite3.Connection, rows: list[dict[str, object]]) -> None:
    reg_map = pn_note_ids_by_reg(conn, [str(r.get("reg_iva") or "") for r in rows])
    for row in rows:
        reg = str(row.get("reg_iva") or "").strip()
        row["pn_note_id"] = reg_map.get(reg)


@app.get("/note-pn/{note_id:int}/modal", response_class=HTMLResponse)
def pn_note_modal_fragment(request: Request, note_id: int):
    """Fragmento HTML per modale (banca / carta / PayPal)."""
    db = _db_path()
    if not db.exists():
        return HTMLResponse("<p class=\"err\">Database non disponibile.</p>", status_code=404)
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        row = get_pn_note(conn, note_id)
    finally:
        conn.close()
    if not row:
        return HTMLResponse("<p class=\"err\">Nota non trovata.</p>", status_code=404)
    note = _pn_note_for_template(row)
    note["has_attachment"] = bool(row.get("attachment_original_name"))
    return templates.TemplateResponse(
        request,
        "pn_note_modal_fragment.html",
        {"note": note},
    )


@app.get("/note-pn", response_class=HTMLResponse)
def pn_notes_page(request: Request):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    from_date, to_date, pn_custom = _pn_notes_dates(request)
    q = (request.query_params.get("q") or "").strip()
    status_filter = (request.query_params.get("status") or "all").strip()
    if status_filter not in ("open", "all", "done"):
        status_filter = "all"
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        raw_rows = list_pn_notes(
            conn,
            from_date=from_date or None,
            to_date=to_date or None,
            resolved=status_filter,
            query=q,
        )
        total_in_db = int(
            conn.execute("SELECT COUNT(*) FROM pn_notes").fetchone()[0]
        )
    finally:
        conn.close()
    reset_qs: dict[str, str] = {"status": status_filter, "q": q}
    wy = get_work_year_from_request(request)
    if wy is not None:
        fd_reset, td_reset = work_year_bounds(wy)
        reset_qs["from_date"] = fd_reset
        reset_qs["to_date"] = td_reset
    pn_reset_url = "/note-pn?" + urlencode(reset_qs)
    today = date.today().isoformat()
    filter_qs = urlencode(
        _pn_notes_filter_qs_dict(
            from_date=from_date,
            to_date=to_date,
            status=status_filter,
            q=q,
        )
    )
    return templates.TemplateResponse(
        request,
        "pn_notes.html",
        {
            "rows": _pn_notes_rows_for_template(raw_rows),
            "from_date": from_date,
            "to_date": to_date,
            "pn_custom_filter": pn_custom,
            "pn_reset_url": pn_reset_url,
            "filter_qs": filter_qs,
            "q": q,
            "status_filter": status_filter,
            "statement_choices": list(STATEMENT_LABELS.items()),
            "today_iso": today,
            "flash_ok": unquote(request.query_params.get("ok") or ""),
            "flash_err": unquote(request.query_params.get("err") or ""),
            "hidden_notes_count": max(0, total_in_db - len(raw_rows)),
            "total_notes_count": total_in_db,
        },
    )


@app.post("/note-pn/create")
async def pn_notes_create(request: Request):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    form = await request.form(max_part_size=PN_MAX_ATTACHMENT_BYTES + (512 * 1024))
    try:
        amount, _ = parse_amount_field(str(form.get("amount") or ""))
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            note_id = create_pn_note(
                conn,
                note_date=str(form.get("note_date") or ""),
                amount=amount,
                statement_source=str(form.get("statement_source") or "") or None,
                reg_pn=str(form.get("reg_pn") or ""),
                notes=str(form.get("notes") or ""),
            )
            upload = await _read_pn_upload(form, "attachment")
            if upload:
                save_pn_note_attachment(conn, note_id, _data_dir(), upload)
            conn.commit()
        finally:
            conn.close()
        msg = "Nota aggiunta."
        err = ""
        note_date = str(form.get("note_date") or "")[:10]
    except ValueError as e:
        msg = ""
        err = str(e)
        note_date = ""
    except Exception as e:
        _log.exception("Errore creazione nota PN")
        msg = ""
        err = f"Errore: {e}"
        note_date = ""
    if msg and note_date:
        url = _pn_notes_redirect_url(note_dates=[note_date], ok=msg, err=err)
    else:
        url = _pn_notes_list_url(request, ok=msg, err=err)
    return RedirectResponse(url=url, status_code=303)


@app.post("/note-pn/update-bulk")
async def pn_notes_update_bulk(request: Request):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    from_date = str(form.get("from_date") or "").strip()
    to_date = str(form.get("to_date") or "").strip()
    status = str(form.get("status") or "open").strip() or "open"
    q = str(form.get("q") or "")
    note_dates: list[str] = []
    err = ""
    try:
        note_ids: set[int] = set()
        for key in form.keys():
            if not isinstance(key, str):
                continue
            for prefix in (
                "note_date_",
                "amount_",
                "statement_source_",
                "reg_pn_",
                "notes_",
                "resolved_",
            ):
                if key.startswith(prefix):
                    try:
                        note_ids.add(int(key[len(prefix) :]))
                    except ValueError:
                        pass
                    break
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            for note_id in sorted(note_ids):
                if not get_pn_note(conn, note_id):
                    continue
                amount, amount_set = parse_amount_field(
                    str(form.get(f"amount_{note_id}") or "")
                )
                resolved = str(form.get(f"resolved_{note_id}") or "").strip() == "1"
                note_date = str(form.get(f"note_date_{note_id}") or "")
                update_pn_note(
                    conn,
                    note_id,
                    note_date=note_date,
                    amount=amount,
                    amount_set=amount_set,
                    statement_source=str(form.get(f"statement_source_{note_id}") or "")
                    or None,
                    source_set=True,
                    reg_pn=str(form.get(f"reg_pn_{note_id}") or ""),
                    notes=str(form.get(f"notes_{note_id}") or ""),
                    resolved=resolved,
                )
                if note_date:
                    note_dates.append(note_date[:10])
            conn.commit()
        finally:
            conn.close()
        msg = "Note salvate."
    except ValueError as e:
        msg = ""
        err = str(e)
    except Exception as e:
        _log.exception("Errore salvataggio bulk note PN")
        msg = ""
        err = f"Errore: {e}"
    return RedirectResponse(
        url=_redirect_after_form_save(
            request,
            form,
            _pn_notes_redirect_url(
                note_dates=note_dates or None,
                from_date=from_date,
                to_date=to_date,
                status=status,
                q=q,
            ),
            ok=msg,
            err=err,
        ),
        status_code=303,
    )


@app.get("/note-pn/{note_id:int}", response_class=HTMLResponse)
def pn_notes_edit(request: Request, note_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        row = get_pn_note(conn, note_id)
    finally:
        conn.close()
    if not row:
        return RedirectResponse(
            url=_pn_notes_redirect_url(
                **_pn_notes_filter_qs_from_request(request),
                err="Nota non trovata.",
            ),
            status_code=303,
        )
    return_qs = _pn_notes_filter_qs_from_request(request)
    return templates.TemplateResponse(
        request,
        "pn_notes_edit.html",
        {
            "note": _pn_note_for_template(row),
            "statement_choices": list(STATEMENT_LABELS.items()),
            "return_qs": return_qs,
            "return_url": "/note-pn?" + urlencode(return_qs),
            "flash_ok": unquote(request.query_params.get("ok") or ""),
            "flash_err": unquote(request.query_params.get("err") or ""),
        },
    )


@app.post("/note-pn/{note_id:int}/update")
async def pn_notes_update(note_id: int, request: Request):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    form = await request.form(max_part_size=PN_MAX_ATTACHMENT_BYTES + (512 * 1024))
    return_qs = _pn_notes_return_qs_from_form(form)
    storage = _data_dir()
    try:
        amount, amount_set = parse_amount_field(str(form.get("amount") or ""))
        resolved = str(form.get("resolved") or "").strip() == "1"
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            if not get_pn_note(conn, note_id):
                raise ValueError("Nota non trovata.")
            update_pn_note(
                conn,
                note_id,
                note_date=str(form.get("note_date") or ""),
                amount=amount,
                amount_set=amount_set,
                statement_source=str(form.get("statement_source") or "") or None,
                source_set=True,
                reg_pn=str(form.get("reg_pn") or ""),
                notes=str(form.get("notes") or ""),
                resolved=resolved,
            )
            if str(form.get("clear_file") or "").strip() == "1":
                clear_pn_note_attachment(conn, note_id, storage)
            upload = await _read_pn_upload(form, "attachment")
            if upload:
                save_pn_note_attachment(conn, note_id, storage, upload)
            conn.commit()
            note_date = str(form.get("note_date") or "")[:10]
        finally:
            conn.close()
        return RedirectResponse(
            url=_redirect_after_form_save(
                request,
                form,
                _pn_notes_redirect_url(
                    note_dates=[note_date] if note_date else None,
                    **return_qs,
                ),
                ok="Nota salvata.",
            ),
            status_code=303,
        )
    except ValueError as e:
        err = str(e)
    except Exception as e:
        _log.exception("Errore aggiornamento nota PN %s", note_id)
        err = f"Errore: {e}"
    edit_qs = dict(return_qs)
    edit_qs["err"] = err
    return RedirectResponse(
        url=f"/note-pn/{note_id}?" + urlencode(edit_qs),
        status_code=303,
    )


@app.post("/note-pn/{note_id:int}/delete")
async def pn_notes_delete(note_id: int, request: Request):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    return_qs = _pn_notes_return_qs_from_form(form)
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        delete_pn_note(conn, note_id, _data_dir())
        conn.commit()
    finally:
        conn.close()
    qs = dict(return_qs)
    qs["ok"] = "Nota eliminata."
    return RedirectResponse(
        url="/note-pn?" + urlencode(qs),
        status_code=303,
    )


@app.get("/note-pn/attachment/{note_id:int}")
def pn_notes_attachment(note_id: int, download: int = 0):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        row = get_pn_note(conn, note_id)
    finally:
        conn.close()
    if not row:
        return RedirectResponse(
            url=f"/note-pn?{urlencode({'err': 'Allegato non trovato.'})}",
            status_code=303,
        )
    path = pn_note_attachment_path(_data_dir(), row)
    if not path or not path.is_file():
        return RedirectResponse(
            url=f"/note-pn?{urlencode({'err': 'File mancante su disco.'})}",
            status_code=303,
        )
    media = row.get("attachment_mime_type") or "application/octet-stream"
    name = str(row.get("attachment_original_name") or "allegato")
    if download:
        return FileResponse(path, media_type=media, filename=name)
    return FileResponse(path, media_type=media)


@app.get("/attivita", response_class=HTMLResponse)
def activities_board(request: Request):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        counts = board_counts(conn)
        columns = [
            {
                "status": STATUS_NUOVO,
                "tab_id": "nuovo",
                "rows": list_board_activities(conn, status=STATUS_NUOVO),
            },
            {
                "status": STATUS_IN_CORSO,
                "tab_id": "in-corso",
                "rows": list_board_activities(conn, status=STATUS_IN_CORSO),
            },
            {
                "status": STATUS_TERMINATO,
                "tab_id": "terminato",
                "rows": list_board_activities(conn, status=STATUS_TERMINATO),
            },
        ]
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "activities_list.html",
        {
            "counts": counts,
            "columns": columns,
            "flash_ok": unquote(request.query_params.get("ok") or ""),
            "flash_err": unquote(request.query_params.get("err") or ""),
        },
    )


@app.post("/attivita/create")
async def activities_create(request: Request):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    title = str(form.get("title") or "")
    priority = str(form.get("priority") or "")
    due_date = str(form.get("due_date") or "")
    conn = sqlite3.connect(db)
    try:
        aid = create_activity(conn, title=title, priority=priority, due_date=due_date or None)
        conn.commit()
    except ValueError as e:
        conn.close()
        return RedirectResponse(
            url=f"/attivita?{urlencode({'err': str(e)})}",
            status_code=303,
        )
    conn.close()
    return RedirectResponse(
        url=f"/attivita/{aid}?{urlencode({'ok': 'Attività creata.'})}",
        status_code=303,
    )


@app.get("/attivita/{activity_id:int}", response_class=HTMLResponse)
def activities_detail(request: Request, activity_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    conn = sqlite3.connect(db)
    try:
        activity = get_activity(conn, activity_id)
        if not activity:
            conn.close()
            return RedirectResponse(
                url=f"/attivita?{urlencode({'err': 'Attività non trovata.'})}",
                status_code=302,
            )
        events = list_events(conn, activity_id, descending=False)
        content_events, workflow_events = split_timeline(events)
        attachments = list_activity_attachments(conn, activity_id)
        pending_reminders = list_reminders(conn, activity_id, pending_only=True)
        overdue = is_overdue(activity.get("due_date"), str(activity.get("status") or ""))
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "activities_detail.html",
        {
            "activity": activity,
            "content_events": content_events,
            "workflow_events": workflow_events,
            "attachments": attachments,
            "pending_reminders": pending_reminders,
            "overdue": overdue,
            "flash_ok": unquote(request.query_params.get("ok") or ""),
            "flash_err": unquote(request.query_params.get("err") or ""),
        },
    )


@app.post("/attivita/{activity_id:int}/status")
async def activities_set_status(request: Request, activity_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    status = str(form.get("status") or "")
    conn = sqlite3.connect(db)
    try:
        ok = set_activity_status(conn, activity_id, status)
        if ok:
            conn.commit()
    finally:
        conn.close()
    if not ok:
        return RedirectResponse(
            url=f"/attivita/{activity_id}?{urlencode({'err': 'Stato non valido.'})}",
            status_code=303,
        )
    return RedirectResponse(
        url=f"/attivita/{activity_id}?{urlencode({'ok': 'Stato aggiornato.'})}",
        status_code=303,
    )


@app.post("/attivita/{activity_id:int}/update")
async def activities_update(request: Request, activity_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    title = str(form.get("title") or "")
    priority = str(form.get("priority") or "")
    due_date = str(form.get("due_date") or "")
    description = str(form.get("description") or "")
    conn = sqlite3.connect(db)
    try:
        update_activity_fields(
            conn,
            activity_id,
            title=title,
            priority=priority,
            due_date=due_date or None,
            clear_due=not due_date.strip(),
            description=description,
        )
        conn.commit()
    except ValueError as e:
        conn.close()
        return RedirectResponse(
            url=f"/attivita/{activity_id}?{urlencode({'err': str(e)})}",
            status_code=303,
        )
    conn.close()
    default_url = f"/attivita/{activity_id}?{urlencode({'ok': 'Attività aggiornata.'})}"
    return RedirectResponse(
        url=_redirect_after_form_save(request, form, default_url),
        status_code=303,
    )


@app.post("/attivita/{activity_id:int}/attachments/upload")
async def activities_upload_attachments(request: Request, activity_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    form = await parse_activity_note_form(request)
    uploads = await collect_attachment_uploads(form)
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        saved = add_standalone_attachments(
            conn,
            activity_id=activity_id,
            storage_root=_data_dir(),
            uploads=uploads,
        )
        conn.commit()
        n = len(saved)
        msg = f"{n} allegat{'o' if n == 1 else 'i'} caricat{'o' if n == 1 else 'i'}."
    except ValueError as e:
        conn.rollback()
        conn.close()
        return RedirectResponse(
            url=f"/attivita/{activity_id}?{urlencode({'err': str(e)})}",
            status_code=303,
        )
    except Exception as e:
        conn.rollback()
        conn.close()
        _log.exception("Errore upload allegati attività %s", activity_id)
        return RedirectResponse(
            url=f"/attivita/{activity_id}?{urlencode({'err': f'Errore upload: {e}'})}",
            status_code=303,
        )
    conn.close()
    return RedirectResponse(
        url=f"/attivita/{activity_id}?{urlencode({'ok': msg})}",
        status_code=303,
    )


@app.post("/attivita/{activity_id:int}/attachment/{attachment_id:int}/delete")
async def activities_delete_attachment(activity_id: int, attachment_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        aid = delete_attachment(conn, attachment_id, _data_dir())
        if aid is None or aid != activity_id:
            conn.rollback()
            conn.close()
            return RedirectResponse(
                url=f"/attivita/{activity_id}?{urlencode({'err': 'Allegato non trovato.'})}",
                status_code=303,
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        _log.exception("Errore eliminazione allegato %s", attachment_id)
        return RedirectResponse(
            url=f"/attivita/{activity_id}?{urlencode({'err': f'Errore eliminazione: {e}'})}",
            status_code=303,
        )
    conn.close()
    return RedirectResponse(
        url=f"/attivita/{activity_id}?{urlencode({'ok': 'Allegato eliminato.'})}",
        status_code=303,
    )


@app.post("/attivita/{activity_id:int}/note")
async def activities_add_note(request: Request, activity_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    form = await parse_activity_note_form(request)
    body = str(form.get("body") or "")
    remind_at = str(form.get("remind_at") or "")
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        event_id, _ = add_note(
            conn,
            activity_id,
            body,
            remind_at=remind_at or None,
            has_attachments=False,
        )
        conn.commit()
        msg = "Nota aggiunta."
        if remind_at.strip():
            msg = "Nota e reminder aggiunti."
    except ValueError as e:
        conn.rollback()
        conn.close()
        return RedirectResponse(
            url=f"/attivita/{activity_id}?{urlencode({'err': str(e)})}",
            status_code=303,
        )
    except Exception as e:
        conn.rollback()
        conn.close()
        _log.exception("Errore salvataggio nota attività %s", activity_id)
        return RedirectResponse(
            url=f"/attivita/{activity_id}?{urlencode({'err': f'Errore salvataggio: {e}'})}",
            status_code=303,
        )
    conn.close()
    return RedirectResponse(
        url=f"/attivita/{activity_id}?{urlencode({'ok': msg})}",
        status_code=303,
    )


@app.post("/attivita/{activity_id:int}/note/{event_id:int}/edit")
async def activities_edit_note(request: Request, activity_id: int, event_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    form = await parse_activity_note_form(request)
    body = str(form.get("body") or "")
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        update_note(conn, activity_id, event_id, body)
        conn.commit()
        msg = "Nota aggiornata."
    except ValueError as e:
        conn.rollback()
        conn.close()
        return RedirectResponse(
            url=f"/attivita/{activity_id}?{urlencode({'err': str(e)})}",
            status_code=303,
        )
    except Exception as e:
        conn.rollback()
        conn.close()
        _log.exception("Errore modifica nota attività %s evento %s", activity_id, event_id)
        return RedirectResponse(
            url=f"/attivita/{activity_id}?{urlencode({'err': f'Errore modifica: {e}'})}",
            status_code=303,
        )
    conn.close()
    return RedirectResponse(
        url=f"/attivita/{activity_id}?{urlencode({'ok': msg})}",
        status_code=303,
    )


@app.post("/attivita/{activity_id:int}/note/{event_id:int}/delete")
def activities_delete_note(activity_id: int, event_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        delete_note(conn, activity_id, event_id, _data_dir())
        conn.commit()
        msg = "Nota eliminata."
    except ValueError as e:
        conn.rollback()
        conn.close()
        return RedirectResponse(
            url=f"/attivita/{activity_id}?{urlencode({'err': str(e)})}",
            status_code=303,
        )
    except Exception as e:
        conn.rollback()
        conn.close()
        _log.exception("Errore eliminazione nota attività %s evento %s", activity_id, event_id)
        return RedirectResponse(
            url=f"/attivita/{activity_id}?{urlencode({'err': f'Errore eliminazione: {e}'})}",
            status_code=303,
        )
    conn.close()
    return RedirectResponse(
        url=f"/attivita/{activity_id}?{urlencode({'ok': msg})}",
        status_code=303,
    )


@app.get("/attivita/attachment/{attachment_id:int}")
def activities_attachment_download(attachment_id: int, download: int = 0):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    conn = sqlite3.connect(db)
    try:
        row = get_attachment(conn, attachment_id)
    finally:
        conn.close()
    if not row:
        return RedirectResponse(
            url=f"/attivita?{urlencode({'err': 'Allegato non trovato.'})}",
            status_code=302,
        )
    path = attachment_file_path(_data_dir(), row)
    if not path.is_file():
        return RedirectResponse(
            url=f"/attivita/{row['activity_id']}?{urlencode({'err': 'File allegato mancante su disco.'})}",
            status_code=302,
        )
    media = str(row.get("mime_type") or "application/octet-stream")
    filename = str(row.get("original_name") or path.name)
    viewable = media == "application/pdf" or media.startswith("image/")
    disposition = "attachment" if download == 1 or not viewable else "inline"
    return FileResponse(
        path,
        media_type=media,
        filename=filename,
        content_disposition_type=disposition,
        headers={"Cache-Control": "no-store"},
    )


@app.post("/attivita/reminder/{reminder_id:int}/done")
async def activities_reminder_done(reminder_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT activity_id FROM activity_reminders WHERE id = ?",
            (reminder_id,),
        ).fetchone()
        if not row:
            conn.close()
            return RedirectResponse(
                url=f"/attivita?{urlencode({'err': 'Reminder non trovato.'})}",
                status_code=303,
            )
        activity_id = int(row[0])
        ok = complete_reminder(conn, reminder_id)
        if ok:
            conn.commit()
    finally:
        conn.close()
    key = "ok" if ok else "err"
    msg = "Reminder completato." if ok else "Reminder già gestito."
    return RedirectResponse(
        url=f"/attivita/{activity_id}?{urlencode({key: msg})}",
        status_code=303,
    )
