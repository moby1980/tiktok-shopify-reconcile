from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

from tiktok_shopify_reconcile.bank_import import import_bank_pdf, reclassify_bank_db
from tiktok_shopify_reconcile.source_archive import archive_existing_file
from tiktok_shopify_reconcile.bank_match import run_bank_payment_match
from tiktok_shopify_reconcile.paypal_api import credentials_from_env as paypal_credentials_from_env
from tiktok_shopify_reconcile.paypal_api import probe_connection as paypal_probe_connection
from tiktok_shopify_reconcile.paypal_import import (
    MAX_HISTORY_YEARS,
    resolve_since_date,
    run_paypal_statement_sync,
)
from tiktok_shopify_reconcile.paypal_match import run_paypal_order_match
from tiktok_shopify_reconcile.klarna_import import import_klarna_settlements_csv
from tiktok_shopify_reconcile.klarna_match import run_klarna_match
from tiktok_shopify_reconcile.pipeline import (
    clear_shopify_data,
    clear_tiktok_payments_data,
    reconciliation_summary,
    run_import,
)
from tiktok_shopify_reconcile.receipts import create_receipt_for_shopify_order
from tiktok_shopify_reconcile.receipt_purge import (
    PURGE_GUIDANCE_IT,
    format_purge_plan,
    plan_purge_regiva_year,
    purge_regiva_year,
)
from tiktok_shopify_reconcile.receipt_regiva import (
    inspect_regiva_sequence,
    set_regiva_sequence,
)
from tiktok_shopify_reconcile.receipt_archive_import import (
    clear_auto_written_bank_regiva,
    import_receipt_archive_directory,
)
from tiktok_shopify_reconcile.shopify_api import (
    credentials_from_env,
    probe_connection,
    probe_order_for_receipt,
)
from tiktok_shopify_reconcile.shopify_bonifica import run_shopify_api_sync
from tiktok_shopify_reconcile.shopify_payments import run_shopify_payments_sync
from tiktok_shopify_reconcile.shopify_export_orders import merge_labeled_vc_vs_exports


