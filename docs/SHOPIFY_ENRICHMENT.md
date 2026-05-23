# Arricchimento dati Shopify (branch `feature/shopify-enrich-db`)

## Obiettivo

1. Salvare in SQLite indirizzi e dati cliente dall’**export CSV dettagliato** (oltre a nome e totali).
2. **Aggiornare** ordini già importati al re-import dello stesso CSV.
3. Provare la **connessione Admin API** prima del sync completo.

## Nuove colonne `shopify_orders`

| Colonna | Origine CSV (export dettagliato) |
|---------|----------------------------------|
| `shopify_customer_id` | Customer ID |
| `billing_company` | Billing Company |
| `billing_address1` | Billing Address1 / Billing Street |
| `billing_address2` | Billing Address2 |
| `billing_city` | Billing City |
| `billing_zip` | Billing Zip |
| `billing_province` | Billing Province |
| `billing_country` | Billing Country |
| `billing_phone` | Billing Phone / Phone |
| `shipping_*` | Shipping Name, Address1, … |
| `customer_note` | Note |

Le colonne vengono create con `ALTER TABLE` al primo import che le contiene.

## Re-import per popolare ordini vecchi

Gli ordini **già** in DB non vengono reinseriti, ma:

```powershell
tiktok-shopify-import import --shopify "C:\path\export_dettagliato.csv" --db data\reconcile.db
```

aggiorna l’anagrafica sulle righe esistenti (`enrich_shopify_orders_from_export`).  
In output: `anagrafica aggiornata su ordini esistenti N`.

Serve l’export **dettagliato** (con `Id`, `Lineitem name`, `Billing Address1`, …), non il CSV legacy ridotto.

## Probe API Shopify

### Dove salvare il token (consigliato)

1. Copia `.env.example` → **`.env`** nella root del progetto (`tiktok-shopify-reconcile\.env`).
2. Inserisci shop e token (il file `.env` è in `.gitignore` e **non** va su Git).

```env
SHOPIFY_SHOP=vanille-cosmetics.myshopify.com
SHOPIFY_ACCESS_TOKEN=shpat_xxxxxxxx
```

All’avvio, `tiktok-shopify-import` carica automaticamente `.env` (senza sovrascrivere variabili già definite nel terminale).

| Variabile | Esempio |
|-----------|---------|
| `SHOPIFY_SHOP` | `mionegozio.myshopify.com` |
| `SHOPIFY_ACCESS_TOKEN` | token Admin API (`shpat_...`) |

**Non** mettere il token in `config.py`, nel codice o in commit Git.

### Alternativa: solo sessione PowerShell

```powershell
$env:SHOPIFY_SHOP = "vc-store.myshopify.com"
$env:SHOPIFY_ACCESS_TOKEN = "shpat_..."
tiktok-shopify-import shopify-probe
```

Valido fino a chiusura del terminale.

Test connessione (con `.env` già presente):

```powershell
tiktok-shopify-import shopify-probe
```

Un ordine (JSON campi per mapping futuro):

```powershell
tiktok-shopify-import shopify-probe --order-id 7042070217040
```

Override senza env:

```powershell
tiktok-shopify-import shopify-probe --shop vc-store.myshopify.com --token shpat_... --order-id 123
```

## Script bonifica (tutti gli ordini via API)

Dopo `shopify-probe` OK, allineare il DB agli ordini già importati da CSV:

```powershell
# Conta senza scrivere
tiktok-shopify-import shopify-bonifica --db data\reconcile.db --since 2026-01-01 --dry-run

# Aggiorna anagrafica + totali su ordini presenti in DB
tiktok-shopify-import shopify-bonifica --db data\reconcile.db --since 2026-01-01 --store VC
```

Comportamento:

| Azione | Dettaglio |
|--------|-----------|
| Legge | Tutti gli ordini con `created_at >= --since` (paginazione 50 per pagina) |
| Aggiorna | Solo righe già in `shopify_orders` (stesso `shopify_order_id`) |
| Non inserisce | Ordini solo su Shopify → contatore `not_in_db` (import CSV prima) |

Campi aggiornati: colonne anagrafiche + email, date, totali, sconto, spedizione, tag, payment.

**Permessi app:** `read_orders`; per ordini più vecchi di 60 giorni serve anche `read_all_orders` ([documentazione Shopify](https://shopify.dev/docs/api/usage/access-scopes#orders-permissions)).

Due negozi (VC / VS): eseguire la bonifica **due volte** con `SHOPIFY_SHOP` / token diversi e `--store VC` o `--store VS`.

### Evoluzioni previste

- [ ] Inserimento ordini mancanti + `shopify_order_line_items` da API
- [ ] Bonifica righe articolo e `taxLines` per ricevute
- [ ] Codice cliente progressivo e P.IVA (metafield)
- [ ] VC + VS in un unico comando (config multi-shop)

Vedi anche [ARCHITETTURA.md](ARCHITETTURA.md).
