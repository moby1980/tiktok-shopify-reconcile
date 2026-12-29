# Architettura del progetto Nixxis Hub

Questo documento descrive **come funziona l’intero progetto**: scopo, flussi dati, moduli Python, schema SQLite e interfacce (CLI + web).

Per setup rapido e comandi, vedi anche [README.md](../README.md).

---

## 1. Scopo

Il progetto collega tre mondi di dati:

| Fonte | Cosa rappresenta |
|-------|------------------|
| **Shopify** (CSV export ordini) | Ordini del negozio, con tag che contengono l’ID ordine TikTok |
| **TikTok Shop** (XLSX “income” o CSV ordini) | Dettaglio ordini e righe **Payments** (incassi marketplace) |
| **Banca Sella** (PDF estratto conto) | Movimenti reali in conto (entrate/uscite) |

Obiettivo operativo: capire se un ordine Shopify è presente su TikTok, se il pagamento TikTok corrisponde a un **incasso bancario**, e generare **ricevute REGIVA** per ordine Shopify.

Tutto converge in un database **SQLite** (`data/reconcile.db` di default).

---

## 2. Panoramica del flusso

```mermaid
flowchart TB
    subgraph input [File in ingresso]
        SH[CSV Shopify]
        TT[XLSX/CSV TikTok]
        PDF[PDF Banca Sella]
    end

    subgraph import [Import]
        P[pipeline.run_import]
        BI[bank_import.import_bank_pdf]
        BS[bank_sella.parse_sella_statement_pdf]
    end

    subgraph db [SQLite]
        SO[shopify_orders]
        TP[tiktok_payments]
        BT[bank_transactions]
        RO[VIEW reconciliation_orders]
        RM[reconciliation_matches]
        RD[VIEW reconciliation_detail]
    end

    subgraph match [Match banca]
        BM[bank_match.run_bank_payment_match]
    end

    subgraph out [Output]
        WEB[Interfaccia web FastAPI]
        RC[receipts PDF REGIVA]
    end

    SH --> P
    TT --> P
    P --> SO
    P --> TP
    P --> RO

    PDF --> BS --> BI --> BT

    BT --> BM
    TP --> BM
    SO --> BM
    BM --> RM
    BM --> BT

    RO --> RD
    RM --> RD
    RD --> WEB
    SO --> RC
```

**Ordine tipico di lavoro:**

1. Import Shopify + TikTok → `run_import`
2. Import PDF banca → `import_bank_pdf`
3. Match incassi ↔ pagamenti TikTok → `run_bank_payment_match`
4. Consultazione / annotazioni → web o SQL
5. (Opzionale) Ricevuta per ordine → `create_receipt_for_shopify_order`

---

## 3. Struttura del repository

```
nixxis-hub/
├── data/                    # DB, PDF banca, ricevute (non sempre in git)
├── docs/
│   └── ARCHITETTURA.md      # questo file
├── src/tiktok_shopify_reconcile/
│   ├── cli.py               # entry point CLI (tiktok-shopify-import)
│   ├── pipeline.py          # orchestrazione import + viste riconciliazione
│   ├── database.py          # schema base Shopify/TikTok + dedupe
│   ├── schema_extra.py      # banca, match, ricevute + vista detail
│   ├── shopify.py           # lettura CSV, estrazione tiktok_order_id dai tag
│   ├── tiktok.py            # lettura XLSX/CSV TikTok, colonne normalizzate
│   ├── bank_sella.py        # parser testo/PDF estratto Sella
│   ├── bank_import.py       # INSERT movimenti in bank_transactions
│   ├── bank_match.py        # abbinamento incasso banca ↔ tiktok_payments
│   ├── receipts.py          # PDF ricevute REGIVA
│   ├── hashutil.py          # row_hash stabile per deduplica
│   ├── columns.py           # snake_case colonne
│   ├── shopify_export_orders.py  # merge export VC/VS
│   └── web/
│       ├── app.py           # FastAPI (tiktok-shopify-web)
│       └── templates/       # HTML Jinja2
├── pyproject.toml
└── README.md
```

