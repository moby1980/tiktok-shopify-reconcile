# Klarna — settlement CSV e riconciliazione banca

## File di ingresso

Export dal **Klarna Merchant Portal**: `settlements.*.csv` (delimitatore `;`).

Struttura:

1. Riga riepilogo annuale (`summary_*`)
2. Per ogni payout: riga totali settlement (`payment_reference`, `payout_date`, `total_settlement_amount`, …)
3. Righe ordine: `SALE`, `FEE` (e eventuali `RETURN`) con `merchant_reference1` = ordine Shopify (`#2197`) o `gid://shopify/PaymentSession/…`

## Database

| Tabella | Contenuto |
|---------|-----------|
| `klarna_settlements` | Un payout Klarna → importo netto in banca |
| `klarna_orders` | Ordini nel payout: vendita, fee, `shopify_order_id`, proposta `shopify_candidate_id`, stato `shopify_match_status` (`suggested`, `confirmed`, `rejected`, …) |

## Flusso

1. **Carica** — `/upload` → file Klarna CSV (oppure CLI `import-klarna --csv …`)
2. **Riconcilia Klarna** — `/browse/klarna_settlements` → **Riconcilia Klarna** (oppure `match-klarna`)
   - Collega `merchant_reference1` → `shopify_orders.order_name` / `order_label`
   - Se il CSV non ha `#NNNN` (tipico **TikTok + Klarna**), propone un ordine Shopify con stesso **importo lordo** e **data vendita** (±5 gg); in `/browse/klarna_orders` puoi **Conferma**, **Rifiuta**, o **Salva** un ordine scritto a mano (`VS-1004`). Solo ordini collegati/confermati entrano nel rif. banca; in payout compare `?VS-1004` finché è solo proposta
   - Abbina payout a movimento banca `BONIFICO … KLARNA` per **importo** (`total_settlement_amount`) e **data** (entro 14 giorni da `payout_date`)
   - Colonna **Banca**: link per data/importo (es. `27/03/2025 · 85,82 €`), non cercare per `#id` in Ricerca banca (altri movimenti contengono le stesse cifre negli id Shopify)
   - Scrive `reconcile_ref` tipo `KL:141251406|SH:123|SH:456` su settlement e banca
   - Aggiorna `reconciliation_matches` con `bank_transaction_id` e `klarna_settlement_id`

## CLI

```bash
tiktok-shopify-import import-klarna --csv "settlements….csv" --db data/reconcile.db
tiktok-shopify-import match-klarna --db data/reconcile.db
```

## Note

- PayPal si riconcilia sull’estratto PayPal; Klarna sull’export settlement + bonifico banca (come Shopify Payments / TikTok).
- Payout senza ancora incasso in banca restano con `bank_transaction_id` vuoto (es. settlement dicembre se la banca arriva dopo).
