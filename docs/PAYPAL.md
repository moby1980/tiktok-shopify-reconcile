# PayPal — estratto conto e riconciliazione ordini

Gli ordini pagati con PayPal **non** compaiono subito in banca: restano sul conto PayPal fino al trasferimento. La riconciliazione ordine ↔ incasso avviene sull’**estratto PayPal** (come banca Sella per TikTok/Shopify Payments).

## Configurazione `.env`

```env
PAYPAL_CLIENT_ID=...
PAYPAL_CLIENT_SECRET=...
PAYPAL_MODE=live
```

Usa `sandbox` solo per test. Credenziali da [PayPal Developer](https://developer.paypal.com/) → App → REST API credentials.

### Errore 403 NOT_AUTHORIZED

OAuth ok, ma `Transaction Search` non abilitato sull'app REST:

1. [developer.paypal.com](https://developer.paypal.com/) → **My Apps & Credentials**
2. Scheda **Live** (o Sandbox) → apri la tua app
3. Spunta **Transaction Search** → **Save**
4. Account **Business** collegato all'app
5. Nuovo token: `tiktok-shopify-import paypal-probe --refresh-token`

PayPal può mettere fino a ~9h per aggiornare scope su token già emessi; `--refresh-token` ne richiede uno nuovo.

## CLI

```powershell
# Verifica OAuth + Transaction Search
tiktok-shopify-import paypal-probe
tiktok-shopify-import paypal-probe --refresh-token

# Scarica movimenti (finestre da 31 giorni)
tiktok-shopify-import paypal-sync-statement --db data\reconcile.db --since 2026-01-01
tiktok-shopify-import paypal-sync-statement --db data\reconcile.db --since 2024-01-01
# Ultimi 3 anni (massimo storico API PayPal)
tiktok-shopify-import paypal-sync-statement --db data\reconcile.db --years 3

# Abbina ordini Shopify (payment_method con "paypal") alle righe credit PayPal
tiktok-shopify-import match-paypal --db data\reconcile.db
```

## Web

- Dashboard: **Sync estratto PayPal**, **Riconcilia PayPal**
- Menu: **PayPal** → `/browse/paypal_transactions`
- Stesse colonne concettuali della banca: debit/credit, ordini collegati, `riferimento` (`SH:…`)

## Match

1. Righe PayPal con `credit > 0` e non trasferimento verso banca (`is_payout_transfer = 0`)
2. Ordini con `payment_method` contenente `paypal`
3. Priorità: `invoice_id` PayPal = `order_name`, poi data ordine + importo (`total_sales`)

Il trasferimento PayPal → banca (codice evento T03xx) resta visibile nell’estratto ma **non** viene usato per abbinare singoli ordini.
