# tiktok-shopify-reconcile

Importa export **Shopify** (CSV con tag) e **TikTok Shop** (Excel con fogli tipo *Order details* e *Payments*) in **SQLite**, allinea gli ordini tramite `tiktok_order_id` estratto dai tag (`TikTokOrderID:…` o `TikTok Shop #…`) e genera una vista di riconciliazione.

## Comportamento import (niente duplicati)

- **Shopify**: chiave `shopify_order_id`. Se l’ordine è già nel DB, la riga viene **saltata** (nessun aggiornamento automatico dei campi).
- **TikTok** (`tiktok_order_details`, `tiktok_payments`): ogni riga ha un `row_hash` stabile sui valori delle colonne; se lo stesso record è già stato importato, viene **saltato**.

Ogni import appende una riga in `import_meta` con conteggi inseriti/saltati.

## Setup

```powershell
cd C:\Users\User\projects\tiktok-shopify-reconcile
py -3 -m venv .venv
.\.venv\Scripts\activate
pip install -e ".[web]"
```

(`[web]` aggiunge FastAPI e Uvicorn per l’interfaccia; per solo CLI basta `pip install -e .`.)

## Interfaccia web (upload + navigazione)

```powershell
tiktok-shopify-web
```

Apri nel browser **http://127.0.0.1:8765** (porta modificabile con variabile d’ambiente `TSR_PORT`). Puoi caricare CSV Shopify + XLSX TikTok, oppure usare i link per sfogliare tabelle e la vista di riconciliazione.

Nella pagina **Banca** (`/browse/bank_transactions`) sono disponibili:

- ricerca testuale (data, descrizione, importi, periodo, riferimento)
- colonna `progressivo` ordinata per data contabile/valuta (indipendente dall’ordine di import)
- date in formato italiano (`data_contabile`, `data_valuta`)
- campo editabile `riferimento_riconciliazione` per annotare ricevute/fatture abbinate (salvataggio con **Salva** in alto, per la pagina corrente)
- link **Stampa PDF** (vista stampabile `bank_print`, da salvare in PDF dal browser)

Variabili utili:

- `TSR_DB` — percorso del database (default `data/reconcile.db`)
- `TSR_HOST` / `TSR_PORT` — bind del server

## Import da CLI

```powershell
tiktok-shopify-import import `
  --shopify C:\Users\User\Downloads\ordini_aprile_maggio_2025.csv `
  --tiktok "C:\Users\User\Downloads\income_20260501165034(UTC+2).xlsx" `
  --db data\reconcile.db
```

Elenco fogli del workbook TikTok:

```powershell
tiktok-shopify-import list-sheets --tiktok "C:\path\to\income.xlsx"
```

Se i nomi dei fogli non vengono riconosciuti:

```powershell
tiktok-shopify-import import --shopify ... --tiktok ... --order-sheet "Order details" --payments-sheet Payments
```

## Report

```powershell
tiktok-shopify-import report --db data\reconcile.db
```

## Estratto conto banca (PDF Banca Sella)

Un PDF al mese, più pagine, stesso layout. Import:

```powershell
tiktok-shopify-import import-bank --pdf "C:\path\estratto.pdf" --db data\reconcile.db --period 2025-04
```

Campi estratti: **data contabile**, **data valuta**, **descrizione**, **uscita**, **entrata** (classificazione euristica sul testo; verificare casi limite).

## Match TikTok ↔ banca

Dopo Shopify/TikTok + import banca, sulla **data contabile** banca = **payment completion date** TikTok, abbina l’incasso (`credit`) al **payment principale** (riga TikTok con importo massimo per ordine). Tollera commissioni (incasso < importo TikTok entro soglia).

```powershell
tiktok-shopify-import match-bank --db data\reconcile.db --tol 0.02
# opzione: --max-gap 15.0  (default: max(5 €, 20%% importo TikTok))
```

`match_within_tolerance` / `ambiguous` / `amount_diff_tiktok_minus_bank` / `match_notes` sono in `reconciliation_matches`. Vista **`reconciliation_detail`**: ordine + TikTok + banca + ricevuta.

## Ricevute (REGIVA annuale, PDF)

Una ricevuta per **ordine Shopify**. Numerazione **reset annuale** (`regiva_sequence`). File: `data/ricevute/<anno>/REGIVA-<n>-<ordine>.pdf`.

```powershell
tiktok-shopify-import receipt --db data\reconcile.db --shopify-order-id 7042070217040
```

**Anagrafica**: oggi solo ciò che c’è nel CSV Shopify (es. nome cliente); P.IVA/indirizzo vanno estesi quando avrete export/API più ricchi.

## Database

- `shopify_orders` — una riga per ordine Shopify, `tiktok_order_id` dai tag, `imported_at`
- `tiktok_order_details`, `tiktok_payments` — colonne normalizzate in `snake_case`, più `row_hash`, `imported_at`
- `reconciliation_orders` — `tiktok_principal_payment_date` / `tiktok_principal_payment_amount` (**payment principale**: max importo, a parità data più recente), `match_status`
- `bank_transactions` — movimenti da PDF, più eventuale `reconcile_ref` (nota libera per riferimento riconciliazione)
- `reconciliation_matches` — FK verso banca e ricevuta, note, flag ambiguo, differenza importi
- `receipts` — REGIVA, path PDF
- `reconciliation_detail` — vista unificata

Export TikTok foglio **Payments**: *Payment completion date*, *Payment amount*, *Order id* (per join); *Payment ID* non è l’ordine.

Se hai un DB creato con una versione precedente **senza** `row_hash` / `imported_at` sulle tabelle TikTok o Shopify, fai backup e **elimina il file** `reconcile.db` (o le tabelle interessate) prima di reimportare.

Consulta il DB con [DB Browser for SQLite](https://sqlitebrowser.org/) o `sqlite3` CLI.