def main() -> None:
    from tiktok_shopify_reconcile.shopify_api import load_env_file

    load_env_file()
    p = argparse.ArgumentParser(description="Import Shopify + TikTok exports into SQLite.")
    sub = p.add_subparsers(dest="cmd", required=True)

    imp = sub.add_parser("import", help="Load CSV + XLSX into SQLite")
    imp.add_argument(
        "--shopify",
        type=Path,
        action="append",
        default=None,
        help="Shopify orders CSV (ripetibile: es. VC_… e VS_…). Opzionale se passi --tiktok.",
    )
    imp.add_argument(
        "--tiktok",
        type=Path,
        default=None,
        help="TikTok: workbook reddito .xlsx oppure CSV «Tutti ordini» Seller Center (opzionale)",
    )
    imp.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "reconcile.db",
        help="SQLite database path (default: data/reconcile.db)",
    )
    imp.add_argument(
        "--order-sheet",
        default=None,
        help="Exact TikTok workbook sheet name for order details (optional)",
    )
    imp.add_argument(
        "--payments-sheet",
        default=None,
        help="Exact TikTok workbook sheet name for payments (optional)",
    )
    imp.add_argument(
        "--payments-date-column",
        default=None,
        metavar="HEADER",
        help='Solo .xlsx: intestazione colonna data nel foglio Payments (es. "Payment completion date")',
    )
    imp.add_argument(
        "--payments-amount-column",
        default=None,
        metavar="HEADER",
        help="Solo .xlsx: intestazione colonna importo nel foglio Payments (se l'euristica sbaglia)",
    )
    imp.add_argument(
        "--payments-order-id-column",
        default=None,
        metavar="HEADER",
        help='Solo .xlsx: intestazione colonna Order ID nel foglio Payments (es. "Order ID") se non rilevata',
    )
    imp.add_argument(
        "--replace-tiktok-payments",
        action="store_true",
        help="Prima dell'import: svuota tiktok_payments (serve --tiktok; poi re-inserisce dal file)",
    )
    imp.add_argument(
        "--shopify-order-year",
        type=int,
        default=0,
        metavar="YEAR",
        help="Solo ordini con Paid at (o Created at) in questo anno. "
        "Default 0 = tutti gli anni.",
    )

    rep = sub.add_parser("report", help="Print reconciliation summary from DB")
    rep.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "reconcile.db",
        help="SQLite database path",
    )

    ls = sub.add_parser("list-sheets", help="List sheet names in a TikTok workbook")
    ls.add_argument("--tiktok", type=Path, required=True, help="TikTok income XLSX")

    cttp = sub.add_parser(
        "clear-tiktok-payments",
        help="Svuota la tabella tiktok_payments e rigenera le viste di riconciliazione",
    )
    cttp.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "reconcile.db",
        help="SQLite database path",
    )
    cttp.add_argument(
        "--yes",
        action="store_true",
        help="Conferma (obbligatorio)",
    )

    bk = sub.add_parser("import-bank", help="Import estratto conto PDF (Banca Sella)")
    bk.add_argument("--pdf", type=Path, required=True)
    bk.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "reconcile.db",
        help="SQLite database path",
    )
    bk.add_argument(
        "--period",
        default=None,
        help="Etichetta periodo es. 2025-04 (default: dal nome file)",
    )

    brc = sub.add_parser(
        "reclassify-bank",
        help="Ricalcola addebiti/accrediti da descrizione (dopo fix parser o senza re-import)",
    )
    brc.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "reconcile.db",
        help="SQLite database path",
    )

    mk = sub.add_parser("match-bank", help="Abbina payment TikTok principale a movimenti in entrata")
    mk.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "reconcile.db",
        help="SQLite database path",
    )
    mk.add_argument(
        "--tol",
        type=float,
        default=0.02,
        help="Tolleranza € su uguaglianza importo",
    )
    mk.add_argument(
        "--max-gap",
        type=float,
        default=None,
        help="Max differenza TikTok−banca (commissioni). Default: max(5, 20%% principal)",
    )

    rc = sub.add_parser("receipt", help="Crea ricevuta PDF + record REGIVA per ordine Shopify")
    rc.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "reconcile.db",
    )
    rc.add_argument("--shopify-order-id", type=int, required=True)
    rc.add_argument("--data-dir", type=Path, default=Path("data"))
    rc.add_argument("--year", type=int, default=None, help="Anno numerazione REGIVA")

    rseq = sub.add_parser(
        "set-regiva-sequence",
        help="Imposta il prossimo progressivo REGIVA per un anno (es. --next 399)",
    )
    rseq.add_argument("--db", type=Path, default=Path("data") / "reconcile.db")
    rseq.add_argument("--year", type=int, required=True, help="Anno REGIVA")
    rseq.add_argument(
        "--next",
        type=int,
        required=True,
        help="Prossimo numero da assegnare (salva last_number = next - 1)",
    )

    rseq_show = sub.add_parser(
        "regiva-sequence-status",
        help="Mostra sequenza REGIVA e massimo progressivo in ricevute",
    )
    rseq_show.add_argument("--db", type=Path, default=Path("data") / "reconcile.db")
    rseq_show.add_argument("--year", type=int, required=True, help="Anno REGIVA")

    rpurge = sub.add_parser(
        "purge-regiva-year",
        help="Elimina ricevute REGIVA (PDF + DB) per anno; default parziale da --from-number",
    )
    rpurge.add_argument("--db", type=Path, default=Path("data") / "reconcile.db")
    rpurge.add_argument("--data-dir", type=Path, default=Path("data"))
    rpurge.add_argument("--year", type=int, required=True, help="Anno REGIVA")
    rpurge.add_argument(
        "--from-number",
        type=int,
        default=399,
        help="Elimina solo progressivi >= N (default 399; ignorato con --all)",
    )
    rpurge.add_argument(
        "--all",
        action="store_true",
        help="Purge totale anno: tutti i PDF in ricevute/ANNO e tutte le righe receipts/indice",
    )
    rpurge.add_argument(
        "--dry-run",
        action="store_true",
        help="Mostra cosa verrebbe eliminato senza modificare nulla",
    )
    rpurge.add_argument(
        "--confirm",
        action="store_true",
        help="Conferma eliminazione reale (obbligatorio senza --dry-run)",
    )

    raudit = sub.add_parser(
        "audit-receipts-vs-orders",
        help="Confronta ricevute REGIVA con ordini Shopify importati",
    )
    raudit.add_argument("--db", type=Path, default=Path("data") / "reconcile.db")
    raudit.add_argument("--year", type=int, default=2025, help="Anno REGIVA")
    raudit.add_argument(
        "--max-regiva",
        type=int,
        default=398,
        help="Progressivo REGIVA massimo (default 398, allineato contabilità)",
    )
    raudit.add_argument(
        "--limit",
        type=int,
        default=15,
        help="Righe di dettaglio per categoria nel report",
    )

    rarch = sub.add_parser(
        "receipt-archive-import",
        help="Importa PDF ricevute da cartella (REGIVA ↔ ordine Shopify)",
    )
    rarch.add_argument("--db", type=Path, default=Path("data") / "reconcile.db")
    rarch.add_argument(
        "--dir",
        type=Path,
        required=True,
        help="Cartella con PDF nominati per numero ricevuta (es. 84.pdf)",
    )
    rarch.add_argument("--year", type=int, default=2025, help="Anno REGIVA")

    clear_reg = sub.add_parser(
        "clear-auto-regiva-bank",
        help="Rimuove reg PN banca scritte in automatico dall'indice ricevute (non quelle manuali)",
    )
    clear_reg.add_argument("--db", type=Path, default=Path("data") / "reconcile.db")
    clear_reg.add_argument(
        "--since",
        default="2025-05-05",
        help="Data contabile minima (YYYY-MM-DD) per le righe da controllare",
    )

    lex = sub.add_parser(
        "label-shopify-exports",
        help="Unisce export VC (#NNNN) e VS (VS-NNNN → VS_NNNN) con colonne store / order_label",
    )
    lex.add_argument("--vc", type=Path, required=True, help="CSV ordini Vanille Cosmetics")
    lex.add_argument("--vs", type=Path, required=True, help="CSV ordini Vanille Shop")
    lex.add_argument(
        "--out",
        type=Path,
        required=True,
        help="CSV output (tutte le righe VC+VS con colonne store, order_name_raw, order_label)",
    )
    lex.add_argument(
        "--encoding",
        default="utf-8",
        help="Encoding file CSV (default utf-8)",
    )

    clr = sub.add_parser(
        "clear-shopify",
        help="Svuota shopify_orders e shopify_order_line_items nel database",
    )
    clr.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "reconcile.db",
        help="SQLite database path",
    )
    clr.add_argument(
        "--yes",
        action="store_true",
        help="Conferma (obbligatorio: evita cancellazioni accidentali)",
    )

    sp = sub.add_parser(
        "shopify-probe",
        help="Test connessione Admin API e campi ordine (richiede SHOPIFY_SHOP + SHOPIFY_ACCESS_TOKEN)",
    )
    sp.add_argument(
        "--shop",
        default=None,
        help="Dominio shop (default: env SHOPIFY_SHOP)",
    )
    sp.add_argument(
        "--token",
        default=None,
        help="Admin API token (default: env SHOPIFY_ACCESS_TOKEN)",
    )
    sp.add_argument(
        "--order-id",
        type=int,
        default=None,
        help="ID numerico ordine Shopify da interrogare (opzionale)",
    )
    sp.add_argument(
        "--payout-id",
        type=int,
        default=None,
        help="ID numerico payout Shopify Payments: prova GraphQL balanceTransactions",
    )

    bn = sub.add_parser(
        "shopify-bonifica",
        help="Aggiorna shopify_orders da Admin API (tutti gli ordini da --since, paginato)",
    )
    bn.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "reconcile.db",
        help="SQLite database path",
    )
    bn.add_argument(
        "--since",
        default="2026-01-01",
        help="Filtro created_at (YYYY-MM-DD), default 2026-01-01",
    )
    bn.add_argument(
        "--shop",
        default=None,
        help="Dominio shop (default: env SHOPIFY_SHOP)",
    )
    bn.add_argument(
        "--token",
        default=None,
        help="Admin API token (default: env SHOPIFY_ACCESS_TOKEN)",
    )
    bn.add_argument(
        "--store",
        default=None,
        help="Etichetta export_source (es. VC, VS) da salvare sulle righe aggiornate",
    )
    bn.add_argument(
        "--dry-run",
        action="store_true",
        help="Conta ordini API e match DB senza scrivere",
    )

    spay = sub.add_parser(
        "shopify-sync-payments",
        help="Importa payout + righe balance tx da GraphQL Admin (sourceOrderTransactionId)",
    )
    spay.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "reconcile.db",
        help="SQLite database path",
    )
    spay.add_argument(
        "--since",
        default="2026-01-01",
        help="Filtro issued_at (YYYY-MM-DD), default 2026-01-01",
    )
    spay.add_argument(
        "--shop",
        default=None,
        help="Dominio shop (default: env SHOPIFY_SHOP)",
    )
    spay.add_argument(
        "--token",
        default=None,
        help="Admin API token (default: env SHOPIFY_ACCESS_TOKEN)",
    )
    spay.add_argument(
        "--store",
        default=None,
        help="Etichetta export_source (es. VC, VS)",
    )
    spay.add_argument(
        "--dry-run",
        action="store_true",
        help="Conta payout API senza scrivere",
    )

    pp = sub.add_parser(
        "paypal-sync-statement",
        help="Importa estratto conto PayPal (Transaction Search API)",
    )
    pp.add_argument("--db", type=Path, default=Path("data") / "reconcile.db")
    pp.add_argument(
        "--since",
        default=None,
        help="Data inizio YYYY-MM-DD (es. 2024-01-01). Ignorato se usi --years.",
    )
    pp.add_argument(
        "--years",
        type=int,
        default=None,
        metavar="N",
        help=f"Scarica ultimi N anni (max {MAX_HISTORY_YEARS}, limite API PayPal). Es. --years 3",
    )
    pp.add_argument(
        "--mode",
        default=None,
        choices=("sandbox", "live"),
        help="Override PAYPAL_MODE da .env",
    )
    pp.add_argument("--dry-run", action="store_true")

    pprobe = sub.add_parser("paypal-probe", help="Verifica credenziali PayPal API")
    pprobe.add_argument(
        "--mode",
        default=None,
        choices=("sandbox", "live"),
        help="Override PAYPAL_MODE",
    )
    pprobe.add_argument(
        "--refresh-token",
        action="store_true",
        help="Richiede un nuovo token OAuth (dopo aver abilitato Transaction Search)",
    )

    pm = sub.add_parser(
        "match-paypal",
        help="Abbina ordini Shopify (PayPal) a righe credit estratto PayPal",
    )
    pm.add_argument("--db", type=Path, default=Path("data") / "reconcile.db")
    pm.add_argument("--tol", type=float, default=0.02)
    pm.add_argument("--max-gap", type=float, default=None)

    kimp = sub.add_parser(
        "import-klarna",
        help="Import settlement Klarna (CSV export merchant portal)",
    )
    kimp.add_argument("--csv", type=Path, required=True)
    kimp.add_argument("--db", type=Path, default=Path("data") / "reconcile.db")

    km = sub.add_parser(
        "match-klarna",
        help="Collega ordini Klarna a Shopify e payout Klarna a incassi banca",
    )
    km.add_argument("--db", type=Path, default=Path("data") / "reconcile.db")
    km.add_argument("--tol", type=float, default=0.02)

    adig = sub.add_parser(
        "activities-digest",
        help="Invia email riepilogo attività in ritardo / reminder (SMTP)",
    )
    adig.add_argument("--db", type=Path, default=Path("data") / "reconcile.db")
    adig.add_argument(
        "--force",
        action="store_true",
        help="Invia anche se il riepilogo di oggi è già stato inviato",
    )
    adig.add_argument(
        "--dry-run",
        action="store_true",
        help="Mostra oggetto e corpo senza inviare",
    )

    args = p.parse_args()
    if args.cmd == "import":
        if not args.shopify and args.tiktok is None:
            imp.error("Serve --shopify e/o --tiktok.")
        res = run_import(
            shopify_csv=args.shopify,
            tiktok_xlsx=args.tiktok,
            db_path=args.db,
            order_details_sheet=args.order_sheet,
            payments_sheet=args.payments_sheet,
            payments_date_column=(args.payments_date_column or "").strip() or None,
            payments_amount_column=(args.payments_amount_column or "").strip() or None,
            payments_order_id_column=(args.payments_order_id_column or "").strip() or None,
            replace_tiktok_payments=bool(args.replace_tiktok_payments),
            shopify_order_year=None if args.shopify_order_year == 0 else args.shopify_order_year,
        )
        print(f"OK: {res.db_path.resolve()}")
        print(
            f"Shopify ordini: inseriti {res.shopify.inserted}, "
            f"già presenti (saltati) {res.shopify.skipped}, "
            f"anagrafica aggiornata su ordini esistenti {res.shopify_enriched}"
        )
        print(
            f"Shopify righe articolo: inseriti {res.shopify_lines.inserted}, "
            f"già presenti (saltati) {res.shopify_lines.skipped}"
        )
        print(
            f"TikTok ordini: inseriti {res.tiktok_orders.inserted}, saltati {res.tiktok_orders.skipped}"
        )
        print(
            f"TikTok pagamenti: inseriti {res.tiktok_payments.inserted}, saltati {res.tiktok_payments.skipped}"
        )
        if (
            args.tiktok
            and args.tiktok.suffix.lower() == ".xlsx"
            and res.tiktok_payments.inserted == 0
            and res.tiktok_payments.skipped > 0
            and not args.replace_tiktok_payments
        ):
            print(
                "Nota: nessun pagamento TikTok inserito (tutti saltati: stesso row_hash di import passati). "
                "Per rigenerare le righe con colonne aggiornate (Payment ID, initiation, ecc.) usa "
                "`--replace-tiktok-payments` oppure prima `clear-tiktok-payments --yes`."
            )
        print(reconciliation_summary(args.db).to_string(index=False))
    elif args.cmd == "report":
        print(reconciliation_summary(args.db).to_string(index=False))
    elif args.cmd == "list-sheets":
        with pd.ExcelFile(args.tiktok) as xls:
            for name in xls.sheet_names:
                print(name)
    elif args.cmd == "clear-tiktok-payments":
        if not args.yes:
            print(
                "Riuso: tiktok-shopify-import clear-tiktok-payments --db data\\reconcile.db --yes\n"
                "Svuota tiktok_payments e rigenera le viste reconciliation_orders / reconciliation_detail."
            )
            raise SystemExit(2)
        n = clear_tiktok_payments_data(args.db)
        print(f"OK: eliminate {n} righe da tiktok_payments; viste riconciliazione aggiornate.")
    elif args.cmd == "import-bank":
        db_path = Path(args.db)
        data_dir = db_path.parent if str(db_path.parent) not in ("", ".") else Path("data")
        pdf_path = archive_existing_file(data_dir, "bank", Path(args.pdf))
        r = import_bank_pdf(
            pdf_path=pdf_path,
            db_path=args.db,
            statement_period=args.period,
        )
        print(
            f"Estratto: movimenti letti {r.movements_seen}, inseriti {r.inserted}, "
            f"già presenti {r.skipped}, ricalcolate {r.reclassified}"
        )
    elif args.cmd == "reclassify-bank":
        n = reclassify_bank_db(args.db)
        print(f"OK: aggiornate {n} righe bank_transactions (debit/credit)")
    elif args.cmd == "match-bank":
        s = run_bank_payment_match(
            args.db,
            amount_tolerance=args.tol,
            max_commission_gap=args.max_gap,
        )
        print(
            f"Incassi banca con riferimento impostato: {s.matched} "
            f"(TikTok senza SH: {s.matched_tt_payment_only}, "
            f"Shopify payout: {s.matched_shopify_payout}, "
            f"PayPal→banca: {s.matched_paypal_payout}, "
            f"YouTube/Google note PN: {s.matched_google_yt_pn}), "
            f"ambigui (più candidati): {s.ambiguous}, "
            f"incassi senza abbinamento: {s.skipped_no_tiktok_payment}, "
            f"movimenti in entrata valutati: {s.updated_rows}"
        )
        print(
            f"Diagnostica TikTok: {s.tiktok_payments_total} righe, "
            f"{s.tiktok_payments_date_amount} con data+importo; "
            f"Shopify payout: {s.shopify_payments_total} righe, "
            f"{s.shopify_payments_date_amount} con data+importo."
        )
        print(
            f"Calendario: giorni incasso banca {s.bank_credit_calendar_days}, "
            f"giorni pagamento TikTok {s.tiktok_payment_calendar_days}, "
            f"intersezione {s.calendar_day_overlap}."
        )
        print(
            "Motivi mancato abbinamento su incassi: "
            f"riga banca non valida: {s.skipped_invalid_bank_row}; "
            f"nessun TikTok né Shopify payout (stessa data+importo): "
            f"{s.skipped_no_shopify_payout_same_day_amount}."
        )
        if s.tiktok_payments_date_amount == 0 and s.tiktok_payments_total > 0:
            print(
                "Suggerimento: nessuna riga tiktok_payments ha sia recon_payment_date sia recon_payment_amount. "
                "Verifica il foglio Payments e `--payments-date-column` / `--payments-amount-column`, "
                "poi reimporta con `--replace-tiktok-payments` se le righe erano già in DB."
            )
        elif s.matched_tt_payment_only > 0:
            print(
                "Nota: alcuni match usano solo data+importo e restano in reconcile_ref come TT:… "
                "(Payment ID o data|importo) perché non sono risaliti a ordini Shopify."
            )
        elif s.tiktok_payments_with_order_id == 0 and s.matched > 0:
            print(
                "Nota: anche senza tiktok_order_id diretto su tiktok_payments, i link Shopify sono stati ricavati "
                "via payment_id -> tiktok_order_details -> tag ordine Shopify."
            )
        elif s.calendar_day_overlap == 0 and s.bank_credit_calendar_days and s.tiktok_payment_calendar_days:
            print(
                "Suggerimento: nessun giorno in comune tra data contabile banca e date pagamento TikTok nel DB "
                "(periodi diversi o date da colonne sbagliate). Verifica `--payments-date-column` e il foglio importato."
            )
    elif args.cmd == "receipt":
        out = create_receipt_for_shopify_order(
            db_path=args.db,
            shopify_order_id=args.shopify_order_id,
            data_dir=args.data_dir,
            year=args.year,
        )
        print(
            f"Ricevuta REGIVA {out.regiva_number}/{out.regiva_year} id={out.receipt_id} -> {out.pdf_path}"
        )
    elif args.cmd == "set-regiva-sequence":
        import sqlite3

        from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

        conn = sqlite3.connect(args.db)
        try:
            ensure_extended_schema(conn)
            warnings = set_regiva_sequence(conn, args.year, args.next)
            conn.commit()
            status = inspect_regiva_sequence(conn, args.year)
        finally:
            conn.close()
        print(
            f"Anno {args.year}: prossimo progressivo REGIVA = {status.next_number} "
            f"(last_number={status.sequence_last})."
        )
        for w in warnings:
            print(f"ATTENZIONE: {w}")
    elif args.cmd == "regiva-sequence-status":
        import sqlite3

        from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

        conn = sqlite3.connect(args.db)
        try:
            ensure_extended_schema(conn)
            status = inspect_regiva_sequence(conn, args.year)
        finally:
            conn.close()
        print(f"Anno {status.year}:")
        print(f"  regiva_sequence.last_number = {status.sequence_last}")
        print(f"  prossimo numero             = {status.next_number}")
        print(f"  max in receipts             = {status.receipts_max}")
        print(f"  ricevute in DB              = {status.receipts_count}")
        if status.receipts_at_or_above_next:
            print(
                f"  ATTENZIONE: {status.receipts_at_or_above_next} ricevute "
                f"con numero >= {status.next_number}"
            )
    elif args.cmd == "audit-receipts-vs-orders":
        from tiktok_shopify_reconcile.audit_receipts_vs_orders import (
            audit_receipts_vs_orders,
            format_audit_report_it,
        )

        report = audit_receipts_vs_orders(
            args.db,
            year=args.year,
            max_regiva=args.max_regiva,
        )
        print(format_audit_report_it(report, limit=args.limit))
    elif args.cmd == "purge-regiva-year":
        import sqlite3

        from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

        if not args.dry_run and not args.confirm:
            print("Specificare --dry-run (anteprima) oppure --confirm (elimina davvero).")
            print()
            print(PURGE_GUIDANCE_IT)
            raise SystemExit(2)
        conn = sqlite3.connect(args.db)
        try:
            ensure_extended_schema(conn)
            if args.dry_run:
                plan = plan_purge_regiva_year(
                    conn,
                    args.year,
                    data_dir=args.data_dir,
                    all_numbers=args.all,
                    from_number=None if args.all else args.from_number,
                )
                print(format_purge_plan(plan))
                print()
                print(PURGE_GUIDANCE_IT)
            else:
                result = purge_regiva_year(
                    conn,
                    args.year,
                    data_dir=args.data_dir,
                    all_numbers=args.all,
                    from_number=None if args.all else args.from_number,
                    dry_run=False,
                    confirm=True,
                )
                p = result.plan
                print(
                    f"Eliminato: {result.receipts_deleted} receipts, "
                    f"{result.index_deleted} indice, "
                    f"{result.pdfs_deleted} PDF, "
                    f"{result.matches_cleared} link reconciliation_matches, "
                    f"{result.goodbarber_cleared} goodbarber scollegati."
                )
                if result.sequence_reset:
                    print(
                        f"Sequenza REGIVA {args.year} riallineata "
                        f"(prossimo numero = max ricevute + 1)."
                    )
        finally:
            conn.close()
    elif args.cmd == "receipt-archive-import":
        import sqlite3

        from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

        conn = sqlite3.connect(args.db)
        try:
            ensure_extended_schema(conn)
            s = import_receipt_archive_directory(conn, args.dir, regiva_year=args.year)
            conn.commit()
        finally:
            conn.close()
        if s.errors:
            for e in s.errors:
                print(f"ERRORE: {e}")
            raise SystemExit(1)
        print(
            f"Import ricevute {args.year}: {s.parsed}/{s.scanned} PDF, "
            f"+{s.inserted} nuovi, {s.updated} aggiornati, "
            f"{s.shopify_linked} collegati Shopify, "
            f"{s.receipts_synced} receipts, {s.bank_rows_updated} ordini banca ripristinati."
        )
        if s.skipped_no_order:
            print(f"Senza ordine nel PDF: {s.skipped_no_order}")
        if s.skipped_unreadable:
            print(f"Non leggibili: {s.skipped_unreadable}")
    elif args.cmd == "clear-auto-regiva-bank":
        import sqlite3

        from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

        conn = sqlite3.connect(args.db)
        try:
            ensure_extended_schema(conn)
            n, ids = clear_auto_written_bank_regiva(conn, since_date=args.since)
            conn.commit()
        finally:
            conn.close()
        print(f"Reg PN automatiche rimosse: {n} (da {args.since})")
        if ids:
            print("Id:", ", ".join(str(i) for i in ids[:30]), end="")
            if len(ids) > 30:
                print(f" … (+{len(ids) - 30})")
            else:
                print()
    elif args.cmd == "clear-shopify":
        if not args.yes:
            print(
                "Riuso: tiktok-shopify-import clear-shopify --db data/reconcile.db --yes\n"
                "(aggiungi --yes per confermare la cancellazione di tutti gli ordini Shopify.)"
            )
            raise SystemExit(2)
        n_li, n_ord = clear_shopify_data(args.db)
        print(f"OK: eliminate {n_li} righe articolo, {n_ord} ordini Shopify in {args.db.resolve()}")
    elif args.cmd == "shopify-bonifica":
        import os

        if args.shop:
            os.environ["SHOPIFY_SHOP"] = args.shop
        if args.token:
            os.environ["SHOPIFY_ACCESS_TOKEN"] = args.token
        creds = credentials_from_env()
        summary = run_shopify_api_sync(
            args.db,
            creds,
            since_date=args.since,
            dry_run=bool(args.dry_run),
            export_source=args.store,
        )
        mode = " (dry-run)" if summary.dry_run else ""
        print(
            f"Sync Shopify API{mode}: letti {summary.fetched}, "
            f"nuovi ordini {summary.orders_inserted}, "
            f"già in DB (saltati) {summary.orders_skipped}, "
            f"aggiornati {summary.orders_enriched} (totali/resi inclusi), "
            f"righe articolo {summary.lines_replaced} riscritte"
            + (
                f", ricevute rigenerate {summary.receipts_regenerated}"
                if summary.receipts_regenerated
                else ""
            )
            + (
                f", errori PDF {summary.receipts_regen_errors}"
                if summary.receipts_regen_errors
                else ""
            )
        )
    elif args.cmd == "shopify-sync-payments":
        import os

        if args.shop:
            os.environ["SHOPIFY_SHOP"] = args.shop
        if args.token:
            os.environ["SHOPIFY_ACCESS_TOKEN"] = args.token
        creds = credentials_from_env()
        summary = run_shopify_payments_sync(
            args.db,
            creds,
            since_date=args.since,
            dry_run=bool(args.dry_run),
            export_source=args.store,
        )
        mode = " (dry-run)" if summary.dry_run else ""
        print(
            f"Sync payout Shopify{mode}: letti {summary.fetched}, "
            f"inseriti {summary.inserted}, aggiornati {summary.updated}, "
            f"invariati {summary.skipped}; "
            f"righe balance tx {summary.lines_fetched} "
            f"(+{summary.lines_inserted} nuove, {summary.lines_updated} agg., "
            f"{summary.lines_skipped} invar.)"
        )
    elif args.cmd == "paypal-sync-statement":
        import os

        if args.mode:
            os.environ["PAYPAL_MODE"] = args.mode
        creds = paypal_credentials_from_env()
        since = resolve_since_date(since=args.since, years=args.years)
        summary = run_paypal_statement_sync(
            args.db,
            creds,
            since_date=since,
            dry_run=bool(args.dry_run),
        )
        if args.years:
            print(f"Periodo: da {since} (ultimi {min(args.years, MAX_HISTORY_YEARS)} anni)")
        mode = " (dry-run)" if summary.dry_run else ""
        print(
            f"Sync estratto PayPal{mode}: finestre {summary.windows}, "
            f"letti {summary.fetched}, inseriti {summary.inserted}, "
            f"aggiornati {summary.updated}, invariati {summary.skipped}"
        )
    elif args.cmd == "paypal-probe":
        import os

        if args.mode:
            os.environ["PAYPAL_MODE"] = args.mode
        creds = paypal_credentials_from_env()
        cid = creds.client_id
        cid_hint = f"{cid[:6]}…{cid[-4:]}" if len(cid) > 12 else "(corto)"
        print(f"PayPal: mode={creds.mode}, endpoint={creds.api_base}, client_id={cid_hint}")
        result = paypal_probe_connection(creds, refresh_token=bool(args.refresh_token))
        if not result.oauth_ok:
            print(f"ERRORE OAuth: {result.error}")
            raise SystemExit(1)
        print("OK: OAuth (Client ID + Secret validi)")
        if result.scope:
            print(f"Scope token: {result.scope}")
        if not result.has_reporting_scope:
            print(
                "ATTENZIONE: il token non include lo scope Transaction Search. "
                "Abilita «Transaction Search» nell'app REST e ripeti con --refresh-token."
            )
        if result.transaction_search_ok:
            print(f"OK: Transaction Search API, transazioni oggi (campione): {result.total_items}")
        else:
            print(f"ERRORE Transaction Search: {result.error}")
            raise SystemExit(1)
    elif args.cmd == "match-paypal":
        s = run_paypal_order_match(
            args.db,
            amount_tolerance=args.tol,
            max_commission_gap=args.max_gap,
        )
        print(
            f"PayPal: {s.matched} righe abbinate, {s.ambiguous} ambigue, "
            f"{s.skipped_no_order_same_day_amount} senza ordine; "
            f"pool ordini PayPal {s.paypal_orders_pool}, "
            f"righe credit {s.paypal_credits_total}, "
            f"match via invoice {s.matched_by_invoice}"
        )
    elif args.cmd == "import-klarna":
        s = import_klarna_settlements_csv(args.db, args.csv)
        print(
            f"Klarna settlement: +{s.settlements_inserted} nuovi, "
            f"aggiornati {s.settlements_updated}; "
            f"ordini +{s.orders_inserted}, aggiornati {s.orders_updated}, "
            f"saltati {s.orders_skipped} ({s.source_file})"
        )
    elif args.cmd == "match-klarna":
        s = run_klarna_match(args.db, amount_tolerance=args.tol)
        print(
            f"Klarna: Shopify collegati {s.shopify_linked}, proposti {s.shopify_suggested}, "
            f"senza match {s.shopify_unlinked}; "
            f"banca {s.bank_matched}/{s.settlements_total} settlement, "
            f"{s.bank_ambiguous} ambigui, {s.bank_unmatched_settlements} senza banca"
        )
    elif args.cmd == "activities-digest":
        import sqlite3

        from tiktok_shopify_reconcile.activity_digest import send_activity_digest
        from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

        conn = sqlite3.connect(args.db)
        try:
            ensure_extended_schema(conn)
            result = send_activity_digest(
                conn,
                force=bool(args.force),
                dry_run=bool(args.dry_run),
            )
            conn.commit()
        finally:
            conn.close()
        if result.dry_run_body and (args.dry_run or not result.sent):
            if result.subject:
                print(f"Oggetto: {result.subject}")
            print(result.dry_run_body.rstrip())
        if result.sent:
            print(
                f"OK: inviato «{result.subject}» "
                f"({result.overdue_count} ritardo, {result.reminder_count} reminder)"
            )
        elif result.skipped_reason:
            print(f"Saltato: {result.skipped_reason}")
            if result.skipped_reason.startswith("SMTP non configurato"):
                raise SystemExit(2)
    elif args.cmd == "shopify-probe":
        import json
        import os

        from tiktok_shopify_reconcile.shopify_api import probe_payout_balance_transactions

        if args.shop:
            os.environ["SHOPIFY_SHOP"] = args.shop
        if args.token:
            os.environ["SHOPIFY_ACCESS_TOKEN"] = args.token
        creds = credentials_from_env()
        shop_info = probe_connection(creds)
        shop_node = (shop_info.get("data") or {}).get("shop") or {}
        print(f"OK: connesso a {shop_node.get('name')} ({shop_node.get('myshopifyDomain')})")
        if args.order_id is not None:
            order = probe_order_for_receipt(creds, args.order_id)
            print(json.dumps(order, indent=2, ensure_ascii=False))
        if args.payout_id is not None:
            lines = probe_payout_balance_transactions(creds, args.payout_id, limit=50)
            print(
                f"GraphQL balanceTransactions (payments_transfer_id={args.payout_id}): "
                f"{len(lines)} righe"
            )
            print(json.dumps(lines, indent=2, ensure_ascii=False))
    elif args.cmd == "label-shopify-exports":
        merged = merge_labeled_vc_vs_exports(
            args.vc,
            args.vs,
            encoding=args.encoding,
        )
        args.out.parent.mkdir(parents=True, exist_ok=True)
        merged.to_csv(args.out, index=False, encoding=args.encoding)
        print(
            f"OK: {len(merged)} righe -> {args.out.resolve()} "
            f"(VC {merged['store'].eq('VC').sum()}, VS {merged['store'].eq('VS').sum()})"
        )


if __name__ == "__main__":
    main()