**Entry point installati** (`pip install -e ".[web]"`):

| Comando | Modulo |
|---------|--------|
| `tiktok-shopify-import` | `cli.main` |
| `tiktok-shopify-web` | `web.__main__.main` |

---

## 4. Moduli e responsabilità

### 4.0 `td17/` — fatture estere e XML TD17, TD18, TD19

Modulo autonomo con pagine sotto `/td17`, collegato da `td17.web.installa(app, templates)`.

- `web.py` pagine; `db.py` tabelle `td17_*` in `reconcile.db`; file in `data/td17/`.
- `documento.py` regole per tipo (`TIPI`) e XML; `estrazione.py` lettura delle fatture (locale, AI su richiesta); `doppioni.py`; `fx.py` cambio BCE.
- `trasferisci.py` importa i dati dal vecchio progetto `generatore-td17`.
- I moduli usano sessione e token CSRF. **Non c’è login**, né qui né nel resto dell’hub: va aggiunto prima di pubblicarlo.

### 4.0b `fatture_pec/` — fatture ricevute dalla PEC

Pagine sotto `/fatture-ricevute`; sessione e CSRF sono quelli di `td17/web.py`.

- `../pec.py` collegamento IMAP in sola lettura; `messaggi.py` busta PEC (accetta solo posta certificata dello SDI); `xml_sdi.py` lettura di fatture, metadati e notifiche, anche `.p7m`.
- `archivio.py` tabelle `sdi_*`, file in `data/fatture_pec/`, confronto con `td17_docs`; `sincronizza.py` scarica solo i messaggi nuovi (chiave: casella, UIDVALIDITY, UID) e riprova quelli in errore.

### 4.0c `fatture_clienti/` — fatture elettroniche emesse

Pagine sotto `/fatture-clienti`; tabella `fc_fatture`, impostazioni `fc_*` in `td17_settings`.

- `documento.py` regole, importi e XML TD01/TD04; `archivio.py` stati, numerazione (condivide `invoice_sequence` con le fatture PDF) e invio; `openapi.py` client di `sdi.openapi.it`; `pdf.py` copia di cortesia.
- L’assegnazione del numero sta in una sola transazione: non chiamare lì funzioni che eseguono `ensure_extended_schema`, perché fanno commit.
- Prima della chiamata lo stato diventa `in_invio`; se la risposta non arriva si passa solo da `verifica_invio`.

### 4.1 `pipeline.py` — cuore dell’import

Funzione principale: `run_import(...)`.

1. Carica CSV Shopify (`load_shopify_export`) → DataFrame ordini + righe articolo.
2. Carica TikTok (`load_tiktok_income`) → fogli *Order details* e *Payments* (o CSV ordini).
3. Apre/crea SQLite, applica schema esteso.
4. Inserisce con **deduplica** (`import_shopify_deduped`, `import_tiktok_deduped`, …).
5. Scrive una riga in `import_meta` con statistiche.
6. Ricostruisce le viste `reconciliation_orders` e `reconciliation_detail`.

Restituisce un `@dataclass` `ImportResult` con conteggi inseriti/saltati.

### 4.2 `shopify.py` — collegamento a TikTok

- Legge export CSV (formato “legacy” o “dettagliato” con line item).
- Estrae `tiktok_order_id` dai tag con regex:
  - `TikTokOrderID:123456`
  - `TikTok Shop #123456`
- Chiave deduplica ordini: **`shopify_order_id`** (intero). Se già presente → **skip** (nessun update).

### 4.3 `tiktok.py` — normalizzazione export TikTok

- Rileva fogli Excel per nome (euristiche + override `--order-sheet` / `--payments-sheet`).
- Colonne → `snake_case` (`columns.snake_case`).
- Aggiunge colonne di riconciliazione usate dal match, es. `recon_payment_date`, `recon_payment_amount`, `tiktok_order_id`.
- Ogni riga ha **`row_hash`** (hash stabile sui valori) → se già importata → skip.

