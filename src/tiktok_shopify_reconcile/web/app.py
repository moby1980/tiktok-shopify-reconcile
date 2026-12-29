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
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from tiktok_shopify_reconcile.bank_import import import_bank_pdf
from tiktok_shopify_reconcile.credit_card_import import import_credit_card_file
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
from tiktok_shopify_reconcile.source_archive import (
    archive_bytes,
    media_type_for_path,
    resolve_archive_file,
    source_files_template_context,
)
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
from tiktok_shopify_reconcile.order_receipt_match import (
    bank_credit_matches_order_totals,
)
from tiktok_shopify_reconcile.stripe_payout_import import (
    fetch_stripe_payouts_page,
    import_stripe_payouts_csv,
    match_stripe_payouts_to_bank,
)
from tiktok_shopify_reconcile.shopify_payments_csv_import import (
    import_shopify_payments_csv_exports,
)
from tiktok_shopify_reconcile.goodbarber_stripe_match import rematch_goodbarber_payment_chain
from tiktok_shopify_reconcile.accounting_import import (
    accounting_stats,
    compute_reg_pn_diff,
    import_accounting_directory,
    import_accounting_xlsx,
)
from tiktok_shopify_reconcile.pn_notes import (
    MAX_ATTACHMENT_BYTES as PN_MAX_ATTACHMENT_BYTES,
    STATEMENT_BROWSE_PATH,
    STATEMENT_LABELS,
    STATEMENT_SOURCE_SLUGS,
    STATEMENT_TABLE_BY_SLUG,
    PnNoteUpload,
    clear_pn_note_attachment,
    create_pn_note,
    create_pn_note_from_shopify_order,
    create_pn_note_from_statement,
    strip_shopify_order_marker,
    delete_pn_note,
    ensure_pn_note_for_anomaly_statement_reg,
    get_pn_note,
    list_pn_notes,
    next_reg_pn_for_date,
    next_reg_pn_number,
    normalize_statement_slug,
    parse_amount_field,
    pn_note_attachment_path,
    pn_note_ids_by_reg,
    propagate_pn_note_reg_to_links,
    reg_pn_is_anomaly,
    resolve_reg_pn_from_form,
    save_pn_note_attachment,
    search_statement_rows_by_reg,
    sync_pn_note_reg_from_statement_reg,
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
    delete_activity,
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
from tiktok_shopify_reconcile.activity_digest import (
    digest_status_for_ui,
    send_activity_digest,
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
    InvoiceCustomerForm,
    build_accountant_zip,
    create_invoice_pdf_for_receipt,
    create_receipts_batch,
    default_export_months,
    fetch_invoice_modal_context,
    fetch_receipt_order_rows,
    generate_missing_receipts_for_year,
    parse_export_months,
    receipt_doc_info_by_order_ids,
    refresh_invoice_pdf_if_stale,
    resolve_invoice_pdf_path,
    resolve_receipt_pdf_path,
)
from tiktok_shopify_reconcile.receipt_archive_import import (
    backfill_bank_regiva_from_index,
    backfill_regiva_index_from_receipts,
    backfill_shopify_orders_reg_pn_from_statements,
    effective_order_labels,
    import_receipt_archive_directory,
    is_shopify_order_label,
    suggest_regiva_for_bank_row,
    sync_shopify_orders_reg_pn_from_statement,
)
from tiktok_shopify_reconcile.bank_bonifico_suggest import (
    bonifico_suggestion_detail,
    confirm_bonifico_order_suggestion,
    extract_bonifico_payer_name,
    format_bonifico_order_suggestion,
    is_platform_incoming_bonifico,
    is_private_incoming_bonifico,
    suggest_shopify_orders_for_bonifico,
)
from tiktok_shopify_reconcile.shopify_order_incasso import (
    ShopifyOrderIncassoIndex,
    count_shopify_senza_incasso,
    shopify_exclude_zero_total_sql,
    shopify_senza_incasso_sql_for_conn,
)
from tiktok_shopify_reconcile.bank_sella import is_bank_outgoing_movement
from tiktok_shopify_reconcile.browse_search import (
    bank_statement_search_exprs,
    browse_search_like_patterns,
    credit_card_statement_search_exprs,
    paypal_statement_search_exprs,
    sql_like_any,
)
from tiktok_shopify_reconcile.reconciliation_bookmark import (
    SOURCE_BANK,
    SOURCE_CREDIT_CARD,
    SOURCE_PAYPAL,
    bookmark_view,
    save_bookmark_manual,
    update_bookmark_from_regiva_saves,
)
from tiktok_shopify_reconcile.registro_corrispettivi import (
    export_registro_corrispettivi_bytes,
    load_registro_corrispettivi,
    registro_corrispettivi_filename,
    registro_corrispettivi_summary,
    registro_preview_columns,
)
from tiktok_shopify_reconcile.report_incassi import (
    REPORT_COLUMNS_BY_CHANNEL,
    apply_report_incassi_fields,
    fee_eur_bank,
    generate_missing_receipts_for_orders,
    load_incasso_closure_summary,
    load_report_incassi_mancanti,
    missing_receipt_order_ids_from_report_rows,
    normalize_report_channel,
    report_incassi_csv,
)
from tiktok_shopify_reconcile.fatture_clienti import web as fatture_clienti_web
from tiktok_shopify_reconcile.fatture_pec import web as fatture_pec_web
from tiktok_shopify_reconcile.td17 import web as td17_web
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
from tiktok_shopify_reconcile.gls_disagiati import count_disagiati, import_gls_disagiati_pdf
from tiktok_shopify_reconcile.gls_monitor import (
    fetch_monitor_page,
    monitor_stats,
    set_monitor_hidden,
    sync_gls_shipment_monitor,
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
    append_report_incassi_query,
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
    report_incassi_dates,
    report_incassi_skip_work_year,
    saved_browse_query,
    work_year_bounds,
    work_year_nav_url,
    work_year_skip_filter_url,
    REPORT_INCASSI_MOSTRA_TUTTI_QS,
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
templates.env.globals["reg_pn_is_anomaly"] = reg_pn_is_anomaly


def _work_year_template_context(request: Request) -> dict[str, object]:
    wy = get_work_year_from_request(request)
    path = request.url.path.rstrip("/")
    skip = browse_skip_work_year_cookie(request)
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
    elif path.endswith("/report/incassi"):
        skip = report_incassi_skip_work_year(request)
        section = {
            "bank": "bank",
            "paypal": "paypal",
            "card": "credit_card",
            "mancanti": "report_incassi_mancanti",
        }.get(normalize_report_channel(request.query_params.get("canale")), "bank")
        fd, td, _ = report_incassi_dates(request, section=section)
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
        "work_year_receipts_url": work_year_nav_url(
            "/receipts", request, query={"page_size": "50"}
        ),
        "work_year_report_incassi_url": work_year_nav_url(
            "/report/incassi", request, query={"canale": "bank"}
        ),
        "work_year_registro_corrispettivi_url": work_year_nav_url(
            "/registro-corrispettivi",
            request,
            query={"year": str(wy)} if wy is not None else {},
        ),
        "work_year_skip_url": work_year_skip_filter_url(request),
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


_SOURCE_KIND_BY_TEMPLATE = {
    "upload.html": "all",
}


def _template_response(request: Request, name: str, context: dict, *args, **kwargs):
    extra: dict = {}
    kind = _SOURCE_KIND_BY_TEMPLATE.get(name)
    if kind:
        extra = source_files_template_context(
            _data_dir(),
            kind,
            work_year=get_work_year_from_request(request),
            db_path=_db_path(),
        )
    ctx = {
        **_work_year_template_context(request),
        **_reconciliation_bookmark_context(request),
        **extra,
        **context,
    }
    return _tr_orig(request, name, ctx, *args, **kwargs)


templates.TemplateResponse = _template_response

td17_web.installa(app, templates)
fatture_pec_web.installa(app)
fatture_clienti_web.installa(app)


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


def _shopify_order_id_by_order_name(
    conn: sqlite3.Connection, order_name: str
) -> int | None:
    """Risolve ``shopify_orders.shopify_order_id`` da etichetta (es. VS-1132 / #1132)."""
    name = str(order_name or "").strip()
    if not name:
        return None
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
        return None
    try:
        return int(str(row[0]).strip())
    except (TypeError, ValueError):
        return None


def _shopify_order_links_from_payout_ids(
    db_path: Path,
    payout_ids: list[str],
) -> list[tuple[int, str]]:
    """Link ordine da righe ``shopify_payout_transactions`` (match payout SP:).

    Gli export CSV VS spesso hanno ``order_name`` senza ``shopify_order_id``:
    in quel caso risolviamo l'id da ``shopify_orders``.
    """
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
            ORDER BY order_name, shopify_order_id
            """,
            payout_ids,
        ).fetchall()
        out: list[tuple[int, str]] = []
        seen: set[int] = set()
        for oid_raw, order_name in rows:
            label = str(order_name).strip() if order_name else ""
            oid: int | None = None
            raw = str(oid_raw).strip() if oid_raw is not None else ""
            if raw:
                try:
                    oid = int(raw)
                except (TypeError, ValueError):
                    oid = None
            if oid is None and label:
                oid = _shopify_order_id_by_order_name(conn, label)
            if oid is None or oid in seen:
                continue
            seen.add(oid)
            out.append((oid, label or f"#{oid}"))
        return out
    finally:
        conn.close()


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


def _looks_like_tiktok_payment_id(part: str) -> bool:
    s = str(part or "").strip()
    return bool(s) and s.isdigit() and len(s) >= 10


def _parse_tiktok_payment_ids_from_bank(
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
        if not p or p in seen or not _looks_like_tiktok_payment_id(p):
            continue
        seen.add(p)
        out.append(p)
    return out


def _shopify_order_links_from_tiktok_payment_ids(
    conn: sqlite3.Connection,
    payment_ids: list[str],
) -> list[tuple[int, str]]:
    """Ordini Shopify collegati a pagamenti TikTok batch (payment_id → tiktok_order_id)."""
    if not payment_ids:
        return []
    payment_to_orders = _load_tiktok_payment_to_order_ids(conn)
    tt_ids: list[str] = []
    seen_tid: set[str] = set()
    for pid in payment_ids:
        for tid in payment_to_orders.get(pid, []):
            if tid not in seen_tid:
                seen_tid.add(tid)
                tt_ids.append(tid)
    if not tt_ids:
        return []
    sh_by_tid = _shopify_orders_by_tiktok_ids(conn, tt_ids)
    out: list[tuple[int, str]] = []
    seen_sid: set[int] = set()
    for tid in tt_ids:
        for sid, lab in sh_by_tid.get(tid, []):
            if sid not in seen_sid:
                seen_sid.add(sid)
                out.append((sid, lab))
    return out


def _shopify_order_links_for_bank_row(
    db_path: Path,
    *,
    reconcile_ref: str,
    shopify_payout_ids: str | None,
    shopify_order_labels: str | None,
    tiktok_payment_ids: str | None = None,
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
    tt_pids = _parse_tiktok_payment_ids_from_bank(ref, tiktok_payment_ids)
    if tt_pids:
        conn = sqlite3.connect(db_path)
        try:
            tt_links = _shopify_order_links_from_tiktok_payment_ids(conn, tt_pids)
        finally:
            conn.close()
        if tt_links:
            return tt_links
    ref_u = str(reconcile_ref or "").strip().upper()
    if ref_u.startswith("TT:") and "SH:" not in ref_u:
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
    """Es. 2026-05-25T00:00:00Z, 2026-05-09 16:35:38 +0200 → 09/05/2026."""
    return _browse_datetime_cell_to_it(value)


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
    {"order_name", "order_label", "export_source", "reg_iva"}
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
        "recon_payment_initiation_date",
        "recon_payment_date",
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


def _tiktok_payment_id_cmp_sql(col: str = "payment_id") -> str:
    q = quote_ident(col)
    return (
        f"TRIM(REPLACE(REPLACE(CAST({q} AS TEXT), char(9), ''), ' ', ''))"
    )


def _load_tiktok_payment_to_order_ids(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """``payment_id`` (batch TikTok) → elenco ``tiktok_order_id`` da order details."""
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tiktok_order_details'",
    )
    if cur.fetchone() is None:
        return {}
    od_cols = {r[1] for r in conn.execute("PRAGMA table_info(tiktok_order_details)").fetchall()}
    if "payment_id" not in od_cols or "tiktok_order_id" not in od_cols:
        return {}
    pid_cmp = _tiktok_payment_id_cmp_sql("payment_id")
    tid_cmp = _tiktok_payment_id_cmp_sql("tiktok_order_id")
    out: dict[str, list[str]] = {}
    seen: dict[str, set[str]] = {}
    for row in conn.execute(
        f"""
        SELECT {pid_cmp} AS pid, {tid_cmp} AS tid
        FROM {quote_ident('tiktok_order_details')}
        WHERE {pid_cmp} != '' AND {tid_cmp} != ''
        """
    ):
        pid, tid = str(row[0] or "").strip(), str(row[1] or "").strip()
        if not pid or not tid:
            continue
        seen.setdefault(pid, set()).add(tid)
    for pid, tids in seen.items():
        out[pid] = sorted(tids)
    return out


def _aggregate_tiktok_payment_economics(
    linked_oids: list[str],
    agg: dict[str, dict[str, object]],
) -> dict[str, object]:
    """Somma totali ordine/fee su tutti gli ordini TT nello stesso pagamento batch."""
    order_gross = 0.0
    fee_sum = 0.0
    n_lines = 0
    have_gross = False
    for oid in linked_oids:
        a = agg.get(oid)
        if not a:
            continue
        og = a.get("order_gross")
        if og is not None:
            order_gross += float(og)
            have_gross = True
        fee_sum += float(a.get("fee_sum") or 0.0)
        n_lines += int(a.get("lines") or 0)
    expected = round(order_gross - fee_sum, 2) if have_gross else None
    return {
        "order_gross": round(order_gross, 2) if have_gross else None,
        "fee_sum": round(fee_sum, 2),
        "expected_net": expected,
        "lines": n_lines,
    }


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
        "Emesso",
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
            if have_orders and "payment_id" in od_cols:
                tid_cmp_od = _tiktok_payment_id_cmp_sql("tiktok_order_id")
                pid_cmp_od = _tiktok_payment_id_cmp_sql("payment_id")
                pid_cmp_pay = _tiktok_payment_id_cmp_sql("tiktok_payment_id")
                detail_w = [f"{tid_cmp_od} LIKE ?"]
                detail_p: list[object] = [qpat]
                if compact.isdigit():
                    detail_w.append(f"{tid_cmp_od} = ?")
                    detail_p.append(compact)
                or_parts.append(
                    f"{pid_cmp_pay} IN ("
                    f"SELECT DISTINCT {pid_cmp_od} FROM {quote_ident('tiktok_order_details')} "
                    f"WHERE {pid_cmp_od} != '' AND ({' OR '.join(detail_w)})"
                    f")"
                )
                or_params.extend(detail_p)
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
        payment_to_orders = _load_tiktok_payment_to_order_ids(conn)
        oids: list[str] = []
        for r in raw:
            oid = str(r[pidx["tiktok_order_id"]]).strip() if r[pidx["tiktok_order_id"]] is not None else ""
            if not oid:
                pay_key = ""
                if "tiktok_payment_id" in pidx and r[pidx["tiktok_payment_id"]] is not None:
                    pay_key = str(r[pidx["tiktok_payment_id"]]).strip()
                elif "payment_id" in pidx and r[pidx["payment_id"]] is not None:
                    pay_key = str(r[pidx["payment_id"]]).strip()
                linked = payment_to_orders.get(pay_key, [])
                if linked:
                    oid = linked[0]
            if oid:
                oids.append(oid)
        for linked in payment_to_orders.values():
            for tid in linked:
                if tid not in oids:
                    oids.append(tid)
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
            pay_id_disp: object = "—"
            pay_key = ""
            if "tiktok_payment_id" in pidx:
                raw_pid = r[pidx["tiktok_payment_id"]]
                if raw_pid is not None and str(raw_pid).strip():
                    pay_key = str(raw_pid).strip()
                    pay_id_disp = pay_key
            elif "payment_id" in pidx:
                raw_pid = r[pidx["payment_id"]]
                if raw_pid is not None and str(raw_pid).strip():
                    pay_key = str(raw_pid).strip()
                    pay_id_disp = pay_key
            linked_oids = payment_to_orders.get(pay_key, [])
            if not oid and linked_oids:
                oid = linked_oids[0]
            oids_for_agg = linked_oids if linked_oids else ([oid] if oid else [])

            pay_date = r[pidx["recon_payment_date"]] if "recon_payment_date" in pidx else None
            pay_amt_raw = r[pidx["recon_payment_amount"]] if "recon_payment_amount" in pidx else None
            pay_amt = _parse_amount_eur_like(pay_amt_raw)
            pay_date_disp = ""
            if pay_date is not None:
                d = _browse_datetime_cell_to_it(pay_date)
                pay_date_disp = str(d) if d is not None else str(pay_date).strip()[:10]

            init_src = None
            if "recon_payment_initiation_date" in pidx:
                init_src = r[pidx["recon_payment_initiation_date"]]
            elif "payment_initiation_date" in pidx:
                init_src = r[pidx["payment_initiation_date"]]
            init_disp: object = "—"
            if init_src is not None:
                d0 = _browse_datetime_cell_to_it(init_src)
                init_disp = str(d0) if d0 is not None else str(init_src).strip()[:16]

            a = _aggregate_tiktok_payment_economics(oids_for_agg, agg)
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

            sh_list: list[tuple[int, str]] = []
            seen_sh: set[int] = set()
            for link_oid in oids_for_agg:
                for sid, slabel in sh_by_tid.get(_normalize_tiktok_order_id(link_oid), []):
                    if sid not in seen_sh:
                        seen_sh.add(sid)
                        sh_list.append((sid, slabel))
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
            ORDER BY (COALESCE(p.{quote_ident('recon_payout_date')}, substr(p.{quote_ident('issued_at')}, 1, 10)) IS NULL),
              COALESCE(p.{quote_ident('recon_payout_date')}, substr(p.{quote_ident('issued_at')}, 1, 10)) ASC,
              p.{quote_ident('shopify_payout_id')} ASC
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
                tuple(_shopify_date_only_display(cell) if i in date_indexes else cell for i, cell in enumerate(row))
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
              {quote_ident('transaction_date')} ASC,
              {quote_ident('balance_transaction_id')} ASC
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
                tuple(_shopify_date_only_display(cell) if i in date_indexes else cell for i, cell in enumerate(row))
                for row in rows
            ]
    finally:
        conn.close()
    return cols, rows, has_next


def _browse_text_query_clause(query: str, field_exprs: list[str]) -> tuple[str, list[str]]:
    """WHERE (field1 LIKE … OR field2 LIKE …) con virgola/punto negli importi."""
    patterns = browse_search_like_patterns(query)
    if not patterns:
        patterns = [f"%{query.strip()}%"]
    parts: list[str] = []
    params: list[str] = []
    for expr in field_exprs:
        sql, ps = sql_like_any(expr, patterns)
        parts.append(sql)
        params.extend(ps)
    return "(" + " OR ".join(parts) + ")", params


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
            clause, q_params = _browse_text_query_clause(
                query,
                bank_statement_search_exprs(),
            )
            where_parts.append(clause)
            params.extend(q_params)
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
            clause, q_params = _browse_text_query_clause(
                query,
                paypal_statement_search_exprs(),
            )
            where_parts.append(clause)
            params.extend(q_params)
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
            clause, q_params = _browse_text_query_clause(
                query,
                credit_card_statement_search_exprs(),
            )
            where_parts.append(clause)
            params.extend(q_params)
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
    filter_senza_incasso: bool = False,
    include_zero_total: bool = False,
) -> tuple[
    list[str],
    list[tuple[object, object, object, object, bool, dict[str, object], bool, tuple]],
    bool,
    int,
]:
    """
    Colonne: Dettaglio, Data, Reg PN, Associato, Incasso, poi il resto.
    Ogni riga: (shopify_order_id, etichetta, data_it, reg_pn, associato, incasso, senza_incasso, tuple rest).
    """
    conn = sqlite3.connect(db_path)
    try:
        ensure_shopify_table(conn)
        conn.commit()
        ensure_extended_schema(conn)
        backfill_shopify_orders_reg_pn_from_statements(conn)
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'",
        )
        if cur.fetchone() is None:
            return ["Ordine", "Data", "Reg PN", "Associato", "Incasso"], [], False, 0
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
            "customer_name",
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
            where_parts.append(f"o.{quote_ident('order_date')} >= ?")
            params.append(from_date.strip()[:10])
        if to_date and to_date.strip() and "order_date" in col_idx:
            where_parts.append(f"o.{quote_ident('order_date')} <= ?")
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
                        "REPLACE(REPLACE(CAST(o." + qc + " AS TEXT), char(9), ''), ' ', '') LIKE ?"
                    )
                else:
                    or_sql.append(
                        "REPLACE(REPLACE(COALESCE(o." + qc + ", ''), char(9), ''), ' ', '') LIKE ?"
                    )
                params.append(qpat)
            compact = re.sub(r"[\s\t]+", "", order_search.strip())
            if compact.isdigit():
                if "tiktok_order_id" in col_idx:
                    qc = quote_ident("tiktok_order_id")
                    or_sql.append(
                        f"TRIM(REPLACE(REPLACE(COALESCE(o.{qc}, ''), char(9), ''), ' ', '')) = ?"
                    )
                    params.append(compact)
                if "shopify_order_id" in col_idx and len(compact) <= 12:
                    try:
                        sid = int(compact)
                        or_sql.append(f"o.{quote_ident('shopify_order_id')} = ?")
                        params.append(sid)
                    except ValueError:
                        pass
            if or_sql:
                where_parts.append("(" + " OR ".join(or_sql) + ")")
        if total_min is not None and "total_sales" in col_idx:
            where_parts.append(
                f"(o.{quote_ident('total_sales')} IS NOT NULL AND "
                f"o.{quote_ident('total_sales')} >= ?)"
            )
            params.append(total_min)
        if total_max is not None and "total_sales" in col_idx:
            where_parts.append(
                f"(o.{quote_ident('total_sales')} IS NOT NULL AND "
                f"o.{quote_ident('total_sales')} <= ?)"
            )
            params.append(total_max)
        if not include_zero_total and "total_sales" in col_idx:
            where_parts.append(shopify_exclude_zero_total_sql("o"))
        count_where_parts = list(where_parts)
        count_params = list(params)
        senza_incasso_count = count_shopify_senza_incasso(
            conn, where_parts=count_where_parts, params=count_params
        )
        if filter_senza_incasso:
            where_parts.append(shopify_senza_incasso_sql_for_conn(conn, "o"))
        if "order_date" in col_idx:
            order_clause = (
                f"ORDER BY (o.{quote_ident('order_date')} IS NULL), "
                f"o.{quote_ident('order_date')} ASC, o.{quote_ident('shopify_order_id')} ASC"
            )
        else:
            order_clause = f"ORDER BY o.{quote_ident('shopify_order_id')} ASC"
        where_sql = " AND ".join(where_parts)
        sql = (
            f"SELECT {select_list} FROM {quote_ident('shopify_orders')} AS o "
            f"WHERE {where_sql} {order_clause} LIMIT ? OFFSET ?"
        )
        params.extend([limit + 1, offset])
        cur = conn.execute(sql, params)
        raw_rows = cur.fetchall()
        has_next = len(raw_rows) > limit
        raw_rows = raw_rows[:limit]

        ensure_extended_schema(conn)
        order_ids = [int(r[col_idx["shopify_order_id"]]) for r in raw_rows]
        reg_pn_by_oid: dict[int, str] = {}
        if order_ids:
            placeholders = ",".join("?" * len(order_ids))
            for oid, reg in conn.execute(
                f"""
                SELECT shopify_order_id, reg_iva
                FROM {quote_ident('shopify_orders')}
                WHERE shopify_order_id IN ({placeholders})
                """,
                order_ids,
            ).fetchall():
                if reg is not None and str(reg).strip():
                    reg_pn_by_oid[int(oid)] = str(reg).strip()

        order_rows_for_incasso: list[dict[str, object]] = []
        for r in raw_rows:
            order_rows_for_incasso.append(
                {
                    "shopify_order_id": int(r[col_idx["shopify_order_id"]]),
                    "payment_method": r[col_idx["payment_method"]]
                    if "payment_method" in col_idx
                    else None,
                    "financial_status": r[col_idx["financial_status"]]
                    if "financial_status" in col_idx
                    else None,
                    "paid_at": r[col_idx["paid_at"]] if "paid_at" in col_idx else None,
                    "total_sales": r[col_idx["total_sales"]]
                    if "total_sales" in col_idx
                    else None,
                    "customer_name": r[col_idx["customer_name"]]
                    if "customer_name" in col_idx
                    else None,
                    "shipping_name": r[col_idx["shipping_name"]]
                    if "shipping_name" in col_idx
                    else None,
                    "shipping_amount": r[col_idx["shipping_amount"]]
                    if "shipping_amount" in col_idx
                    else None,
                    "shipping_method": r[col_idx["shipping_method"]]
                    if "shipping_method" in col_idx
                    else None,
                    "tiktok_order_id": r[col_idx["tiktok_order_id"]]
                    if "tiktok_order_id" in col_idx
                    else None,
                    "reg_iva": reg_pn_by_oid.get(int(r[col_idx["shopify_order_id"]]))
                    or (
                        r[col_idx["reg_iva"]]
                        if "reg_iva" in col_idx and r[col_idx["reg_iva"]] is not None
                        else None
                    ),
                }
            )
        incasso_index = ShopifyOrderIncassoIndex.load(conn, order_rows_for_incasso)

        def label_for(r: tuple) -> object:
            for k in ("order_label", "order_name"):
                if k in col_idx:
                    v = r[col_idx[k]]
                    if v is not None and str(v).strip():
                        return v
            return r[col_idx["shopify_order_id"]]

        out: list[
            tuple[object, object, object, object, bool, dict[str, object], bool, tuple]
        ] = []
        for r, order_row in zip(raw_rows, order_rows_for_incasso):
            oid = r[col_idx["shopify_order_id"]]
            label = label_for(r)
            d_disp = ""
            if "order_date" in col_idx and r[col_idx["order_date"]] is not None:
                raw_d = _browse_datetime_cell_to_it(r[col_idx["order_date"]])
                d_disp = str(raw_d) if raw_d is not None else ""
            if not d_disp and "order_created_at" in col_idx and r[col_idx["order_created_at"]]:
                raw_d = _browse_datetime_cell_to_it(r[col_idx["order_created_at"]])
                d_disp = str(raw_d) if raw_d is not None else ""
            reg_pn = reg_pn_by_oid.get(int(oid), "")
            associato = bool(reg_pn)
            incasso_view = incasso_index.resolve(order_row)
            senza_incasso = incasso_index.senza_incasso(order_row)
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
            out.append(
                (
                    oid,
                    label,
                    d_disp if d_disp else "—",
                    reg_pn,
                    associato,
                    incasso_view.to_template_dict(),
                    senza_incasso,
                    rest_vals,
                )
            )
        header_rest = [shopify_browse_col_label(c) for c in rest]
        header = ["Ordine", "Data", "Reg PN", "Associato", "Incasso"] + header_rest
        return header, out, has_next, senza_incasso_count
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
            clause, q_params = _browse_text_query_clause(
                query,
                bank_statement_search_exprs(),
            )
            clauses.append(clause)
            params.extend(q_params)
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
              COALESCE(order_label, '') AS order_label,
              COALESCE(report_note, '') AS report_note
            FROM bank_transactions
            {where}
            ORDER BY substr(booking_date, 1, 10) ASC, id ASC
            """,
            params,
        )
        return cur.fetchall()
    finally:
        conn.close()


def _fetch_paypal_transactions_report(
    db_path: Path,
    *,
    query: str = "",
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
            clause, q_params = _browse_text_query_clause(
                query,
                paypal_statement_search_exprs(),
            )
            clauses.append(clause)
            params.extend(q_params)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        cur = conn.execute(
            f"""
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
              COALESCE(reg_iva, '') AS reg_iva,
              COALESCE(report_note, '') AS report_note
            FROM paypal_transactions
            {where}
            ORDER BY booking_date ASC, id ASC
            """,
            params,
        )
        return cur.fetchall()
    finally:
        conn.close()


def _fetch_credit_card_transactions_report(
    db_path: Path,
    *,
    query: str = "",
    from_date: str | None = None,
    to_date: str | None = None,
) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        ensure_extended_schema(conn)
        clauses: list[str] = []
        params: list[object] = []
        fd = normalize_browse_date(from_date)
        td = normalize_browse_date(to_date)
        if fd:
            clauses.append("substr(operation_date, 1, 10) >= ?")
            params.append(fd)
        if td:
            clauses.append("substr(operation_date, 1, 10) <= ?")
            params.append(td)
        if query:
            clause, q_params = _browse_text_query_clause(
                query,
                credit_card_statement_search_exprs(),
            )
            clauses.append(clause)
            params.extend(q_params)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        cur = conn.execute(
            f"""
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
              commission,
              COALESCE(reg_iva, '') AS reg_iva,
              COALESCE(reconcile_ref, '') AS reconcile_ref,
              COALESCE(report_note, '') AS report_note
            FROM credit_card_transactions
            {where}
            ORDER BY COALESCE(booking_date, operation_date) ASC, id ASC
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
            "flash_bkm": unquote(request.query_params.get("bkm") or ""),
            "flash_bkerr": unquote(request.query_params.get("bkerr") or ""),
            "work_year": work_year,
            "work_year_str": str(work_year) if work_year is not None else "",
            "bookmark_ok": unquote(request.query_params.get("bookmark_ok") or ""),
            "receipt_archive_dir": _default_receipt_archive_dir(work_year),
            "flash_rarch": unquote(request.query_params.get("rarch") or ""),
            "flash_rarch_err": unquote(request.query_params.get("rarch_err") or ""),
            "flash_gb": unquote(request.query_params.get("gbok") or ""),
            "flash_gb_err": unquote(request.query_params.get("gberr") or ""),
            "flash_shpay": unquote(request.query_params.get("shpayok") or ""),
            "flash_shpay_err": unquote(request.query_params.get("shpayerr") or ""),
        },
    )


def _default_receipt_archive_dir(work_year: int | None = None) -> str:
    env = (os.environ.get("RECEIPT_ARCHIVE_DIR") or "").strip()
    if env:
        return env
    year = work_year if work_year is not None else date.today().year
    return str((_data_dir() / "ricevute" / str(year)).resolve())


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
    resp.headers["Cache-Control"] = "no-store"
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
            f"(TikTok: {s.matched_tt_payment_only}, Shopify payout: {s.matched_shopify_payout}, "
            f"PayPal→banca: {s.matched_paypal_payout}, YouTube/Google: {s.matched_google_yt_pn}), "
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
            backfill_regiva_index_from_receipts(conn)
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
        from tiktok_shopify_reconcile.paypal_bank_match import run_paypal_bank_match

        pb = run_paypal_bank_match(db)
        msg = (
            f"Riconciliazione PayPal: {s.matched} righe abbinate, "
            f"{s.ambiguous} ambigue, {s.skipped_no_order_same_day_amount} senza ordine; "
            f"ordini pool {s.paypal_orders_pool}, credit {s.paypal_credits_total}; "
            f"PayPal→banca: {pb.matched} (note PN {pb.pn_notes_created}, "
            f"ambigui {pb.ambiguous}, senza match {pb.unmatched_paypal})."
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


@app.post("/bank/accept-bonifico-suggest")
async def bank_accept_bonifico_suggest(
    request: Request,
    bank_id: int = Form(...),
    shopify_order_id: int = Form(...),
    next_url: str = Form("/browse/bank_transactions"),
):
    """Accetta suggest bonifico: collega ordine Shopify alla riga banca (SH: + labels)."""
    db = _db_path()
    target = _safe_internal_next_url(next_url, default="/browse/bank_transactions")
    try:
        if not db.exists():
            raise ValueError("Database non trovato.")
        label = confirm_bonifico_order_suggestion(db, bank_id, shopify_order_id)
        qs = urlencode(
            {
                "ok": f"Bonifico collegato a {label}.",
                "resume_id": str(bank_id),
            }
        )
    except ValueError as e:
        qs = urlencode({"err": str(e), "resume_id": str(bank_id)})
    except Exception as e:
        _log.exception("accept bonifico suggest failed bank=%s order=%s", bank_id, shopify_order_id)
        qs = urlencode({"err": f"Errore: {e}", "resume_id": str(bank_id)})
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
    raw_from = (request.query_params.get("from_date") or "").strip() or None
    raw_to = (request.query_params.get("to_date") or "").strip() or None
    order_q = (request.query_params.get("order_q") or "").strip() or None
    only_missing = (request.query_params.get("only_missing") or "").strip() in (
        "1",
        "true",
        "yes",
    )
    from_date, to_date = effective_browse_dates(request, raw_from, raw_to)
    if (
        page == 1
        and not order_q
        and not only_missing
        and not browse_skip_work_year_cookie(request)
        and get_work_year_from_request(request) is not None
        and not raw_from
        and not raw_to
        and from_date
        and to_date
    ):
        return RedirectResponse(
            url=work_year_nav_url(
                "/receipts",
                request,
                query={"page_size": str(page_size)},
            ),
            status_code=302,
        )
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
    work_year = get_work_year_from_request(request)
    archive_dir = str(
        form.get("archive_dir") or _default_receipt_archive_dir(work_year)
    ).strip()
    year_raw = str(form.get("regiva_year") or "").strip()
    regiva_year = work_year if work_year is not None else date.today().year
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


@app.get("/receipts/{receipt_id:int}/invoice-modal", response_class=HTMLResponse)
def receipts_invoice_modal(request: Request, receipt_id: int):
    db = _db_path()
    if not db.exists():
        return HTMLResponse("<p class=\"err\">Database non disponibile.</p>", status_code=404)
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        ctx = fetch_invoice_modal_context(conn, receipt_id)
    finally:
        conn.close()
    if ctx is None:
        return HTMLResponse("<p class=\"err\">Ricevuta non trovata.</p>", status_code=404)
    return templates.TemplateResponse(
        request,
        "receipt_invoice_modal_fragment.html",
        {
            "ctx": ctx,
            "receipt_format_from_year": RECEIPT_FORMAT_FROM_YEAR,
            "return_page": (request.query_params.get("page") or "1"),
            "return_page_size": (request.query_params.get("page_size") or "50"),
            "return_from_date": (request.query_params.get("from_date") or ""),
            "return_to_date": (request.query_params.get("to_date") or ""),
            "return_order_q": (request.query_params.get("order_q") or ""),
            "return_only_missing": (request.query_params.get("only_missing") or ""),
        },
    )


@app.post("/receipts/{receipt_id:int}/invoice")
async def receipts_invoice_create(request: Request, receipt_id: int):
    db = _db_path()
    form = await request.form()
    page = max(1, int(str(form.get("return_page") or "1")))
    page_size = min(200, max(10, int(str(form.get("return_page_size") or "50"))))
    next_url = _receipts_return_url(request, page=page, page_size=page_size)
    # Prefer redirect to PDF on success (tests expect this).
    if not db.exists():
        return RedirectResponse(
            url=next_url + ("&" if "?" in next_url else "?") + urlencode({"rerr": "Database non trovato"}),
            status_code=303,
        )
    customer = InvoiceCustomerForm(
        company_name=str(form.get("company_name") or ""),
        street=str(form.get("street") or ""),
        city=str(form.get("city") or ""),
        cap=str(form.get("cap") or ""),
        vat_number=str(form.get("vat_number") or ""),
        province=str(form.get("province") or ""),
        pec=str(form.get("pec") or ""),
        codice_univoco=str(form.get("codice_univoco") or ""),
    )
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        create_invoice_pdf_for_receipt(
            conn, receipt_id, customer, data_dir=_data_dir()
        )
    except Exception as e:
        conn.close()
        sep = "&" if "?" in next_url else "?"
        return RedirectResponse(
            url=f"{next_url}{sep}{urlencode({'rerr': str(e)})}",
            status_code=303,
        )
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return RedirectResponse(
        url=f"/receipts/{receipt_id}/invoice-pdf",
        status_code=303,
    )


@app.get("/receipts/{receipt_id:int}/invoice-pdf")
def receipts_invoice_pdf(receipt_id: int, download: int = 0):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    data_dir = _data_dir()
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        refresh_invoice_pdf_if_stale(conn, receipt_id, data_dir)
        conn.commit()
    finally:
        conn.close()
    try:
        path = resolve_invoice_pdf_path(db, receipt_id, data_dir=data_dir)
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
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/receipts/export-zip-modal", response_class=HTMLResponse)
def receipts_export_zip_modal(request: Request):
    from_date = (request.query_params.get("from_date") or "").strip()
    to_date = (request.query_params.get("to_date") or "").strip()
    order_q = (request.query_params.get("order_q") or "").strip()
    year = date.today().year
    if from_date[:4].isdigit():
        year = int(from_date[:4])
    selected = default_export_months(
        from_date=from_date or None, to_date=to_date or None, year=year
    )
    return templates.TemplateResponse(
        request,
        "receipt_export_zip_modal_fragment.html",
        {
            "from_date": from_date,
            "to_date": to_date,
            "order_q": order_q,
            "export_year": year,
            "selected_months": selected,
        },
    )


@app.get("/receipts/export-zip")
def receipts_export_zip(request: Request):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    from_date = (request.query_params.get("from_date") or "").strip() or None
    to_date = (request.query_params.get("to_date") or "").strip() or None
    order_q = (request.query_params.get("order_q") or "").strip() or None
    year_raw = (request.query_params.get("year") or "").strip()
    export_year = int(year_raw) if year_raw.isdigit() else None
    months = parse_export_months(*request.query_params.getlist("months"))
    if not months and export_year is not None:
        months = default_export_months(
            from_date=from_date, to_date=to_date, year=export_year
        )
    body, filename, _count = build_accountant_zip(
        db,
        from_date=from_date,
        to_date=to_date,
        order_search=order_q,
        data_dir=_data_dir(),
        export_year=export_year,
        export_months=months or None,
    )
    return Response(
        content=body,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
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
    path = archive_bytes(_data_dir(), "goodbarber", fname, data)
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


def _accounting_conti_dir() -> Path | None:
    raw = (os.environ.get("ACCOUNTING_CONTI_DIR") or r"C:\Users\User\Documents\2025\conti").strip()
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_dir() else None


def _contabilita_diff_rows(
    conn: sqlite3.Connection,
    *,
    status_filter: str,
) -> tuple[dict, object, list[dict[str, object]]]:
    diff_summary, diffs = compute_reg_pn_diff(conn)
    issue_statuses = {
        "db_pn_on_paypal",
        "db_rf_should_be_pn",
        "db_rf_on_bank",
        "db_wrong_row",
        "duplicate_db",
        "only_db",
        "pn_not_in_db",
    }
    rows: list[dict[str, object]] = []
    for d in diffs:
        if status_filter == "issues" and d.status in ("ok_pn", "ok_rf", "ok_paired"):
            continue
        if status_filter and status_filter not in ("", "issues") and d.status != status_filter:
            continue
        rows.append(
            {
                "status": d.status,
                "message": d.message,
                "db_channel": d.db_channel,
                "db_tx_id": d.db_tx_id,
                "db_reg": d.db_reg,
                "db_date": d.db_date,
                "db_amount": d.db_amount,
                "db_description": d.db_description,
                "accounting_account": d.accounting_account,
                "accounting_reg": d.accounting_reg,
                "accounting_rf": d.accounting_rf,
                "suggested_reg": d.suggested_reg,
            }
        )
    if status_filter == "issues":
        rows = [r for r in rows if r["status"] in issue_statuses]
    return accounting_stats(conn), diff_summary, rows


@app.get("/contabilita", response_class=HTMLResponse)
def contabilita_page(request: Request):
    # Pagina Contabilità lasciata fuori (template non in uso).
    return RedirectResponse("/", status_code=302)


@app.post("/contabilita/import")
async def contabilita_import_post(request: Request):
    form = await request.form()
    uploads = form.getlist("accounting_files")
    try:
        fiscal_year = int(str(form.get("fiscal_year") or "").strip() or get_work_year_from_request(request))
    except ValueError:
        fiscal_year = get_work_year_from_request(request)
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/?acerr=" + quote("Database non trovato", safe=""), status_code=303)
    if not uploads:
        return RedirectResponse("/contabilita?acerr=" + quote("Nessun file", safe=""), status_code=303)
    conn = sqlite3.connect(db)
    inserted = updated = 0
    errors: list[str] = []
    try:
        ensure_extended_schema(conn)
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            for upload in uploads:
                if not hasattr(upload, "filename"):
                    continue
                fname = (upload.filename or "").strip()
                if not fname:
                    continue
                data = await upload.read()
                if not data:
                    continue
                path = tdir / Path(fname).name
                path.write_bytes(data)
                summary = import_accounting_xlsx(conn, path, fiscal_year=fiscal_year)
                inserted += summary.inserted
                updated += summary.updated
                errors.extend(summary.errors)
        conn.commit()
    finally:
        conn.close()
    if errors:
        msg = "; ".join(errors[:3])
        return RedirectResponse("/contabilita?acerr=" + quote(msg, safe=""), status_code=303)
    msg = f"Import contabilità: {inserted} nuove, {updated} aggiornate."
    return RedirectResponse("/contabilita?acok=" + quote(msg, safe=""), status_code=303)


@app.post("/contabilita/import-dir")
async def contabilita_import_dir_post(request: Request):
    form = await request.form()
    try:
        fiscal_year = int(str(form.get("fiscal_year") or "").strip() or get_work_year_from_request(request))
    except ValueError:
        fiscal_year = get_work_year_from_request(request)
    db = _db_path()
    conti_dir = _accounting_conti_dir()
    if not db.exists():
        return RedirectResponse("/?acerr=" + quote("Database non trovato", safe=""), status_code=303)
    if conti_dir is None:
        return RedirectResponse(
            "/contabilita?acerr=" + quote("Cartella conti non trovata", safe=""),
            status_code=303,
        )
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        summary = import_accounting_directory(conn, conti_dir, fiscal_year=fiscal_year)
        conn.commit()
    finally:
        conn.close()
    if summary.errors:
        return RedirectResponse(
            "/contabilita?acerr=" + quote("; ".join(summary.errors[:2]), safe=""),
            status_code=303,
        )
    msg = (
        f"Import {summary.files_scanned} file: "
        f"{summary.inserted} nuove, {summary.updated} aggiornate "
        f"({summary.rows_parsed} righe)."
    )
    return RedirectResponse("/contabilita?acok=" + quote(msg, safe=""), status_code=303)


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
    path = archive_bytes(_data_dir(), "stripe", fname, data)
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


@app.get("/archivio/file")
def archive_file_download(rel: str = ""):
    path = resolve_archive_file(_data_dir(), rel)
    if path is None:
        return RedirectResponse("/", status_code=302)
    media = media_type_for_path(path)
    if path.suffix.lower() == ".pdf":
        return FileResponse(path, media_type=media)
    return FileResponse(path, media_type=media, filename=path.name)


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
    shopify_payouts_csv: UploadFile | None = File(None),
    shopify_payment_transactions_csv: UploadFile | None = File(None),
    shopify_payments_store: str | None = Form("VS"),
    bank_pdf: UploadFile | None = File(None),
    bank_period: str | None = Form(None),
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
    data_dir = _data_dir()
    shop_path: Path | None = None
    if shopify is not None:
        sname = (shopify.filename or "").strip()
        sbytes = await shopify.read()
        if sname and sbytes:
            shop_path = archive_bytes(data_dir, "shopify", sname, sbytes)
    ttk_path: Path | None = None
    if tiktok is not None:
        ttk_name = (tiktok.filename or "").strip()
        ttk_bytes = await tiktok.read()
        if ttk_name and ttk_bytes:
            ttk_path = archive_bytes(data_dir, "tiktok", ttk_name, ttk_bytes)
    klarna_path: Path | None = None
    if klarna is not None:
        kname = (klarna.filename or "").strip()
        kbytes = await klarna.read()
        if kname and kbytes:
            klarna_path = archive_bytes(data_dir, "klarna", kname, kbytes)
    cc_path: Path | None = None
    if credit_card is not None:
        cc_name = (credit_card.filename or "").strip()
        cc_bytes = await credit_card.read()
        if cc_name and cc_bytes:
            cc_path = archive_bytes(data_dir, "credit_card", cc_name, cc_bytes)
    gb_path: Path | None = None
    if goodbarber is not None:
        gb_name = (goodbarber.filename or "").strip()
        gb_bytes = await goodbarber.read()
        if gb_name and gb_bytes:
            gb_path = archive_bytes(data_dir, "goodbarber", gb_name, gb_bytes)
    stripe_path: Path | None = None
    shopify_pay_payouts_path: Path | None = None
    shopify_pay_tx_path: Path | None = None
    if stripe_payouts is not None:
        sp_name = (stripe_payouts.filename or "").strip()
        sp_bytes = await stripe_payouts.read()
        if sp_name and sp_bytes:
            stripe_path = archive_bytes(data_dir, "stripe", sp_name, sp_bytes)
    if shopify_payouts_csv is not None:
        sp_name = (shopify_payouts_csv.filename or "").strip()
        sp_bytes = await shopify_payouts_csv.read()
        if sp_name and sp_bytes:
            shopify_pay_payouts_path = archive_bytes(
                data_dir, "shopify_payments", sp_name, sp_bytes
            )
    if shopify_payment_transactions_csv is not None:
        st_name = (shopify_payment_transactions_csv.filename or "").strip()
        st_bytes = await shopify_payment_transactions_csv.read()
        if st_name and st_bytes:
            shopify_pay_tx_path = archive_bytes(
                data_dir, "shopify_payments", st_name, st_bytes
            )
    bank_path: Path | None = None
    if bank_pdf is not None:
        bk_name = (bank_pdf.filename or "").strip()
        bk_bytes = await bank_pdf.read()
        if bk_name and bk_bytes:
            bank_path = archive_bytes(data_dir, "bank", bk_name, bk_bytes)
    if (
        shop_path is None
        and ttk_path is None
        and klarna_path is None
        and cc_path is None
        and gb_path is None
        and stripe_path is None
        and shopify_pay_tx_path is None
        and bank_path is None
    ):
        return RedirectResponse(
            url="/?err="
            + quote(
                "Carica almeno un file: Shopify, TikTok, Klarna, carta, banca PDF, "
                "GoodBarber, Stripe payouts CSV o Shopify Payments (transazioni CSV).",
                safe="",
            ),
            status_code=303,
        )
    if shopify_pay_payouts_path is not None and shopify_pay_tx_path is None:
        return RedirectResponse(
            url="/?err="
            + quote(
                "Shopify Payments: serve anche il CSV transazioni "
                "(payment transactions export).",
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
    shopify_pay_msg = ""
    bank_msg = ""
    res = None
    if bank_path is not None:
        try:
            period = (bank_period or "").strip() or None
            bk = import_bank_pdf(
                pdf_path=bank_path,
                db_path=db,
                statement_period=period,
            )
            bank_msg = (
                f"Banca Sella: {bk.movements_seen} movimenti nel PDF, "
                f"{bk.inserted} nuovi, {bk.skipped} già presenti; "
                f"ricalssificati {bk.reclassified}, dedup {bk.deduped}."
            )
        except Exception as e:
            msg = quote(str(e), safe="")
            return RedirectResponse(url=f"/?bkerr={msg}", status_code=303)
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
    if shopify_pay_tx_path is not None:
        try:
            store = (shopify_payments_store or "VS").strip() or "VS"
            shp = import_shopify_payments_csv_exports(
                db,
                transactions_csv=shopify_pay_tx_path,
                payouts_csv=shopify_pay_payouts_path,
                export_source=store,
            )
            if shp.errors:
                raise ValueError(shp.errors[0])
            shopify_pay_msg = (
                f"Shopify Payments ({store}): {shp.payouts_inserted} payout nuovi, "
                f"{shp.payouts_updated} aggiornati; "
                f"{shp.lines_inserted} transazioni nuove, {shp.lines_updated} aggiornate "
                f"(da {shp.lines_seen} righe CSV)."
            )
        except Exception as e:
            msg = quote(str(e), safe="")
            return RedirectResponse(url=f"/?shpayerr={msg}", status_code=303)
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
    if shopify_pay_msg:
        q += "&shpayok=" + quote(shopify_pay_msg, safe="")
    if bank_msg:
        q += "&bkm=" + quote(bank_msg, safe="")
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
            payment_ids: set[str] = set()
            if "payment_id" in col_idx:
                for r in raw_rows:
                    raw_pid = r[col_idx["payment_id"]]
                    if raw_pid is not None and str(raw_pid).strip():
                        payment_ids.add(str(raw_pid).strip())
            pay_pick = [
                c
                for c in (
                    "tiktok_payment_id",
                    "recon_payment_initiation_date",
                    "recon_payment_date",
                    "recon_payment_amount",
                    "payment_status",
                )
                if c in pay_cols
            ]
            if pay_pick:
                sel = ", ".join(quote_ident(c) for c in pay_pick)
                order_col = (
                    quote_ident("recon_payment_date")
                    if "recon_payment_date" in pay_cols
                    else quote_ident(pay_pick[0])
                )
                pay_rows_raw: list[tuple] = []
                if payment_ids:
                    pid_cmp = _tiktok_payment_id_cmp_sql("tiktok_payment_id")
                    placeholders = ",".join("?" * len(payment_ids))
                    cur = conn.execute(
                        f"SELECT {sel} FROM {quote_ident('tiktok_payments')} "
                        f"WHERE {pid_cmp} IN ({placeholders}) "
                        f"ORDER BY ({order_col} IS NULL), {order_col} DESC",
                        sorted(payment_ids),
                    )
                    pay_rows_raw = cur.fetchall()
                if not pay_rows_raw and "tiktok_order_id" in pay_cols:
                    cur = conn.execute(
                        f"SELECT {sel} FROM {quote_ident('tiktok_payments')} "
                        f"WHERE {tid_cmp} = ? "
                        f"ORDER BY ({order_col} IS NULL), {order_col} DESC",
                        (tid,),
                    )
                    pay_rows_raw = cur.fetchall()
                payment_columns = [tiktok_browse_col_label(c) for c in pay_pick]
                payment_rows = [
                    tuple(_tiktok_detail_format_cell(c, row[i]) for i, c in enumerate(pay_pick))
                    for row in pay_rows_raw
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


_TRACK_STATUS_LABELS = {
    "preparation": "In preparazione",
    "in_transit": "Spedito / in viaggio",
    "delivered": "Consegnato",
    "giacenza": "In giacenza",
    "unknown": "Sconosciuto",
}

_ALERT_LABELS = {
    "ritardo": "In ritardo",
    "giacenza": "Giacenza",
    "costo_sped_anomalo": "Sped. > €6,90 (non disag.)",
    "costo_sped_basso_disagiata": "Sped. €6,90 su disag.",
    "da_chiudere_gls": "Da chiudere GLS",
}


def _enrich_monitor_row(row: dict[str, object]) -> dict[str, object]:
    out = dict(row)
    st = str(row.get("track_status") or "unknown")
    out["track_status_label"] = _TRACK_STATUS_LABELS.get(st, st)
    alerts = row.get("alerts") or []
    out["alerts_label"] = ", ".join(_ALERT_LABELS.get(a, a) for a in alerts if a)
    sd = row.get("ship_date")
    out["ship_date_it"] = _format_iso_date_to_it(str(sd)[:10] if sd else "") if sd else ""
    amt = row.get("shipping_amount_eur")
    is_dis = bool(row.get("is_disagiata"))
    out["shipping_cost_flag"] = ""
    out["shipping_cost_flag_class"] = ""
    if amt is not None:
        try:
            a = float(amt)
            if a > 6.95 and not is_dis:
                out["shipping_cost_flag"] = "!"
                out["shipping_cost_flag_class"] = "err"
            elif is_dis and a <= 6.95:
                out["shipping_cost_flag"] = "?"
                out["shipping_cost_flag_class"] = "muted"
        except (TypeError, ValueError):
            pass
    return out


@app.get("/shipping/monitor", response_class=HTMLResponse)
def shipping_monitor_page(request: Request):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    filt = (request.query_params.get("filter") or "active").strip().lower()
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        rows, total = fetch_monitor_page(conn, filter_kind=filt, limit=200, offset=0)
        stats = monitor_stats(conn)
        dis_count = count_disagiati(conn)
    finally:
        conn.close()
    display = [_enrich_monitor_row(r) for r in rows]
    filters = [
        ("active", "Attive"),
        ("shipped", "Spediti"),
        ("preparation", "In preparazione"),
        ("late", "Ritardo / giacenza"),
        ("problem", "Tutti gli alert"),
        ("delivered", "Consegnati"),
        ("all", "Tutte"),
        ("hidden", "Nascoste (accorpati)"),
    ]
    return templates.TemplateResponse(
        request,
        "shipping_monitor.html",
        {
            "rows": display,
            "total": total,
            "filter": filt,
            "filters": filters,
            "stats": stats,
            "disagiati_count": dis_count,
            "gls_ready": gls_labelservice_config_from_env().is_ready,
            "flash_ok": unquote(request.query_params.get("ok") or ""),
            "flash_err": unquote(request.query_params.get("err") or ""),
        },
    )


@app.post("/shipping/monitor/sync")
async def shipping_monitor_sync_post():
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/shipping/monitor?err=Database+non+trovato", status_code=303)
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        summary = sync_gls_shipment_monitor(conn, fetch_tracking=True)
        conn.commit()
    finally:
        conn.close()
    if summary.errors:
        return RedirectResponse(
            url=f"/shipping/monitor?{urlencode({'err': summary.errors[0]})}",
            status_code=303,
        )
    msg = (
        f"Sync: {summary.upserted} spedizioni, {summary.tracked} track aggiornati, "
        f"{summary.alerts} con alert, {summary.removed} rimosse (GLS {summary.gls_rows_seen} righe)."
    )
    return RedirectResponse(url=f"/shipping/monitor?{urlencode({'ok': msg})}", status_code=303)


@app.post("/shipping/monitor/import-disagiati")
async def shipping_monitor_import_disagiati(disagiati_pdf: UploadFile = File(...)):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/shipping/monitor?err=Database+non+trovato", status_code=303)
    data = await disagiati_pdf.read()
    if not data:
        return RedirectResponse("/shipping/monitor?err=PDF+vuoto", status_code=303)
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / (disagiati_pdf.filename or "disagiati.pdf")
        path.write_bytes(data)
        summary = import_gls_disagiati_pdf(db, path, replace=True)
    if summary.errors:
        return RedirectResponse(
            url=f"/shipping/monitor?{urlencode({'err': summary.errors[0]})}",
            status_code=303,
        )
    msg = f"Località disagiate: {summary.inserted} inserite, {summary.updated} aggiornate ({summary.rows_seen} righe)."
    return RedirectResponse(url=f"/shipping/monitor?{urlencode({'ok': msg})}", status_code=303)


@app.post("/shipping/monitor/hide")
async def shipping_monitor_hide_post(request: Request):
    form = await request.form()
    monitor_id = form.get("monitor_id")
    filt = (form.get("filter") or "active").strip()
    if not monitor_id:
        return RedirectResponse("/shipping/monitor?err=ID+non+valido", status_code=303)
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/shipping/monitor?err=Database+non+trovato", status_code=303)
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        ok = set_monitor_hidden(conn, int(monitor_id), hidden=True)
        conn.commit()
    finally:
        conn.close()
    if not ok:
        return RedirectResponse("/shipping/monitor?err=Spedizione+non+trovata", status_code=303)
    return RedirectResponse(
        url=f"/shipping/monitor?{urlencode({'filter': filt, 'ok': 'Spedizione+nascosta+dalla+lista'})}",
        status_code=303,
    )


@app.post("/shipping/monitor/unhide")
async def shipping_monitor_unhide_post(request: Request):
    form = await request.form()
    monitor_id = form.get("monitor_id")
    if not monitor_id:
        return RedirectResponse("/shipping/monitor?filter=hidden&err=ID+non+valido", status_code=303)
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/shipping/monitor?err=Database+non+trovato", status_code=303)
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        ok = set_monitor_hidden(conn, int(monitor_id), hidden=False)
        conn.commit()
    finally:
        conn.close()
    if not ok:
        return RedirectResponse("/shipping/monitor?filter=hidden&err=Spedizione+non+trovata", status_code=303)
    return RedirectResponse(
        url=f"/shipping/monitor?{urlencode({'filter': 'hidden', 'ok': 'Spedizione+ripristinata'})}",
        status_code=303,
    )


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
    senza_incasso_count = 0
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
            only_bonifico_unmatched = (
                request.query_params.get("only_bonifico_unmatched") or ""
            ).strip() in ("1", "true", "yes", "on")
            fetch_limit = page_size
            fetch_offset = offset
            if only_bonifico_unmatched:
                # Carica il range date intero, filtra i bonifici unmatched, poi pagina.
                fetch_limit = 10000
                fetch_offset = 0
            cols, rows = _fetch_bank_transactions_page(
                db,
                limit=fetch_limit,
                offset=fetch_offset,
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
            senza_incasso = (request.query_params.get("senza_incasso") or "").strip() == "1"
            include_zero_total = (
                (request.query_params.get("vedi_tutti") or "").strip() == "1"
                or (request.query_params.get("include_zero") or "").strip() == "1"
            )
            cols, rows, shopify_has_next, senza_incasso_count = _fetch_shopify_orders_browse(
                db,
                limit=page_size,
                offset=offset,
                from_date=from_date,
                to_date=to_date,
                order_search=order_q or None,
                total_min=t_min,
                total_max=t_max,
                omit_columns=BROWSE_OMIT_COLUMNS,
                filter_senza_incasso=senza_incasso,
                include_zero_total=include_zero_total,
            )
            receipt_docs: dict[int, dict[str, object]] = {}
            if rows:
                conn_docs = sqlite3.connect(db)
                try:
                    ensure_extended_schema(conn_docs)
                    receipt_docs = receipt_doc_info_by_order_ids(
                        conn_docs, [int(r[0]) for r in rows]
                    )
                finally:
                    conn_docs.close()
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
                tiktok_payment_ids=rec.get("tiktok_payment_ids"),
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
                    "order_label": rec.get("order_label"),
                    "booking_date": rec.get("booking_date"),
                    "reg_iva_suggested": "",
                    "bonifico_order_suggested": "",
                    "bonifico_order_suggested_detail": "",
                    "goodbarber_order_suggested": "",
                    "goodbarber_order_suggested_detail": "",
                    "match_warning": "",
                    "amount_delta": "",
                    "shopify_order_links": order_links,
                    "payment_gross": None,
                    "payment_commission": None,
                }
            )
        conn_pn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn_pn)
            _enrich_bank_rows_payment_totals(conn_pn, bank_rows)
            _enrich_bank_rows_bonifico_suggest(conn_pn, bank_rows)
            enrich_payment_rows_goodbarber_suggest(conn_pn, bank_rows, channel="bank")
            _enrich_bank_rows_match_validation(
                conn_pn,
                bank_rows,
                archive_dir=Path(
                    _default_receipt_archive_dir(get_work_year_from_request(request))
                ),
            )
            _enrich_pn_note_links(conn_pn, bank_rows)
        finally:
            conn_pn.close()
        only_bonifico_unmatched = (
            request.query_params.get("only_bonifico_unmatched") or ""
        ).strip() in ("1", "true", "yes", "on")
        if only_bonifico_unmatched:
            bank_rows = [
                r
                for r in bank_rows
                if r.get("bonifico_unmatched") or r.get("bonifico_no_candidate")
            ]
            bank_has_next = offset + page_size < len(bank_rows)
            bank_rows = bank_rows[offset : offset + page_size]
        else:
            bank_has_next = len(rows) >= page_size
        if only_bonifico_unmatched:
            bank_qs["only_bonifico_unmatched"] = "1"
            bank_return_url = "/browse/bank_transactions?" + urlencode(
                append_work_year_query(bank_qs, request)
            )
        return _browse_filter_response(
            request,
            "bank_transactions.html",
            {
                "rows": bank_rows,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": bank_has_next,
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
                "bank_accept_msg": unquote(request.query_params.get("ok") or ""),
                "bank_accept_err": unquote(request.query_params.get("err") or ""),
                "resume_id": _parse_resume_id(request),
                "only_bonifico_unmatched": only_bonifico_unmatched,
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
                "cc_import_err": unquote(request.query_params.get("cce") or ""),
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
        senza_incasso_q = (request.query_params.get("senza_incasso") or "").strip() == "1"
        vedi_tutti_q = (request.query_params.get("vedi_tutti") or "").strip() == "1"
        include_zero_q = (request.query_params.get("include_zero") or "").strip() == "1"
        show_zero_totals = vedi_tutti_q or include_zero_q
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
        if senza_incasso_q:
            fp["senza_incasso"] = "1"
        shopify_filter_qs_relevant = urlencode(fp)
        if show_zero_totals:
            fp["vedi_tutti"] = "1"
        shopify_filter_qs = urlencode(fp)
        has_filters = bool(
            from_date_q
            or to_date_q
            or order_q
            or total_min_q
            or total_max_q
            or senza_incasso_q
            or show_zero_totals
        )
        return templates.TemplateResponse(
            request,
            "shopify_orders_browse.html",
            {
                "columns": cols,
                "rows": rows,
                "receipt_docs": receipt_docs,
                "page": page,
                "page_size": page_size,
                "has_prev": page > 1,
                "has_next": shopify_has_next if shopify_has_next is not None else False,
                "from_date": from_date_q,
                "to_date": to_date_q,
                "order_q": order_q,
                "total_min": total_min_q,
                "total_max": total_max_q,
                "senza_incasso": senza_incasso_q,
                "vedi_tutti": show_zero_totals,
                "senza_incasso_count": senza_incasso_count,
                "shopify_filter_qs": shopify_filter_qs,
                "shopify_filter_qs_relevant": shopify_filter_qs_relevant,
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
            regiva_saves = _process_regiva_form_saves(
                conn, form, table="credit_card_transactions"
            )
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
            regiva_saves = _process_regiva_form_saves(conn, form, table="paypal_transactions")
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
            regiva_saves = _process_regiva_form_saves(conn, form, table="bank_transactions")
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


def _pn_note_notes_by_reg_values(
    db_path: Path, reg_values: list[str] | tuple[str, ...]
) -> dict[str, str]:
    """Mappa valore Reg PN → testo Note della nota PN collegata."""
    regs = sorted({str(v).strip() for v in reg_values if str(v or "").strip()})
    if not regs:
        return {}
    conn = sqlite3.connect(db_path)
    try:
        ensure_extended_schema(conn)
        out: dict[str, str] = {}
        digit_regs = [r for r in regs if r.isdigit()]
        if digit_regs:
            placeholders = ",".join("?" * len(digit_regs))
            for note_id, notes in conn.execute(
                f"SELECT id, notes FROM pn_notes WHERE id IN ({placeholders})",
                [int(x) for x in digit_regs],
            ):
                text = str(notes or "").strip()
                if text:
                    out[str(int(note_id))] = text
        missing = [r for r in regs if r not in out]
        if missing:
            by_reg = pn_note_ids_by_reg(conn, missing)
            note_ids = sorted(set(by_reg.values()))
            if note_ids:
                placeholders = ",".join("?" * len(note_ids))
                notes_by_id = {
                    int(nid): str(notes or "").strip()
                    for nid, notes in conn.execute(
                        f"SELECT id, notes FROM pn_notes WHERE id IN ({placeholders})",
                        note_ids,
                    )
                }
                for reg, nid in by_reg.items():
                    text = notes_by_id.get(int(nid), "")
                    if text and reg not in out:
                        out[reg] = text
        return out
    finally:
        conn.close()


def _bank_print_export_rows(
    db: Path,
    *,
    query: str,
    from_date: str | None,
    to_date: str | None,
) -> list[dict[str, object]]:
    """Righe condivise tra stampa PDF ed export Excel transazioni banca."""
    raw_rows = _fetch_bank_transactions_print(
        db,
        query=query,
        from_date=from_date,
        to_date=to_date,
    )
    notes_by_reg = _pn_note_notes_by_reg_values(
        db, [str(r["reg_iva"] or "") for r in raw_rows]
    )
    rows: list[dict[str, object]] = []
    for r in raw_rows:
        ref = str(r["reconcile_ref"] or "")
        reg = str(r["reg_iva"] or "").strip()
        order_links = _shopify_order_links_for_bank_row(
            db,
            reconcile_ref=ref,
            shopify_payout_ids=r["shopify_payout_ids"],
            shopify_order_labels=r["shopify_order_labels"],
            tiktok_payment_ids=r["tiktok_payment_ids"],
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
                "reconcile_ref": ref,
                "reg_iva": reg,
                "note_pn": notes_by_reg.get(reg, ""),
                "shopify_order_links": order_links,
            }
        )
    return rows


def _build_bank_transactions_xlsx(
    rows: list[dict[str, object]],
    *,
    q: str,
    from_date: str,
    to_date: str,
) -> bytes:
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Banca"

    header_font = Font(bold=True, color="1F3A5F")
    header_fill = PatternFill("solid", fgColor="D6E4F0")
    thin = Side(style="thin", color="B8C9DB")
    header_border = Border(bottom=thin)

    meta_bits = ["Transazioni banca"]
    if from_date or to_date:
        meta_bits.append(f"Periodo: {from_date or '…'} – {to_date or '…'}")
    if q:
        meta_bits.append(f'Ricerca: "{q}"')
    meta_bits.append(f"Generato: {datetime.now().strftime('%d/%m/%Y %H:%M')}")
    ws.append([" · ".join(meta_bits)])
    ws.cell(row=1, column=1).font = Font(italic=True, color="666666")

    headers = [
        "prog.",
        "data_contab",
        "data_valuta",
        "periodo",
        "descrizione",
        "uscite",
        "entrate",
        "ordini",
        "reg pn",
        "Note",
    ]
    ws.append(headers)
    header_row = ws.max_row
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=header_row, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.border = header_border
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for r in rows:
        links = r.get("shopify_order_links") or []
        if links:
            orders = ", ".join(str(label) for _oid, label in links)
        else:
            orders = str(r.get("shopify_order_labels") or "")
        ws.append(
            [
                r.get("progressivo"),
                r.get("data_contabile") or "",
                r.get("data_valuta") or "",
                r.get("statement_period") or "",
                r.get("description") or "",
                r.get("debit"),
                r.get("credit"),
                orders,
                r.get("reg_iva") or "",
                r.get("note_pn") or "",
            ]
        )
        row_idx = ws.max_row
        for col in (6, 7):
            cell = ws.cell(row=row_idx, column=col)
            if cell.value is not None and cell.value != "":
                try:
                    cell.value = float(cell.value)
                    cell.number_format = "#,##0.00"
                except (TypeError, ValueError):
                    pass
        ws.cell(row=row_idx, column=5).alignment = Alignment(
            wrap_text=True, vertical="top"
        )
        ws.cell(row=row_idx, column=10).alignment = Alignment(
            wrap_text=True, vertical="top"
        )

    widths = [10, 12, 12, 14, 42, 10, 10, 18, 10, 40]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A3"

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


@app.get("/bank/print", response_class=HTMLResponse)
def bank_print(request: Request, q: str = ""):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    bank_from, bank_to, _ = bank_browse_dates(request, section="bank")
    rows = _bank_print_export_rows(
        db,
        query=q.strip(),
        from_date=bank_from or None,
        to_date=bank_to or None,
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


@app.get("/bank/export.xlsx")
def bank_export_xlsx(request: Request, q: str = ""):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    bank_from, bank_to, _ = bank_browse_dates(request, section="bank")
    q_clean = q.strip()
    rows = _bank_print_export_rows(
        db,
        query=q_clean,
        from_date=bank_from or None,
        to_date=bank_to or None,
    )
    body = _build_bank_transactions_xlsx(
        rows,
        q=q_clean,
        from_date=bank_from or "",
        to_date=bank_to or "",
    )
    filename = f"transazioni_banca_{date.today().isoformat()}.xlsx"
    return Response(
        content=body,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _report_incassi_browse_section(canale: str) -> str:
    return {
        "bank": "bank",
        "paypal": "paypal",
        "card": "credit_card",
        "mancanti": "report_incassi_mancanti",
    }.get(normalize_report_channel(canale), "bank")


def _report_incassi_mancanti_year(request: Request) -> int:
    wy = get_work_year_from_request(request)
    if wy is not None:
        return wy
    raw = (request.query_params.get("year") or "").strip()
    if raw.isdigit() and 1990 <= int(raw) <= 2100:
        return int(raw)
    from_date, _to, _c = _report_incassi_date_range(request, "bank")
    if from_date and len(from_date) >= 4 and from_date[:4].isdigit():
        return int(from_date[:4])
    return 2026


def _report_incassi_date_range(request: Request, canale: str) -> tuple[str, str, bool]:
    return report_incassi_dates(
        request, section=_report_incassi_browse_section(canale)
    )


def _report_incassi_bank_rows(
    db: Path,
    *,
    from_date: str | None,
    to_date: str | None,
    query: str,
    work_year: int | None = None,
) -> list[dict[str, object]]:
    raw_rows = _fetch_bank_transactions_print(
        db,
        query=query.strip(),
        from_date=from_date or None,
        to_date=to_date or None,
    )
    rows: list[dict[str, object]] = [
        _report_incassi_build_bank_row(db, r) for r in raw_rows
    ]
    _report_incassi_enrich_rows(db, rows, channel="bank", work_year=work_year)
    return rows


def _report_incassi_build_bank_row(db: Path, r: sqlite3.Row) -> dict[str, object]:
    ref = str(r["reconcile_ref"] or "")
    order_links = _shopify_order_links_for_bank_row(
        db,
        reconcile_ref=ref,
        shopify_payout_ids=r["shopify_payout_ids"],
        shopify_order_labels=r["shopify_order_labels"],
        tiktok_payment_ids=r["tiktok_payment_ids"],
    )
    return {
        "progressivo": r["progressivo"],
        "id": r["id"],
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
        "order_label": r["order_label"],
        "booking_date": r["booking_date"],
        "reg_iva_suggested": "",
        "match_warning": "",
        "report_note": str(r["report_note"] or ""),
        "shopify_order_links": order_links,
    }


def _report_incassi_build_paypal_row(db: Path, r: sqlite3.Row) -> dict[str, object]:
    ref = str(r["reconcile_ref"] or "")
    order_links = _shopify_order_links_for_bank_row(
        db,
        reconcile_ref=ref,
        shopify_payout_ids=None,
        shopify_order_labels=r["shopify_order_labels"],
    )
    return {
        "progressivo": r["progressivo"],
        "id": r["id"],
        "data_contabile": _format_iso_date_to_it(r["booking_date"]),
        "data_valuta": _format_iso_date_to_it(r["value_date"]),
        "description": r["description"],
        "debit": r["debit"],
        "credit": r["credit"],
        "fee_amount": r["fee_amount"],
        "shopify_order_labels": r["shopify_order_labels"],
        "reconcile_ref": ref,
        "reg_iva": str(r["reg_iva"] or ""),
        "reg_iva_suggested": "",
        "match_warning": "",
        "report_note": str(r["report_note"] or ""),
        "shopify_order_links": order_links,
    }


def _report_incassi_build_card_row(db: Path, r: sqlite3.Row) -> dict[str, object]:
    ref = str(r["reconcile_ref"] or "")
    order_links = _shopify_order_links_for_bank_row(
        db,
        reconcile_ref=ref,
        shopify_payout_ids=None,
        shopify_order_labels=None,
    )
    return {
        "progressivo": r["progressivo"],
        "id": r["id"],
        "operation_date_it": _format_iso_date_to_it(r["operation_date"]),
        "booking_date_it": _format_iso_date_to_it(r["booking_date"]),
        "card_reference": r["card_reference"],
        "description": r["description"],
        "amount_eur": r["amount_eur"],
        "debit": r["debit"],
        "credit": r["credit"],
        "currency_original": r["currency_original"],
        "amount_original": r["amount_original"],
        "commission": r["commission"],
        "reconcile_ref": ref,
        "reg_iva": str(r["reg_iva"] or ""),
        "reg_iva_suggested": "",
        "match_warning": "",
        "report_note": str(r["report_note"] or ""),
        "shopify_order_links": order_links,
    }


def _report_incassi_enrich_rows(
    db: Path,
    rows: list[dict[str, object]],
    *,
    channel: str,
    work_year: int | None = None,
) -> None:
    """Arricchisce righe report incassi (REGIVA, fee, note utente).

    Non esegue ``_enrich_bank_rows_match_validation``: valida ogni ordine contro
    il PDF ricevuta ed è molto costosa su centinaia di movimenti annui; le note
    di sistema restano vuote e si mostra solo ``report_note`` salvata dall'utente.
    """
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        _enrich_bank_rows_regiva_suggest(conn, rows)
        if channel == "bank":
            _enrich_bank_rows_bonifico_suggest(conn, rows)
        _enrich_pn_note_links(conn, rows, preferred_year=work_year)
        for row in rows:
            apply_report_incassi_fields(conn, row, channel=channel)
    finally:
        conn.close()


def _report_incassi_row_by_id(
    db: Path,
    *,
    canale: str,
    row_id: int,
    work_year: int | None = None,
) -> dict[str, object] | None:
    channel = normalize_report_channel(canale)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        ensure_extended_schema(conn)
        if channel == "paypal":
            r = conn.execute(
                """
                SELECT
                  1 AS progressivo,
                  id, booking_date, value_date, description, debit, credit, fee_amount,
                  shopify_order_labels, reconcile_ref, reg_iva, report_note
                FROM paypal_transactions WHERE id = ?
                """,
                (row_id,),
            ).fetchone()
            if r is None:
                return None
            row = _report_incassi_build_paypal_row(db, r)
        elif channel == "card":
            r = conn.execute(
                """
                SELECT
                  1 AS progressivo,
                  id, operation_date, booking_date, card_reference, description,
                  amount_eur, debit, credit, currency_original, amount_original,
                  commission, reg_iva, reconcile_ref, report_note
                FROM credit_card_transactions WHERE id = ?
                """,
                (row_id,),
            ).fetchone()
            if r is None:
                return None
            row = _report_incassi_build_card_row(db, r)
        else:
            r = conn.execute(
                """
                SELECT
                  1 AS progressivo,
                  id, booking_date, value_date, statement_period, description,
                  debit, credit, shopify_order_labels, tiktok_payment_ids,
                  shopify_payout_ids, tiktok_fee_amount, reconcile_ref, reg_iva,
                  order_label, report_note
                FROM bank_transactions WHERE id = ?
                """,
                (row_id,),
            ).fetchone()
            if r is None:
                return None
            row = _report_incassi_build_bank_row(db, r)
    finally:
        conn.close()
    _report_incassi_enrich_rows(db, [row], channel=channel, work_year=work_year)
    return row


def _report_incassi_paypal_rows(
    db: Path,
    *,
    from_date: str | None,
    to_date: str | None,
    query: str,
    work_year: int | None = None,
) -> list[dict[str, object]]:
    raw_rows = _fetch_paypal_transactions_report(
        db,
        query=query.strip(),
        from_date=from_date or None,
        to_date=to_date or None,
    )
    rows: list[dict[str, object]] = [
        _report_incassi_build_paypal_row(db, r) for r in raw_rows
    ]
    _report_incassi_enrich_rows(db, rows, channel="paypal", work_year=work_year)
    return rows


def _report_incassi_card_rows(
    db: Path,
    *,
    from_date: str | None,
    to_date: str | None,
    query: str,
    work_year: int | None = None,
) -> list[dict[str, object]]:
    raw_rows = _fetch_credit_card_transactions_report(
        db,
        query=query.strip(),
        from_date=from_date or None,
        to_date=to_date or None,
    )
    rows: list[dict[str, object]] = [
        _report_incassi_build_card_row(db, r) for r in raw_rows
    ]
    _report_incassi_enrich_rows(db, rows, channel="card", work_year=work_year)
    return rows


def _report_incassi_rows(
    db: Path,
    *,
    canale: str,
    from_date: str | None,
    to_date: str | None,
    query: str,
    work_year: int | None = None,
) -> list[dict[str, object]]:
    if canale == "paypal":
        return _report_incassi_paypal_rows(
            db,
            from_date=from_date,
            to_date=to_date,
            query=query,
            work_year=work_year,
        )
    if canale == "card":
        return _report_incassi_card_rows(
            db,
            from_date=from_date,
            to_date=to_date,
            query=query,
            work_year=work_year,
        )
    return _report_incassi_bank_rows(
        db,
        from_date=from_date,
        to_date=to_date,
        query=query,
        work_year=work_year,
    )


def _registro_corrispettivi_year(request: Request, year: int | None = None) -> int:
    if year is not None and 1990 <= year <= 2100:
        return year
    wy = get_work_year_from_request(request)
    if wy is not None:
        return wy
    return 2026


@app.get("/registro-corrispettivi", response_class=HTMLResponse)
def registro_corrispettivi_page(request: Request, year: int | None = None):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    selected_year = _registro_corrispettivi_year(request, year)
    rows, stats = load_registro_corrispettivi(db, selected_year)
    summary = registro_corrispettivi_summary(rows, stats)
    return templates.TemplateResponse(
        request,
        "registro_corrispettivi.html",
        {
            **_work_year_template_context(request),
            "year": selected_year,
            "rows": rows,
            "summary": summary,
            "preview_columns": registro_preview_columns(rows),
            "export_url": f"/registro-corrispettivi/export?year={selected_year}",
            "flash_ok": unquote(request.query_params.get("ok") or ""),
            "flash_err": unquote(request.query_params.get("err") or ""),
        },
    )


@app.get("/registro-corrispettivi/export")
def registro_corrispettivi_export(request: Request, year: int | None = None):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    selected_year = _registro_corrispettivi_year(request, year)
    body = export_registro_corrispettivi_bytes(db, selected_year)
    filename = registro_corrispettivi_filename(selected_year)
    return Response(
        content=body,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/report/incassi", response_class=HTMLResponse)
def report_incassi_page(request: Request, canale: str = "bank", q: str = ""):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    channel = normalize_report_channel(canale)
    section = _report_incassi_browse_section(channel)
    query = saved_browse_query(request, section=section, query=q.strip())
    work_year = get_work_year_from_request(request)
    from_date, to_date, custom_filter = _report_incassi_date_range(request, channel)
    mancanti_year = _report_incassi_mancanti_year(request)
    if channel == "mancanti":
        rows = load_report_incassi_mancanti(db, mancanti_year, query=query)
        missing_receipt_count = 0
    else:
        rows = _report_incassi_rows(
            db,
            canale=channel,
            from_date=from_date or None,
            to_date=to_date or None,
            query=query,
            work_year=work_year,
        )
        missing_receipt_count = len(missing_receipt_order_ids_from_report_rows(rows))
    incasso_summary = load_incasso_closure_summary(db, mancanti_year)
    qs_base: dict[str, str] = {"canale": channel}
    if query:
        qs_base["q"] = query
    if custom_filter and channel != "mancanti":
        qs_base[BANK_APPLY_FILTER_QS] = "1"
        qs_base["from_date"] = from_date
        qs_base["to_date"] = to_date
    reset_qs = dict(qs_base)
    reset_qs[BROWSE_CLEAR_FILTER_QS] = "1"
    mostra_tutti_active = report_incassi_skip_work_year(request)
    mostra_tutti_qs = dict(qs_base)
    mostra_tutti_qs[REPORT_INCASSI_MOSTRA_TUTTI_QS] = "1"
    tab_qs = {k: v for k, v in qs_base.items() if k != "canale"}
    return _browse_filter_response(
        request,
        "report_incassi.html",
        {
            "canale": channel,
            "rows": rows,
            "columns": REPORT_COLUMNS_BY_CHANNEL[channel],
            "q": query,
            "from_date": from_date,
            "to_date": to_date,
            "custom_filter": custom_filter,
            "missing_receipt_count": missing_receipt_count,
            "mancanti_year": mancanti_year,
            "incasso_summary": incasso_summary,
            "mostra_tutti_active": mostra_tutti_active,
            "flash_gmr": unquote(request.query_params.get("gmr") or ""),
            "flash_gmr_err": unquote(request.query_params.get("gmr_err") or ""),
            "export_url": "/report/incassi/export.csv?"
            + urlencode(append_report_incassi_query(qs_base, request)),
            "reset_url": "/report/incassi?"
            + urlencode(append_report_incassi_query(reset_qs, request)),
            "mostra_tutti_url": "/report/incassi?"
            + urlencode(append_report_incassi_query(mostra_tutti_qs, request)),
            "tab_urls": {
                c: "/report/incassi?"
                + urlencode(
                    append_report_incassi_query({**tab_qs, "canale": c}, request)
                )
                for c in ("bank", "paypal", "card", "mancanti")
            },
        },
        section=section,
        from_date=from_date,
        to_date=to_date,
        custom=custom_filter,
        q=query,
    )


@app.post("/report/incassi/generate-missing-receipts")
async def report_incassi_generate_missing_receipts(
    request: Request, canale: str = "bank", q: str = ""
):
    """Genera ricevute per ordini senza ricevuta nel filtro report incassi corrente."""
    db = _db_path()
    data_dir = _data_dir()
    channel = normalize_report_channel(canale)
    section = _report_incassi_browse_section(channel)
    query = saved_browse_query(request, section=section, query=q.strip())
    work_year = get_work_year_from_request(request)
    from_date, to_date, custom_filter = _report_incassi_date_range(request, channel)
    qs_base: dict[str, str] = {"canale": channel}
    if query:
        qs_base["q"] = query
    if custom_filter:
        qs_base[BANK_APPLY_FILTER_QS] = "1"
        qs_base["from_date"] = from_date
        qs_base["to_date"] = to_date
    return_base = "/report/incassi?" + urlencode(
        append_report_incassi_query(qs_base, request)
    )
    try:
        if not db.exists():
            raise ValueError("Database non trovato")
        rows = _report_incassi_rows(
            db,
            canale=channel,
            from_date=from_date or None,
            to_date=to_date or None,
            query=query,
            work_year=work_year,
        )
        generated, skipped, errors = generate_missing_receipts_for_orders(
            db_path=db,
            report_rows=rows,
            data_dir=data_dir,
        )
        parts: list[str] = []
        if generated:
            parts.append(f"{generated} ricevute generate")
        if skipped:
            parts.append(f"{skipped} già presenti")
        if not generated and not skipped and not errors:
            parts.append("Nessun ordine senza ricevuta nel filtro corrente")
        if errors:
            parts.append(f"{len(errors)} errori")
        msg = "; ".join(parts) if parts else "Nessuna operazione"
        qs = urlencode({"gmr": msg})
        if errors:
            detail = "; ".join(f"#{oid}: {em}" for oid, em in errors[:5])
            if len(errors) > 5:
                detail += f" … (+{len(errors) - 5})"
            qs += "&" + urlencode({"gmr_err": detail})
    except Exception as e:
        _log.exception("report_incassi_generate_missing_receipts failed")
        qs = urlencode({"gmr_err": str(e)})
    sep = "&" if "?" in return_base else "?"
    return RedirectResponse(url=f"{return_base}{sep}{qs}", status_code=303)


@app.get("/report/incassi/export.csv")
def report_incassi_export(request: Request, canale: str = "bank", q: str = ""):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    channel = normalize_report_channel(canale)
    section = _report_incassi_browse_section(channel)
    query = saved_browse_query(request, section=section, query=q.strip())
    work_year = get_work_year_from_request(request)
    from_date, to_date, _custom = _report_incassi_date_range(request, channel)
    if channel == "mancanti":
        rows = load_report_incassi_mancanti(
            db, _report_incassi_mancanti_year(request), query=query
        )
    else:
        rows = _report_incassi_rows(
            db,
            canale=channel,
            from_date=from_date or None,
            to_date=to_date or None,
            query=query,
            work_year=work_year,
        )
    body = report_incassi_csv(rows, channel)
    filename = f"report_incassi_{channel}.csv"
    return Response(
        content="\ufeff" + body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _pn_notes_redirect_qs(
    *,
    note_dates: list[str] | None = None,
    from_date: str = "",
    to_date: str = "",
    status: str = "open",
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
        "status": status or "open",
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
        status=extra.get("status") or (request.query_params.get("status") or "open"),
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
    status: str = "open",
    q: str = "",
) -> dict[str, str]:
    qs: dict[str, str] = {"apply_filter": "1", "status": (status or "open").strip() or "open"}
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
        status=(request.query_params.get("status") or "open").strip(),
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
        qs["status"] = "open"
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
        "next_year_flag": bool(row.get("next_year_flag")),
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
    link_labels = [
        str(lbl).strip()
        for _oid, lbl in (row.get("shopify_order_links") or [])
        if str(lbl or "").strip() and is_shopify_order_label(str(lbl))
    ]
    if link_labels:
        seen = set(labels)
        merged = list(labels)
        for lbl in link_labels:
            if lbl not in seen:
                merged.append(lbl)
                seen.add(lbl)
        labels = merged
    payout_ids = _payout_ids_for_bank_order_links(
        str(row.get("reconcile_ref") or ""),
        row.get("shopify_payout_ids"),
    )
    if payout_ids:
        payout_text = _shopify_order_labels_from_payout_ids(conn, payout_ids) or ""
        payout_labels = effective_order_labels(payout_text, None)
        seen = set(labels)
        merged = list(labels)
        for pl in payout_labels:
            if pl not in seen:
                merged.append(pl)
                seen.add(pl)
        labels = merged
    if labels:
        return labels
    tt_pids = _parse_tiktok_payment_ids_from_bank(
        row.get("reconcile_ref"),
        row.get("tiktok_payment_ids"),
    )
    if not tt_pids:
        return labels
    tt_links = _shopify_order_links_from_tiktok_payment_ids(conn, tt_pids)
    seen = set(labels)
    merged = list(labels)
    for _sid, lbl in tt_links:
        if lbl and lbl not in seen:
            merged.append(lbl)
            seen.add(lbl)
    return merged


def _bank_row_is_tiktok_match(row: dict[str, object]) -> bool:
    """Delta importo banca: solo incassi TikTok (promo con settlement ≠ ordine SH)."""
    ref_u = str(row.get("reconcile_ref") or "").strip().upper()
    if ref_u.startswith("TT:"):
        return True
    return bool(
        _parse_tiktok_payment_ids_from_bank(
            row.get("reconcile_ref"),
            row.get("tiktok_payment_ids"),
        )
    )


def _enrich_bank_rows_match_validation(
    conn: sqlite3.Connection,
    rows: list[dict[str, object]],
    *,
    archive_dir: Path,
) -> None:
    """Delta importo banca vs ordini collegati (colonna Delta, non RegPN)."""
    _ = archive_dir
    for row in rows:
        row.setdefault("match_warning", "")
        row.setdefault("amount_delta", "")
        if not _bank_row_is_tiktok_match(row):
            continue
        links = row.get("shopify_order_links") or []
        order_ids = [int(oid) for oid, _lbl in links if oid]
        if not order_ids:
            continue
        try:
            credit = float(row.get("credit") or 0)
        except (TypeError, ValueError):
            continue
        if is_bank_outgoing_movement(
            row.get("description"), row.get("debit"), row.get("credit")
        ):
            continue
        if credit <= 0:
            continue
        totals: list[float] = []
        placeholders = ",".join("?" * len(order_ids))
        for _sid, total in conn.execute(
            f"""
            SELECT shopify_order_id, total_sales
            FROM shopify_orders
            WHERE shopify_order_id IN ({placeholders})
            """,
            order_ids,
        ).fetchall():
            if total is not None:
                try:
                    totals.append(float(total))
                except (TypeError, ValueError):
                    pass
        amount_ok, amount_reason = bank_credit_matches_order_totals(credit, totals)
        if not amount_ok:
            row["amount_delta"] = amount_reason


def _shopify_order_gross_total(
    conn: sqlite3.Connection,
    order_ids: list[int],
) -> float | None:
    if not order_ids:
        return None
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_orders'"
    )
    if cur.fetchone() is None:
        return None
    placeholders = ",".join("?" * len(order_ids))
    row = conn.execute(
        f"""
        SELECT SUM(COALESCE(total_sales, 0))
        FROM shopify_orders
        WHERE shopify_order_id IN ({placeholders})
        """,
        order_ids,
    ).fetchone()
    if row is None or row[0] is None:
        return None
    total = float(row[0])
    if abs(total) < 0.0001:
        return None
    return round(total, 2)


def _shopify_payout_gross_total(
    conn: sqlite3.Connection,
    payout_ids: list[str],
) -> float | None:
    if not payout_ids:
        return None
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_payments'"
    )
    if cur.fetchone() is None:
        return None
    placeholders = ",".join("?" * len(payout_ids))
    row = conn.execute(
        f"""
        SELECT SUM(COALESCE(gross_amount, 0))
        FROM shopify_payments
        WHERE shopify_payout_id IN ({placeholders})
        """,
        payout_ids,
    ).fetchone()
    if row is None or row[0] is None:
        return None
    total = float(row[0])
    if abs(total) < 0.0001:
        return None
    return round(total, 2)


def _enrich_bank_rows_payment_totals(
    conn: sqlite3.Connection,
    rows: list[dict[str, object]],
) -> None:
    """Lordo e commissione del pagamento collegato (TikTok fee, Shopify payout, ordini SH)."""
    for row in rows:
        commission = fee_eur_bank(
            conn,
            tiktok_fee_amount=row.get("tiktok_fee_amount"),
            reconcile_ref=row.get("reconcile_ref"),
            shopify_payout_ids=row.get("shopify_payout_ids"),
        )
        row["payment_commission"] = commission

        gross: float | None = None
        credit = _parse_amount_eur_like(row.get("credit"))
        if credit is not None and commission is not None:
            gross = round(credit + commission, 2)

        if gross is None:
            payout_ids = parse_shopify_payout_ids(
                reconcile_ref=row.get("reconcile_ref"),
                shopify_payout_ids=row.get("shopify_payout_ids"),
            )
            gross = _shopify_payout_gross_total(conn, payout_ids)

        if gross is None:
            order_ids: list[int] = []
            for oid_raw, _lbl in row.get("shopify_order_links") or []:
                try:
                    oid = int(oid_raw)
                except (TypeError, ValueError):
                    continue
                if oid > 0:
                    order_ids.append(oid)
            if not order_ids:
                order_ids = _shopify_order_ids_from_reconcile_ref(
                    str(row.get("reconcile_ref") or "")
                )
            gross = _shopify_order_gross_total(conn, order_ids)

        row["payment_gross"] = gross


def _enrich_bank_rows_regiva_suggest(
    conn: sqlite3.Connection,
    rows: list[dict[str, object]],
) -> None:
    """Suggerisce reg IVA da indice ricevute; colonna ordini resta sempre l'ordine Shopify."""
    for row in rows:
        order_lbls = _order_labels_for_bank_regiva_suggest(conn, row)
        labels_for_suggest = ""
        if order_lbls:
            labels_for_suggest = "|".join(order_lbls)
            row["shopify_order_labels"] = labels_for_suggest
        suggested = suggest_regiva_for_bank_row(
            conn,
            reconcile_ref=row.get("reconcile_ref"),
            shopify_order_labels=labels_for_suggest or row.get("shopify_order_labels"),
            order_label=labels_for_suggest or row.get("order_label"),
            shopify_payout_ids=row.get("shopify_payout_ids"),
            tiktok_payment_ids=row.get("tiktok_payment_ids"),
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


def _bank_row_platform_payout_unreconciled(row: dict[str, object]) -> bool:
    """Payout piattaforma (PayPal/Stripe/Google) in entrata non ancora riconciliato."""
    try:
        credit = float(row.get("credit") or 0)
    except (TypeError, ValueError):
        return False
    if credit <= 0:
        return False
    if not is_platform_incoming_bonifico(row.get("description")):
        return False
    if str(row.get("shopify_order_labels") or "").strip():
        return False
    if str(row.get("reconcile_ref") or "").strip():
        return False
    if str(row.get("shopify_payout_ids") or "").strip():
        return False
    if str(row.get("reg_iva") or "").strip():
        return False
    return True


def _enrich_bank_rows_bonifico_suggest(
    conn: sqlite3.Connection,
    rows: list[dict[str, object]],
) -> None:
    """Suggerisce ordini Shopify per bonifici privati non abbinate (solo UI)."""
    from tiktok_shopify_reconcile.bank_match import shopify_order_ids_assigned_on_bank

    for row in rows:
        row.setdefault("bonifico_order_suggested", "")
        row.setdefault("bonifico_order_suggested_detail", "")
        row.setdefault("bonifico_order_candidates", [])
        row.setdefault("bonifico_unmatched", False)
        row.setdefault("bonifico_no_candidate", False)
        row.setdefault("platform_payout_unmatched", False)
        # Payout piattaforma non riconciliato: va evidenziato (gestione manuale).
        row["platform_payout_unmatched"] = _bank_row_platform_payout_unreconciled(row)
        if not _bank_row_unmatched_for_bonifico(row):
            continue
        # Bonifico privato in entrata ancora da riconciliare (nessun ordine
        # abbinato e nessun reg PN assegnato): lo evidenziamo nella UI.
        row["bonifico_unmatched"] = not str(row.get("reg_iva") or "").strip()
        try:
            bank_id = int(row.get("id")) if row.get("id") is not None else None
        except (TypeError, ValueError):
            bank_id = None
        assigned = shopify_order_ids_assigned_on_bank(conn, exclude_bank_id=bank_id)
        candidates = suggest_shopify_orders_for_bonifico(
            conn,
            credit=row.get("credit"),
            booking_date=row.get("data_contabile") or row.get("booking_date"),
            description=row.get("description"),
            exclude_bank_id=bank_id,
            assigned_order_ids=assigned,
        )
        text = format_bonifico_order_suggestion(candidates)
        row["bonifico_order_candidates"] = candidates[:5]
        if text:
            row["bonifico_order_suggested"] = text
            row["bonifico_order_suggested_detail"] = bonifico_suggestion_detail(
                candidates,
                payer=extract_bonifico_payer_name(row.get("description")),
                regiva_display="",
            )
        # Nessun ordine candidato: richiede riconciliazione manuale → evidenza forte.
        row["bonifico_no_candidate"] = bool(row["bonifico_unmatched"]) and not text


def _enrich_pn_note_links(
    conn: sqlite3.Connection,
    rows: list[dict[str, object]],
    *,
    preferred_year: int | None = None,
) -> None:
    reg_map = pn_note_ids_by_reg(
        conn,
        [str(r.get("reg_iva") or "") for r in rows],
        preferred_year=preferred_year,
    )
    note_ids = sorted({int(nid) for nid in reg_map.values() if nid})
    notes_by_id: dict[int, str] = {}
    if note_ids:
        placeholders = ",".join("?" * len(note_ids))
        for note_id, notes in conn.execute(
            f"""
            SELECT id, COALESCE(notes, '')
            FROM pn_notes
            WHERE id IN ({placeholders})
            """,
            note_ids,
        ).fetchall():
            notes_by_id[int(note_id)] = str(notes or "").strip()
    for row in rows:
        reg = str(row.get("reg_iva") or "").strip()
        note_id = reg_map.get(reg)
        row["pn_note_id"] = note_id
        row["pn_note"] = notes_by_id.get(int(note_id), "") if note_id else ""


def _process_regiva_form_saves(
    conn: sqlite3.Connection,
    form,
    *,
    table: str,
) -> list[tuple[int, str]]:
    """Salva reg_iva su estratto conto e propaga reg_pn sulla nota PN collegata."""
    regiva_saves: list[tuple[int, str]] = []
    for key, value in form.items():
        if not isinstance(key, str) or not key.startswith("regiva_"):
            continue
        try:
            tx_id = int(key[7:])
        except ValueError:
            continue
        val = str(value).strip() if value is not None else ""
        old_row = conn.execute(
            f"SELECT {quote_ident('reg_iva')} FROM {quote_ident(table)} WHERE id = ?",
            (tx_id,),
        ).fetchone()
        old_reg = str(old_row[0]) if old_row and old_row[0] is not None else None
        note_id: int | None = None
        pn_key = f"pn_note_{tx_id}"
        if pn_key in form:
            try:
                note_id = int(str(form.get(pn_key) or "").strip()) or None
            except ValueError:
                note_id = None
        sync_pn_note_reg_from_statement_reg(
            conn,
            note_id=note_id,
            old_reg=old_reg,
            new_reg=val,
        )
        if val and reg_pn_is_anomaly(val):
            ensure_pn_note_for_anomaly_statement_reg(
                conn,
                table=table,
                tx_id=tx_id,
                reg_pn=val,
            )
        conn.execute(
            f"UPDATE {quote_ident(table)} SET {quote_ident('reg_iva')} = ? WHERE id = ?",
            (val or None, tx_id),
        )
        sync_shopify_orders_reg_pn_from_statement(
            conn,
            table=table,
            tx_id=tx_id,
            reg_pn=val or None,
        )
        regiva_saves.append((tx_id, val))
    return regiva_saves


@app.get("/reg-search/modal", response_class=HTMLResponse)
def reg_search_modal_fragment(request: Request):
    """Frammento HTML: movimenti banca/carta/PayPal con un dato reg PN."""
    reg = (request.query_params.get("reg") or "").strip()
    db = _db_path()
    rows: list[dict[str, object]] = []
    if reg and db.exists():
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            rows = search_statement_rows_by_reg(conn, reg)
        finally:
            conn.close()
    return templates.TemplateResponse(
        request,
        "reg_search_results_fragment.html",
        {"reg": reg, "rows": rows},
    )


def _statement_row_for_pn_create_modal(
    conn: sqlite3.Connection, source_slug: str, row_id: int
) -> dict[str, object] | None:
    """Dati riga estratto (+ suggerimento ordine solo per banca) per la modale crea PN."""
    slug = normalize_statement_slug(source_slug)
    if not slug:
        return None
    table = STATEMENT_TABLE_BY_SLUG[slug]
    date_expr = {
        "bank_transactions": (
            "COALESCE(NULLIF(TRIM(booking_date), ''), NULLIF(TRIM(value_date), ''))"
        ),
        "paypal_transactions": (
            "COALESCE(NULLIF(TRIM(booking_date), ''), NULLIF(TRIM(value_date), ''))"
        ),
        "credit_card_transactions": (
            "COALESCE(NULLIF(TRIM(booking_date), ''), NULLIF(TRIM(operation_date), ''))"
        ),
    }[table]
    extra = ", amount_eur" if table == "credit_card_transactions" else ""
    row = conn.execute(
        f"""
        SELECT id, {date_expr} AS note_date, credit, debit,
               TRIM(COALESCE(description, '')) AS description,
               TRIM(COALESCE(reg_iva, '')) AS reg_iva
               {extra}
        FROM {table}
        WHERE id = ?
        """,
        (int(row_id),),
    ).fetchone()
    if not row:
        return None
    note_date = str(row[1] or "").strip()[:10]
    amount_eur = row[6] if table == "credit_card_transactions" and len(row) > 6 else None
    from tiktok_shopify_reconcile.pn_notes import statement_row_amount

    amount = statement_row_amount(
        credit=row[2], debit=row[3], amount_eur=amount_eur
    )
    order_label = ""
    order_date = ""
    order_date_it = ""
    order_amount_display = ""
    if slug == "bank":
        from tiktok_shopify_reconcile.bank_match import shopify_order_ids_assigned_on_bank

        candidates = suggest_shopify_orders_for_bonifico(
            conn,
            credit=row[2],
            booking_date=note_date,
            description=row[4],
            exclude_bank_id=int(row_id),
            assigned_order_ids=shopify_order_ids_assigned_on_bank(
                conn, exclude_bank_id=int(row_id)
            ),
        )
        top = candidates[0] if candidates else None
        order_label = format_bonifico_order_suggestion(candidates) or ""
        order_date = str((top or {}).get("order_date") or "").strip()[:10]
        if len(order_date) == 10 and order_date[4] == "-":
            order_date_it = f"{order_date[8:10]}/{order_date[5:7]}/{order_date[0:4]}"
        else:
            order_date_it = order_date
        try:
            order_amt_f = (
                float(top["total_sales"])
                if top and top.get("total_sales") is not None
                else None
            )
        except (TypeError, ValueError):
            order_amt_f = None
        order_amount_display = _format_pn_amount_display(order_amt_f)
    return {
        "id": int(row[0]),
        "note_date": note_date,
        "amount_display": _format_pn_amount_display(amount),
        "description": str(row[4] or ""),
        "reg_iva": str(row[5] or ""),
        "order_label": order_label,
        "order_date": order_date,
        "order_date_it": order_date_it,
        "order_amount_display": order_amount_display,
    }


def _pn_create_flash_keys(source_slug: str) -> tuple[str, str]:
    """Query params successo/errore per redirect sugli estratti."""
    return {
        "bank": ("bm", "bme"),
        "paypal": ("pm", "pme"),
        "card": ("ccm", "cce"),
    }.get(source_slug, ("bm", "bme"))


@app.get("/note-pn/from-statement/{source}/{row_id:int}/modal", response_class=HTMLResponse)
def pn_note_create_from_statement_modal(
    request: Request, source: str, row_id: int
):
    db = _db_path()
    if not db.exists():
        return HTMLResponse("<p class=\"err\">Database non disponibile.</p>", status_code=404)
    slug = normalize_statement_slug(source)
    if not slug:
        return HTMLResponse("<p class=\"err\">Estratto non valido.</p>", status_code=400)
    default_next = STATEMENT_BROWSE_PATH[STATEMENT_SOURCE_SLUGS[slug]]
    next_url = _safe_internal_next_url(
        (request.query_params.get("next") or "").strip(),
        default=default_next,
    )
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        row = _statement_row_for_pn_create_modal(conn, slug, row_id)
        if row is None:
            return HTMLResponse("<p class=\"err\">Movimento non trovato.</p>", status_code=404)
        existing_note = None
        existing_reg = str(row.get("reg_iva") or "").strip()
        if existing_reg:
            pref_year = None
            nd = str(row.get("note_date") or "")[:4]
            if nd.isdigit():
                pref_year = int(nd)
            note_id = pn_note_ids_by_reg(
                conn, [existing_reg], preferred_year=pref_year
            ).get(existing_reg)
            if note_id:
                existing_note = get_pn_note(conn, int(note_id))
        if existing_note:
            row = dict(row)
            row["note_date"] = str(existing_note.get("note_date") or row.get("note_date") or "")[:10]
            row["amount_display"] = _format_pn_amount_display(existing_note.get("amount"))
            row["reg_iva"] = str(existing_note.get("reg_pn") or existing_reg)
            row["notes"] = str(existing_note.get("notes") or "")
            row["next_year_flag"] = bool(existing_note.get("next_year_flag"))
            row["pn_note_id"] = int(existing_note["id"])
        note_date = str(row.get("note_date") or "")[:10]
        exclude_id = int(existing_note["id"]) if existing_note else None
        next_reg = (
            next_reg_pn_for_date(conn, note_date, exclude_note_id=exclude_id)
            if note_date
            else str(next_reg_pn_number(conn, date.today().year, exclude_note_id=exclude_id))
        )
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "pn_note_create_from_statement_modal_fragment.html",
        {
            "row": row,
            "source_slug": slug,
            "source_label": STATEMENT_LABELS.get(
                STATEMENT_SOURCE_SLUGS[slug], slug
            ),
            "form_action": f"/note-pn/from-statement/{slug}/{row_id}/create",
            "next_reg_pn": next_reg,
            "next_url": next_url,
            "is_edit": bool(existing_note),
        },
    )


@app.post("/note-pn/from-statement/{source}/{row_id:int}/create")
async def pn_note_create_from_statement_post(
    request: Request, source: str, row_id: int
):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    slug = normalize_statement_slug(source)
    default_next = (
        STATEMENT_BROWSE_PATH[STATEMENT_SOURCE_SLUGS[slug]]
        if slug
        else "/browse/bank_transactions"
    )
    form = await request.form()
    next_url = _safe_internal_next_url(
        str(form.get("next_url") or ""),
        default=default_next,
    )
    ok_key, err_key = _pn_create_flash_keys(slug or "bank")
    if not slug:
        sep = "&" if "?" in next_url else "?"
        return RedirectResponse(
            url=f"{next_url}{sep}{err_key}={quote('Estratto non valido.', safe='')}",
            status_code=303,
        )
    try:
        raw_amt = str(form.get("amount") or "").strip()
        if raw_amt:
            amount, amount_set = parse_amount_field(raw_amt)
        else:
            amount, amount_set = None, False
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            _note_id, progressive, created = create_pn_note_from_statement(
                conn,
                slug,
                row_id,
                note_date=str(form.get("note_date") or "") or None,
                amount=amount,
                amount_set=amount_set,
                reg_pn=str(form.get("reg_pn") or ""),
                notes=str(form.get("notes") or ""),
                next_year_flag=str(form.get("next_year_flag") or "").strip() == "1",
            )
            conn.commit()
        finally:
            conn.close()
        sep = "&" if "?" in next_url else "?"
        verb = "creata" if created else "aggiornata"
        target = (
            f"{next_url}{sep}resume_id={row_id}"
            f"&{ok_key}={quote(f'Nota PN {progressive} {verb}.', safe='')}"
        )
        return RedirectResponse(url=target, status_code=303)
    except ValueError as e:
        sep = "&" if "?" in next_url else "?"
        return RedirectResponse(
            url=f"{next_url}{sep}{err_key}={quote(str(e), safe='')}",
            status_code=303,
        )
    except Exception as e:
        _log.exception("Errore creazione nota PN da %s #%s", slug, row_id)
        sep = "&" if "?" in next_url else "?"
        return RedirectResponse(
            url=f"{next_url}{sep}{err_key}={quote(f'Errore: {e}', safe='')}",
            status_code=303,
        )


# Alias retrocompatibili (bonifici banca).
@app.get("/note-pn/from-bank/{bank_id:int}/modal", response_class=HTMLResponse)
def pn_note_create_from_bank_modal(request: Request, bank_id: int):
    return pn_note_create_from_statement_modal(request, "bank", bank_id)


@app.post("/note-pn/from-bank/{bank_id:int}/create")
async def pn_note_create_from_bank_post(request: Request, bank_id: int):
    return await pn_note_create_from_statement_post(request, "bank", bank_id)


def _order_row_for_pn_create_modal(
    conn: sqlite3.Connection, shopify_order_id: int
) -> dict[str, object] | None:
    from tiktok_shopify_reconcile.database import ensure_shopify_table
    from tiktok_shopify_reconcile.receipt_regiva import order_date_sql_expr

    ensure_shopify_table(conn)
    date_expr = order_date_sql_expr()
    row = conn.execute(
        f"""
        SELECT shopify_order_id,
               COALESCE(order_label, order_name, '#' || shopify_order_id) AS order_label,
               total_sales,
               TRIM(COALESCE(reg_iva, '')) AS reg_iva,
               substr({date_expr}, 1, 10) AS order_date
        FROM shopify_orders
        WHERE shopify_order_id = ?
        """,
        (int(shopify_order_id),),
    ).fetchone()
    if not row:
        return None
    note_date = str(row[4] or "").strip()[:10]
    try:
        amount = float(row[2]) if row[2] is not None else None
    except (TypeError, ValueError):
        amount = None
    order_date_it = (
        f"{note_date[8:10]}/{note_date[5:7]}/{note_date[0:4]}"
        if len(note_date) == 10 and note_date[4] == "-"
        else note_date
    )
    return {
        "id": int(row[0]),
        "note_date": note_date,
        "amount_display": _format_pn_amount_display(amount),
        "description": f"Corrispettivo senza incasso · {row[1]}",
        "reg_iva": str(row[3] or ""),
        "order_label": str(row[1] or ""),
        "order_date": note_date,
        "order_date_it": order_date_it,
        "order_amount_display": _format_pn_amount_display(amount),
    }


@app.get("/note-pn/from-order/{shopify_order_id:int}/modal", response_class=HTMLResponse)
def pn_note_create_from_order_modal(request: Request, shopify_order_id: int):
    db = _db_path()
    if not db.exists():
        return HTMLResponse("<p class=\"err\">Database non disponibile.</p>", status_code=404)
    next_url = _safe_internal_next_url(
        (request.query_params.get("next") or "").strip(),
        default="/report/incassi?canale=mancanti",
    )
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        row = _order_row_for_pn_create_modal(conn, shopify_order_id)
        if row is None:
            return HTMLResponse("<p class=\"err\">Ordine non trovato.</p>", status_code=404)
        existing_note = None
        existing_reg = str(row.get("reg_iva") or "").strip()
        if existing_reg:
            pref_year = None
            nd = str(row.get("note_date") or "")[:4]
            if nd.isdigit():
                pref_year = int(nd)
            note_id = pn_note_ids_by_reg(
                conn, [existing_reg], preferred_year=pref_year
            ).get(existing_reg)
            if note_id:
                existing_note = get_pn_note(conn, int(note_id))
        if existing_note:
            row = dict(row)
            row["note_date"] = str(existing_note.get("note_date") or row.get("note_date") or "")[:10]
            row["amount_display"] = _format_pn_amount_display(existing_note.get("amount"))
            row["reg_iva"] = str(existing_note.get("reg_pn") or existing_reg)
            row["notes"] = strip_shopify_order_marker(str(existing_note.get("notes") or ""))
            row["next_year_flag"] = bool(existing_note.get("next_year_flag"))
            row["pn_note_id"] = int(existing_note["id"])
        note_date = str(row.get("note_date") or "")[:10]
        exclude_id = int(existing_note["id"]) if existing_note else None
        next_reg = (
            next_reg_pn_for_date(conn, note_date, exclude_note_id=exclude_id)
            if note_date
            else str(next_reg_pn_number(conn, date.today().year, exclude_note_id=exclude_id))
        )
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "pn_note_create_from_statement_modal_fragment.html",
        {
            "row": row,
            "source_slug": "order",
            "source_label": "Ordine",
            "form_action": f"/note-pn/from-order/{shopify_order_id}/create",
            "next_reg_pn": next_reg,
            "next_url": next_url,
            "is_edit": bool(existing_note),
        },
    )


@app.post("/note-pn/from-order/{shopify_order_id:int}/create")
async def pn_note_create_from_order_post(request: Request, shopify_order_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    next_url = _safe_internal_next_url(
        str(form.get("next_url") or ""),
        default="/report/incassi?canale=mancanti",
    )
    try:
        raw_amt = str(form.get("amount") or "").strip()
        if raw_amt:
            amount, amount_set = parse_amount_field(raw_amt)
        else:
            amount, amount_set = None, False
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            _note_id, progressive, created = create_pn_note_from_shopify_order(
                conn,
                shopify_order_id,
                note_date=str(form.get("note_date") or "") or None,
                amount=amount,
                amount_set=amount_set,
                reg_pn=str(form.get("reg_pn") or ""),
                notes=str(form.get("notes") or ""),
                next_year_flag=str(form.get("next_year_flag") or "").strip() == "1",
            )
            conn.commit()
        finally:
            conn.close()
        sep = "&" if "?" in next_url else "?"
        verb = "creata" if created else "aggiornata"
        return RedirectResponse(
            url=(
                f"{next_url}{sep}ok="
                f"{quote(f'Nota PN {progressive} {verb} per l’ordine.', safe='')}"
            ),
            status_code=303,
        )
    except ValueError as e:
        sep = "&" if "?" in next_url else "?"
        return RedirectResponse(
            url=f"{next_url}{sep}err={quote(str(e), safe='')}",
            status_code=303,
        )
    except Exception as e:
        _log.exception("Errore creazione nota PN da ordine #%s", shopify_order_id)
        sep = "&" if "?" in next_url else "?"
        return RedirectResponse(
            url=f"{next_url}{sep}err={quote(f'Errore: {e}', safe='')}",
            status_code=303,
        )


@app.get("/note-pn/{note_id:int}/modal", response_class=HTMLResponse)
def pn_note_modal_fragment(request: Request, note_id: int):
    """Fragmento HTML per modale (banca / carta / PayPal)."""
    db = _db_path()
    if not db.exists():
        return HTMLResponse("<p class=\"err\">Database non disponibile.</p>", status_code=404)
    next_url = _safe_internal_next_url(
        (request.query_params.get("next") or "").strip(),
        default="/note-pn",
    )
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
        {"note": note, "next_url": next_url},
    )


@app.get("/note-pn", response_class=HTMLResponse)
def pn_notes_page(request: Request):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    from_date, to_date, pn_custom = _pn_notes_dates(request)
    q = (request.query_params.get("q") or "").strip()
    status_filter = (request.query_params.get("status") or "open").strip()
    if status_filter not in ("open", "all", "done"):
        status_filter = "open"
    wy = get_work_year_from_request(request)
    today = date.today().isoformat()
    next_reg_pn = "1"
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
        # Progressivo suggerito: anno filtro / work year / oggi.
        if from_date and len(from_date) >= 4 and from_date[:4].isdigit():
            suggest_year = int(from_date[:4])
        elif wy is not None:
            suggest_year = int(wy)
        else:
            suggest_year = int(today[:4])
        next_reg_pn = str(next_reg_pn_number(conn, suggest_year))
    finally:
        conn.close()
    reset_qs: dict[str, str] = {"status": status_filter, "q": q}
    if wy is not None:
        fd_reset, td_reset = work_year_bounds(wy)
        reset_qs["from_date"] = fd_reset
        reset_qs["to_date"] = td_reset
    pn_reset_url = "/note-pn?" + urlencode(reset_qs)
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
            "next_reg_pn": next_reg_pn,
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
                next_year_flag=str(form.get("next_year_flag") or "").strip() == "1",
            )
            upload = await _read_pn_upload(form, "attachment")
            if upload:
                save_pn_note_attachment(conn, note_id, _data_dir(), upload)
            # Usa la data effettivamente salvata (normalizzata, es. 0025→2025),
            # così il redirect non filtra la lista su un anno errato.
            stored = get_pn_note(conn, note_id)
            conn.commit()
        finally:
            conn.close()
        msg = "Nota aggiunta."
        err = ""
        note_date = str((stored or {}).get("note_date") or "")[:10]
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
                "next_year_flag_",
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
                prev = get_pn_note(conn, note_id)
                if not prev:
                    continue
                amount, amount_set = parse_amount_field(
                    str(form.get(f"amount_{note_id}") or "")
                )
                resolved = str(form.get(f"resolved_{note_id}") or "").strip() == "1"
                next_year_flag = (
                    str(form.get(f"next_year_flag_{note_id}") or "").strip() == "1"
                )
                note_date = str(form.get(f"note_date_{note_id}") or "")
                old_reg = str(prev.get("reg_pn") or "").strip() or None
                use_reg = resolve_reg_pn_from_form(
                    conn,
                    note_date=note_date or str(prev.get("note_date") or ""),
                    reg_pn=str(form.get(f"reg_pn_{note_id}") or ""),
                    reassign_if_empty=True,
                    exclude_note_id=note_id,
                )
                update_pn_note(
                    conn,
                    note_id,
                    note_date=note_date,
                    amount=amount,
                    amount_set=amount_set,
                    statement_source=str(form.get(f"statement_source_{note_id}") or "")
                    or None,
                    source_set=True,
                    reg_pn=use_reg or "",
                    notes=str(form.get(f"notes_{note_id}") or ""),
                    resolved=resolved,
                    next_year_flag=next_year_flag,
                )
                if use_reg:
                    propagate_pn_note_reg_to_links(
                        conn, note_id, old_reg=old_reg, new_reg=use_reg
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


def _build_pn_notes_xlsx(
    raw_rows: list[dict],
    *,
    scope_label: str,
    status_label: str,
    from_date: str,
    to_date: str,
    q: str,
) -> bytes:
    """Costruisce l'Excel della lista Note PN.

    Sfondo rosa solo sull'intestazione; nessuna barra colorata sulle righe.
    Le note flag «anno successivo» sono segnalate dalla colonna «Anno succ.».
    """
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Note PN"

    header_font = Font(bold=True, color="7A1F2B")
    header_fill = PatternFill("solid", fgColor="F8D7DA")
    thin = Side(style="thin", color="E2C4C8")
    header_border = Border(bottom=thin)

    meta_bits = [f"Note PN — {scope_label}", f"Stato: {status_label}"]
    if from_date or to_date:
        meta_bits.append(f"Periodo: {from_date or '…'} – {to_date or '…'}")
    if q:
        meta_bits.append(f'Ricerca: "{q}"')
    meta_bits.append(f"Generato: {datetime.now().strftime('%d/%m/%Y %H:%M')}")
    ws.append([" · ".join(meta_bits)])
    ws.cell(row=1, column=1).font = Font(italic=True, color="666666")

    headers = ["Data", "Importo €", "Estratto", "Reg PN", "Note", "Stato", "Anno succ."]
    ws.append(headers)
    header_row = ws.max_row
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=header_row, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.border = header_border
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for r in raw_rows:
        src = str(r.get("statement_source") or "").strip()
        label = STATEMENT_LABELS.get(src, src) if src else "—"
        amount = r.get("amount")
        ws.append(
            [
                _format_iso_date_to_it(str(r.get("note_date") or "")),
                float(amount) if amount is not None else None,
                label,
                r.get("reg_pn") or "",
                r.get("notes") or "",
                "Risolta" if r.get("resolved") else "Da fare",
                "SÌ" if r.get("next_year_flag") else "",
            ]
        )
        row_idx = ws.max_row
        amt_cell = ws.cell(row=row_idx, column=2)
        amt_cell.number_format = "#,##0.00"
        ws.cell(row=row_idx, column=7).alignment = Alignment(horizontal="center")

    widths = [12, 12, 14, 10, 55, 10, 11]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A3"

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


@app.get("/note-pn/export")
def pn_notes_export(request: Request):
    """Esporta la lista Note PN in Excel: tutte o solo quelle con flag 🚩."""
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    from_date, to_date, _custom = _pn_notes_dates(request)
    q = (request.query_params.get("q") or "").strip()
    status_filter = (request.query_params.get("status") or "open").strip()
    if status_filter not in ("open", "all", "done"):
        status_filter = "open"
    scope = (request.query_params.get("scope") or "all").strip()
    if scope not in ("all", "flagged"):
        scope = "all"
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
    finally:
        conn.close()
    if scope == "flagged":
        raw_rows = [r for r in raw_rows if r.get("next_year_flag")]
    status_labels = {"open": "Da fare", "all": "Tutte", "done": "Risolte"}
    scope_label = "Solo azioni anno successivo" if scope == "flagged" else "Tutte le note"
    body = _build_pn_notes_xlsx(
        raw_rows,
        scope_label=scope_label,
        status_label=status_labels.get(status_filter, "Tutte"),
        from_date=from_date,
        to_date=to_date,
        q=q,
    )
    suffix = "flag" if scope == "flagged" else "tutte"
    filename = f"note_pn_{suffix}_{date.today().isoformat()}.xlsx"
    return Response(
        content=body,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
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
        next_year_flag = str(form.get("next_year_flag") or "").strip() == "1"
        conn = sqlite3.connect(db)
        try:
            ensure_extended_schema(conn)
            prev = get_pn_note(conn, note_id)
            if not prev:
                raise ValueError("Nota non trovata.")
            note_date = str(form.get("note_date") or "")
            old_reg = str(prev.get("reg_pn") or "").strip() or None
            use_reg = resolve_reg_pn_from_form(
                conn,
                note_date=note_date or str(prev.get("note_date") or ""),
                reg_pn=str(form.get("reg_pn") or ""),
                reassign_if_empty=True,
                exclude_note_id=note_id,
            )
            update_pn_note(
                conn,
                note_id,
                note_date=note_date,
                amount=amount,
                amount_set=amount_set,
                statement_source=str(form.get("statement_source") or "") or None,
                source_set=True,
                reg_pn=use_reg or "",
                notes=str(form.get("notes") or ""),
                resolved=resolved,
                next_year_flag=next_year_flag,
            )
            if use_reg:
                propagate_pn_note_reg_to_links(
                    conn, note_id, old_reg=old_reg, new_reg=use_reg
                )
            if str(form.get("clear_file") or "").strip() == "1":
                clear_pn_note_attachment(conn, note_id, storage)
            upload = await _read_pn_upload(form, "attachment")
            if upload:
                save_pn_note_attachment(conn, note_id, storage, upload)
            conn.commit()
            note_date = note_date[:10]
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


@app.post("/note-pn/{note_id:int}/set-resolved")
async def pn_notes_set_resolved(note_id: int, request: Request):
    """Imposta/togli il flag «Risolta» (usato anche per i corrispettivi senza incasso)."""
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    next_url = _safe_internal_next_url(
        str(form.get("next_url") or ""),
        default="/note-pn",
    )
    resolved = str(form.get("resolved") or "").strip() == "1"
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        if not update_pn_note(conn, note_id, resolved=resolved):
            sep = "&" if "?" in next_url else "?"
            return RedirectResponse(
                url=f"{next_url}{sep}err={quote('Nota non trovata.', safe='')}",
                status_code=303,
            )
        conn.commit()
    finally:
        conn.close()
    msg = "Nota PN segnata come risolta." if resolved else "Nota PN riaperta (non risolta)."
    sep = "&" if "?" in next_url else "?"
    if "/browse/bank_transactions" in next_url:
        key = "bm"
    elif "/browse/paypal_transactions" in next_url:
        key = "pm"
    elif "/browse/credit_card_transactions" in next_url:
        key = "ccm"
    else:
        key = "ok"
    return RedirectResponse(
        url=f"{next_url}{sep}{key}={quote(msg, safe='')}",
        status_code=303,
    )


@app.post("/note-pn/{note_id:int}/delete")
async def pn_notes_delete(note_id: int, request: Request):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    return_qs = _pn_notes_return_qs_from_form(form)
    next_url = _safe_internal_next_url(
        str(form.get("next_url") or ""),
        default="",
    )
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        delete_pn_note(conn, note_id, _data_dir())
        conn.commit()
    finally:
        conn.close()
    if next_url:
        sep = "&" if "?" in next_url else "?"
        # Flash keyed to estratto se possibile, altrimenti generico sulla lista note.
        flash = quote("Nota PN eliminata.", safe="")
        if "/browse/bank_transactions" in next_url:
            return RedirectResponse(
                url=f"{next_url}{sep}bm={flash}", status_code=303
            )
        if "/browse/paypal_transactions" in next_url:
            return RedirectResponse(
                url=f"{next_url}{sep}pm={flash}", status_code=303
            )
        if "/browse/credit_card_transactions" in next_url:
            return RedirectResponse(
                url=f"{next_url}{sep}ccm={flash}", status_code=303
            )
        if "/registro-corrispettivi" in next_url:
            return RedirectResponse(
                url=f"{next_url}{sep}ok={flash}", status_code=303
            )
        return RedirectResponse(
            url=f"{next_url}{sep}ok={flash}", status_code=303
        )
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
        digest_info = digest_status_for_ui(conn)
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
            "digest_info": digest_info,
            "flash_ok": unquote(request.query_params.get("ok") or ""),
            "flash_err": unquote(request.query_params.get("err") or ""),
        },
    )


@app.post("/attivita/digest")
async def activities_digest_send(
    force: str = Form(""),
):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    do_force = (force or "").strip().lower() in {"1", "true", "yes", "on"}
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        result = send_activity_digest(conn, force=do_force)
        conn.commit()
    except Exception as e:
        return RedirectResponse(
            url=f"/attivita?{urlencode({'err': f'Email riepilogo: {e}'})}",
            status_code=303,
        )
    finally:
        conn.close()
    if result.sent:
        msg = (
            f"Riepilogo inviato ({result.overdue_count} ritardo, "
            f"{result.reminder_count} reminder)."
        )
        return RedirectResponse(url=f"/attivita?{urlencode({'ok': msg})}", status_code=303)
    reason = result.skipped_reason or "Invio non effettuato."
    return RedirectResponse(url=f"/attivita?{urlencode({'err': reason})}", status_code=303)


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


@app.post("/attivita/{activity_id:int}/delete")
async def activities_delete(request: Request, activity_id: int):
    db = _db_path()
    if not db.exists():
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    next_url = _safe_internal_next_url(
        str(form.get("next_url") or ""),
        default="/attivita",
    )
    conn = sqlite3.connect(db)
    try:
        ensure_extended_schema(conn)
        ok = delete_activity(conn, activity_id, _data_dir())
        if not ok:
            conn.rollback()
            conn.close()
            return RedirectResponse(
                url=f"/attivita?{urlencode({'err': 'Attività non trovata.'})}",
                status_code=303,
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        _log.exception("Errore eliminazione attività %s", activity_id)
        return RedirectResponse(
            url=f"/attivita?{urlencode({'err': f'Errore eliminazione: {e}'})}",
            status_code=303,
        )
    conn.close()
    sep = "&" if "?" in next_url else "?"
    return RedirectResponse(
        url=f"{next_url}{sep}{urlencode({'ok': 'Attività eliminata.'})}",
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
