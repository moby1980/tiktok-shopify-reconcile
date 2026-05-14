from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

from tiktok_shopify_reconcile.bank_import import import_bank_pdf
from tiktok_shopify_reconcile.bank_match import run_bank_payment_match
from tiktok_shopify_reconcile.pipeline import (
    clear_shopify_data,
    clear_tiktok_payments_data,
    reconciliation_summary,
    run_import,
)
from tiktok_shopify_reconcile.receipts import create_receipt_for_shopify_order
from tiktok_shopify_reconcile.shopify_export_orders import merge_labeled_vc_vs_exports


def main() -> None:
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
            f"già presenti (saltati) {res.shopify.skipped}"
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
        xls = pd.ExcelFile(args.tiktok)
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
        r = import_bank_pdf(
            pdf_path=args.pdf,
            db_path=args.db,
            statement_period=args.period,
        )
        print(
            f"Estratto: movimenti letti {r.movements_seen}, inseriti {r.inserted}, già presenti {r.skipped}"
        )
    elif args.cmd == "match-bank":
        s = run_bank_payment_match(
            args.db,
            amount_tolerance=args.tol,
            max_commission_gap=args.max_gap,
        )
        print(
            f"Incassi banca con riferimento impostato: {s.matched} "
            f"(di cui solo TikTok data+importo, senza SH: {s.matched_tt_payment_only}), "
            f"ambigui (più candidati): {s.ambiguous}, "
            f"incassi senza abbinamento TikTok (data+importo): {s.skipped_no_tiktok_payment}, "
            f"movimenti in entrata valutati: {s.updated_rows}"
        )
        print(
            f"Diagnostica: tiktok_payments nel DB: {s.tiktok_payments_total}, "
            f"righe con data+importo pagamento (indice match banca): {s.tiktok_payments_date_amount}; "
            f"di queste con anche tiktok_order_id diretto su tiktok_payments: {s.tiktok_payments_with_order_id}. "
            f"Giorni con incasso banca: {s.bank_credit_calendar_days}, "
            f"giorni con almeno un pagamento TikTok (data+importo): {s.tiktok_payment_calendar_days}, "
            f"intersezione calendario: {s.calendar_day_overlap}."
        )
        print(
            "Motivi mancato abbinamento su incassi: "
            f"riga banca senza data/importo validi: {s.skipped_invalid_bank_row}; "
            f"nessun pagamento TikTok con stessa data contabile e importo compatibile: {s.skipped_no_tt_same_day_amount}."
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
    elif args.cmd == "clear-shopify":
        if not args.yes:
            print(
                "Riuso: tiktok-shopify-import clear-shopify --db data/reconcile.db --yes\n"
                "(aggiungi --yes per confermare la cancellazione di tutti gli ordini Shopify.)"
            )
            raise SystemExit(2)
        n_li, n_ord = clear_shopify_data(args.db)
        print(f"OK: eliminate {n_li} righe articolo, {n_ord} ordini Shopify in {args.db.resolve()}")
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