### 4.4 `database.py` — tabelle base e dedupe

- Crea/aggiorna `shopify_orders`, `shopify_order_line_items`, `tiktok_order_details`, `tiktok_payments`.
- `stable_row_hash` (da `hashutil.py`) per TikTok e line items.
- `DedupeStats`: `inserted` / `skipped`.

### 4.5 `schema_extra.py` — estensioni

- `bank_transactions`, `reconciliation_matches`, `receipts`, `regiva_sequence`.
- Migrazioni leggere (`ALTER TABLE` se mancano colonne come `reconcile_ref`).
- Vista **`reconciliation_detail`**: join ordine + match banca + ricevuta.

### 4.6 `bank_sella.py` — parsing PDF

- `extract_pdf_text` → testo con pdfplumber.
- `parse_sella_statement_text` → lista di `BankMovement` (`@dataclass`).
- Regex `_MOVEMENT2` / `_MOVEMENT_COMPACT` per righe movimento; `_SALDO` per escludere saldi.
- `_classify_debit_credit`: euristica su descrizione (bonifici, POS, PayPal, …) → campo `debit` o `credit`.

Le funzioni `def` in questo file sono **funzioni di modulo**, non metodi di `BankMovement`.

### 4.7 `bank_import.py` — persistenza movimenti

- `parse_sella_statement_pdf` → movimenti.
- Hash JSON del movimento → `row_hash` univoco in `bank_transactions`.
- Duplicati saltati.

### 4.8 `bank_match.py` — abbinamento banca ↔ TikTok

Funzione: `run_bank_payment_match(db_path, amount_tolerance, max_commission_gap)`.

Logica (semplificata):

1. Per ogni riga `bank_transactions` con **`credit > 0`** (incasso).
2. Cerca in `tiktok_payments` righe con **stessa data** (`recon_payment_date` = data contabile banca) e importo compatibile.
3. Tolleranza: uguaglianza ± `amount_tolerance`; oppure incasso leggermente inferiore (commissioni) entro `max_gap` (default `max(5€, 20% importo TikTok)`).
4. Se più candidati → `ambiguous`.
5. Se collegabile a ordine Shopify → aggiorna `reconcile_ref` (es. `SH:…`) e `reconciliation_matches`.
6. Altrimenti riferimento solo TikTok `TT:…`.

Restituisce `BankMatchSummary` (`@dataclass` con contatori e diagnostica).

### 4.9 `receipts.py` — ricevute REGIVA

- Una ricevuta per **`shopify_order_id`**.
- Numerazione annuale (`regiva_sequence`).
- PDF in `data/ricevute/<anno>/REGIVA-<n>-<ordine>.pdf` (ReportLab).

### 4.10 `web/app.py` — interfaccia

Server FastAPI + template Jinja2:

| Route | Funzione |
|-------|----------|
| `/` | Dashboard conteggi |
| `/upload` | Upload CSV/XLSX/PDF |
| `/browse/{table}` | Paginazione tabelle e viste |
| `/browse/bank_transactions` | Banca: ricerca, `reconcile_ref`, progressivo |
| `/bank/run-match` | POST → esegue match |
| `/bank/print` | Vista stampa PDF |
| `/shopify/order/{id}` | Dettaglio ordine |

Variabili: `TSR_DB`, `TSR_HOST`, `TSR_PORT`, cookie anno di lavoro.

---

## 5. Database SQLite

### 5.1 Tabelle principali

| Tabella | Chiave / dedupe | Contenuto |
|---------|-----------------|-----------|
| `shopify_orders` | PK `shopify_order_id` | Ordine, totali, tag, `tiktok_order_id` estratto |
| `shopify_order_line_items` | PK `row_hash` | Righe articolo per ordine |
| `tiktok_order_details` | PK `row_hash` | Righe foglio Order details |
| `tiktok_payments` | PK `row_hash` | Righe foglio Payments (+ colonne recon) |
| `bank_transactions` | UNIQUE `row_hash` | Movimenti da PDF Sella |
| `reconciliation_matches` | PK `shopify_order_id` | Esito match banca per ordine |
| `receipts` | UNIQUE `shopify_order_id` | Ricevuta REGIVA |
| `import_meta` | — | Log di ogni import |

### 5.2 Viste

**`reconciliation_orders`** (ricostruita da `pipeline._build_reconciliation_view`):

- Parte da `shopify_orders`.
- Join al **payment principale** TikTok per ordine: tra tutte le righe `tiktok_payments` con stesso `tiktok_order_id`, prende quella con **importo massimo**; a parità, data più recente.
- `match_status`:
  - `shopify_missing_tiktok_tag` — nessun ID TikTok nei tag
  - `matched` — ordine trovato in TikTok (details o payments)
  - `tiktok_order_not_found` — tag presente ma nessuna riga TikTok

**`reconciliation_detail`**:

- `reconciliation_orders` + `reconciliation_matches` + `bank_transactions` + `receipts`.
- Vista unificata per UI e report.

### 5.3 Campi utili sulla banca

| Colonna | Uso |
|---------|-----|
| `booking_date` / `value_date` | Date ISO `YYYY-MM-DD` |
| `debit` / `credit` | Uscita / entrata |
| `reconcile_ref` | Nota libera o riferimento auto da match (`SH:…`, `TT:…`) |
| `statement_period` | Es. `2025-04` |
| `tiktok_fee_amount`, `tiktok_payment_ids`, `shopify_order_labels` | Popolati dal match |

---

## 6. Politica “niente duplicati”

| Dato | Comportamento su re-import |
|------|----------------------------|
| Ordine Shopify | Stesso `shopify_order_id` → **saltato** (non aggiornato) |
| Righe TikTok / line items | Stesso `row_hash` (stessi valori colonna) → **saltato** |
| Movimento banca | Stesso hash movimento → **saltato** |

Per **rigenerare** pagamenti TikTok con colonne nuove: `clear-tiktok-payments --yes` o import con `--replace-tiktok-payments`.

Se il DB è molto vecchio (senza `row_hash` / `imported_at`), va fatto backup e ricreato — vedi README.

---

## 7. Match banca: criteri dettagliati

```mermaid
sequenceDiagram
    participant B as bank_transactions
    participant T as tiktok_payments
    participant S as shopify_orders
    participant M as reconciliation_matches

    B->>B: credit > 0 ?
    B->>T: stessa booking_date = recon_payment_date
    T->>T: importo compatibile (tol + commissioni)
    alt più candidati
        M->>M: ambiguous = 1
    else un candidato
        T->>S: tiktok_order_id → shopify tag
        M->>M: bank_transaction_id, diff importi
        B->>B: reconcile_ref = SH:… o TT:…
    end
```

**Payment principale** (vista ordini): usato per confronto “ordine ↔ TikTok”, non necessariamente uguale alla singola riga payment abbinata in banca (il match itera su tutte le righe payment del giorno).

---

## 8. Etichette UI web (column labeling)

Le tabelle `/browse/*` mostrano intestazioni in **italiano compatto**, non i nomi grezzi delle colonne SQLite.

| Meccanismo | Dove |
|------------|------|
| Dizionari per tabella | `src/tiktok_shopify_reconcile/web/web_labels.py` |
| Helper `browse_column_labels(table, columns)` | Mappa `nome_colonna` → etichetta per template |
| Header già costruiti in Python | Ordini Shopify/TikTok, pagamenti TikTok, riconciliazione ordini (prima colonna = link ordine) |
| Template `column_labels` | `browse.html`, `shopify_payments_browse.html`, `shopify_payout_transactions_browse.html` |

**Label ordine** (nome visibile, es. `#2190`): campo `order_label` / `order_name` su `shopify_orders`; in banca/PayPal anche `shopify_order_labels` (testo aggregato dopo il match).

**Navigazione header**: abbreviazioni fisse (SH, Ord. TT, Pag. SH, …) in `base.html`; titolo prodotto **Nixxis Hub** via `APP_NAME`.

Per aggiungere etichette a una nuova colonna: estendi il dizionario in `web_labels.py` per quella tabella (o `COMMON_COL_LABELS` se condivisa).

---

## 9. Interfaccia web vs CLI

Stesse operazioni, canali diversi:

| Operazione | CLI | Web |
|------------|-----|-----|
| Import Shopify/TikTok | `import` | POST `/upload` |
| Import PDF banca | `import-bank` | upload su `/upload` |
| Match banca | `match-bank` | POST `/bank/run-match` |
| Report stato | `report` | `/` + browse |
| Ricevuta | `receipt` | (principalmente CLI) |

---

## 10. Concetti Python usati nel progetto

### `@dataclass`

Classi “contenitori di dati” con costruttore generato automaticamente:

- `BankMovement` — un movimento parsato dal PDF
- `ImportResult`, `DedupeStats`, `BankImportResult`, `BankMatchSummary`, `ReceiptResult`

I campi elencati nella classe sono attributi; le `def` **fuori** dalla classe sono funzioni di modulo indipendenti.

### Regex + `re.compile`

Pattern precompilati per estrarre campi da righe testo PDF (vedi `bank_sella.py`).

### Pandas

Lettura CSV/XLSX, normalizzazione colonne, `to_sql` verso SQLite.

---

## 11. Variabili d’ambiente

| Variabile | Default | Effetto |
|-----------|---------|---------|
| `TSR_DB` | `data/reconcile.db` | Percorso database |
| `TSR_HOST` | `127.0.0.1` | Bind server web |
| `TSR_PORT` | `8765` | Porta server web |

---

## 12. Diagramma entità (relazioni logiche)

```mermaid
erDiagram
    shopify_orders ||--o{ shopify_order_line_items : has
    shopify_orders ||--o| reconciliation_matches : match
    shopify_orders ||--o| receipts : receipt
    tiktok_payments }o--|| shopify_orders : tiktok_order_id
  tiktok_order_details }o--|| shopify_orders : tiktok_order_id
    bank_transactions ||--o| reconciliation_matches : bank_tx
    reconciliation_orders ||--|| shopify_orders : view
    reconciliation_detail ||--|| reconciliation_orders : view
```

---

## 13. Estensioni e limiti noti

- **Anagrafica ricevute**: oggi principalmente nome cliente da CSV Shopify; P.IVA/indirizzo da arricchire con export più completi.
- **Parser banca**: euristico sul testo PDF; formati PDF diversi o descrizioni atipiche possono richiedere aggiustamenti regex.
- **Match**: sensibile ad allineamento date (contabile banca vs *Payment completion date* TikTok) e a colonne payment scelte all’import.
- **Due negozi Shopify** (VC / VS): supporto tramite prefissi file e `shopify_export_orders.merge_labeled_vc_vs_exports`.

---

## 14. Dove approfondire nel codice

| Argomento | File | Simbolo da cercare |
|-----------|------|-------------------|
| Import completo | `pipeline.py` | `run_import` |
| Vista ordini TikTok | `pipeline.py` | `_build_reconciliation_view` |
| Tag TikTok su Shopify | `shopify.py` | `extract_tiktok_id_from_tags_concat` |
| Fogli Excel TikTok | `tiktok.py` | `load_tiktok_income` |
| Parser PDF Sella | `bank_sella.py` | `parse_sella_statement_text` |
| Match incassi | `bank_match.py` | `run_bank_payment_match` |
| CLI comandi | `cli.py` | `main` |
| Route web | `web/app.py` | `@app.get`, `@app.post` |
| Etichette colonne web | `web/web_labels.py` | `browse_column_labels` |

---

*Documento generato per orientamento interno al progetto. Aggiornare quando cambiano schema DB o flussi di match.*
