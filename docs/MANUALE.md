# Manuale d’uso — Nixxis Hub

Applicazione locale per riconciliare ordini, incassi e documenti contabili dei negozi **Vanille Cosmetics** (VC) e **Vanille Shop** (VS), più TikTok Shop, PayPal, Klarna, Stripe, GoodBarber, banca e carta.

Nome in interfaccia: **Nixxis Hub**.  
Cartella del progetto: `nixxis-hub`. I comandi nuovi sono `nixxis-hub-web` e `nixxis-hub-import`; `tiktok-shopify-web` e `tiktok-shopify-import` continuano a funzionare.

I dati restano sul computer, nel database SQLite `data/reconcile.db`.

---

## 1. A cosa serve

Nixxis Hub collega:

| Fonte | Cosa rappresenta |
|-------|------------------|
| Shopify (CSV o API) | Ordini dei due negozi |
| TikTok Shop (Excel reddito o CSV ordini) | Dettaglio ordini e pagamenti marketplace |
| Banca Sella (PDF mensile) | Movimenti reali in conto |
| PayPal (API) | Estratto conto PayPal |
| Klarna (CSV settlement) | Payout Klarna e ordini collegati |
| Shopify Payments (CSV o API) | Payout verso banca |
| Carta di credito (CSV/Excel) | Movimenti carta |
| GoodBarber + Stripe | Ordini app mobile e payout Stripe |
| Ricevute / fatture PDF | Documenti REGIVA per ordine |

Obiettivo operativo:

1. capire se un ordine è stato incassato e su quale canale;
2. abbinare gli incassi ai movimenti di banca, PayPal o carta;
3. assegnare i **reg PN** (progressivi di prima nota);
4. emettere ricevute e fatture;
5. preparare i file per il commercialista;
6. creare etichette GLS e inviare il tracking a Shopify.

---

## 2. Concetti da conoscere

### 2.1 Due negozi

| Negozio | Codice | Etichetta ordine |
|---------|--------|------------------|
| Vanille Cosmetics | VC | `#2393` |
| Vanille Shop | VS | `VS-1132` oppure `VS_1132` |

### 2.2 Anno di lavoro

In alto a destra, campo **Anno** + **OK**. Filtra liste, banca, PayPal, carta, ricevute, report e sync API.

- Il **caricamento file** non è filtrato: importa sempre tutto il file.
- **×** toglie il filtro e mostra tutti gli anni.
- Su una pagina, **Mostra tutti gli anni su questa pagina** ignora il filtro solo lì.

Imposta l’anno prima di lavorare un esercizio (es. `2025` o `2026`).

### 2.3 Reg PN e REGIVA

Sono due numerazioni diverse.

| Nome | Dove si usa | Significato |
|------|-------------|-------------|
| **Reg PN** | Banca, PayPal, Carta, Note PN | Progressivo di prima nota sull’estratto. Riparte da 1 ogni anno. |
| **REGIVA** | Ricevute PDF | Progressivo della ricevuta fiscale. Segue la sequenza contabile annuale. |

Non usare il numero REGIVA come reg PN, e viceversa.

### 2.4 Riferimenti automatici (`reconcile_ref`)

Dopo una riconciliazione, un movimento può avere un riferimento tipo:

| Prefisso | Significato |
|----------|-------------|
| `SH:…` | Collegato a un ordine Shopify |
| `TT:…` | Collegato a un pagamento TikTok |
| `SP:…` | Collegato a un payout Shopify Payments |
| `PP:…` | Collegato a una riga PayPal |
| `KL:…` | Collegato a un settlement Klarna |
| `BK:…` | Collegato a un movimento banca |

### 2.5 Segnalibro Reg PN

Sulla home e sulle pagine di consultazione compare un riquadro giallo **Reg PN**: mese di lavoro, ultimo progressivo, prossima riga da numerare, link **Riprendi**. Serve a riprendere la numerazione da dove l’avevi lasciata.

---

## 3. Installazione e avvio

### 3.1 Prima installazione

Apri PowerShell:

```powershell
cd C:\Users\User\projects\nixxis-hub
py -3 -m venv .venv
.\.venv\Scripts\activate
pip install -e ".[web]"
```

Per le spedizioni GLS con browser (fallback Web Labeling):

```powershell
pip install -e ".[web,shipping]"
playwright install
```

Copia `.env.example` in `.env` e compila le credenziali (vedi § 4). Il file `.env` non va condiviso né messo in Git.

### 3.2 Avvio quotidiano

Doppio clic su `start-web.bat`, oppure:

```powershell
cd C:\Users\User\projects\nixxis-hub
.\.venv\Scripts\activate
nixxis-hub-web
```

Poi apri nel browser: **http://127.0.0.1:8765**

Per fermare il server: nella finestra del terminale premi `Ctrl+C`.

Se la pagina sembra vecchia dopo un aggiornamento: `Ctrl+F5`.

### 3.3 Variabili di ambiente utili

| Variabile | Default | Effetto |
|-----------|---------|---------|
| `TSR_DB` | `data/reconcile.db` | Percorso del database |
| `TSR_HOST` | `127.0.0.1` | Indirizzo del server |
| `TSR_PORT` | `8765` | Porta del server |

---

## 4. Configurazione (`.env`)

Compila solo ciò che usi. Dopo ogni modifica a `.env` **riavvia** `nixxis-hub-web`.

### 4.1 Shopify (sync ordini, payout, tracking)

```env
SHOPIFY_SHOP=vanille-cosmetics.myshopify.com
SHOPIFY_ACCESS_TOKEN=shpat_...
SHOPIFY_TRACKING_COMPANY=GLS
```

Permessi minimi dell’app:

- `read_orders`
- per ordini più vecchi di 60 giorni: anche `read_all_orders`
- per inviare il tracking: `read_merchant_managed_fulfillment_orders` e `write_merchant_managed_fulfillment_orders`

I due negozi hanno shop e token distinti. La sync web usa le credenziali presenti in `.env` in quel momento. Per il secondo negozio, cambia shop/token, riavvia, poi rilancia la sync (oppure usa la CLI con `--shop` / `--token` / `--store`).

### 4.2 PayPal

```env
PAYPAL_CLIENT_ID=...
PAYPAL_CLIENT_SECRET=...
PAYPAL_MODE=live
```

Sull’app REST PayPal deve essere attivo **Transaction Search**. Se compare errore 403, abilitalo, salva, poi:

```powershell
tiktok-shopify-import paypal-probe --refresh-token
```

### 4.3 GLS (etichette MU162)

```env
GLS_SEDE=FS
GLS_PASSWORD=...
GLS_CODICE_CLIENTE=...
GLS_CODICE_CONTRATTO=...
```

Senza queste quattro voci la creazione etichette da Hub non parte.

### 4.4 Altre opzioni

| Variabile | Uso |
|-----------|-----|
| `RECEIPT_ARCHIVE_DIR` | Cartella PDF ricevute già emesse (archivio FAT) |
| `BANK_OWNER_NAMES` | Nome del titolare sul conto, per i bonifici girati (default: `BIANCHI ENRICO`) |
| `SMTP_*` e `ACTIVITIES_DIGEST_TO` | Email di riepilogo attività |
| `TSR_PUBLIC_BASE_URL` | Link nelle email (default `http://127.0.0.1:8765`) |
| `ANTHROPIC_API_KEY` | Facoltativa: abilita **Leggi con AI** nelle fatture estere |
| `TD17_AI_MODELLO` | Modello AI (default `claude-opus-5-5`) |
| `NIXXIS_SECRET_KEY` | Chiave dei cookie di sessione; se manca viene creata in `data/.secret_key` |

---

## 5. Mappa dell’interfaccia

Barra in alto:

| Voce | Contenuto |
|------|-----------|
| **Nixxis Hub** | Dashboard |
| **Carica** | Import file |
| **Ordini** ▾ | Ordini Shopify, righe articolo, TikTok, GoodBarber, riconciliazione |
| **Incassi** ▾ | Banca, PayPal, carta, payout Shopify / Klarna / Stripe |
| **Contabilità** ▾ | Ricevute, Note PN, report incassi, registro corrispettivi, fatture estere (TD17, TD18, TD19) |
| **Spedizioni** ▾ | Etichette GLS e monitor tracking |
| **Attività** | Kanban e reminder |
| **Cerca reg** | Cerca un reg PN su Banca, Carta e PayPal |
| **Anno** | Filtro anno di lavoro |

Clic su **Ordini**, **Incassi**, **Contabilità** o **Spedizioni** apre il sottomenu. Un secondo clic, Esc o un clic fuori lo chiude. La voce dell’area corrente resta evidenziata.

Scorciatoie di lavoro:

- clic sull’intestazione di una colonna: nasconde la colonna; l’occhio la ripristina;
- se esci da una pagina con modifiche non salvate, l’app chiede se salvare;
- le operazioni lunghe mostrano una clessidra: non chiudere la pagina.

---

## 6. Flusso di lavoro consigliato

Ordine tipico per un mese o un anno:

1. Imposta l’**anno di lavoro**.
2. Importa o scarica gli **ordini Shopify** (CSV o API).
3. Importa **TikTok** (se ci sono vendite marketplace).
4. Scarica **payout Shopify**, **PayPal**, e carica **Klarna**, **Stripe**, **GoodBarber**, **carta**.
5. Carica l’**estratto banca PDF** del mese.
6. Lancia le riconciliazioni: **Riconcilia banca**, **Riconcilia PayPal**, **Riconcilia Klarna**.
7. Controlla i movimenti colorati e i bonifici da abbinare.
8. Assegna i **reg PN** e salva.
9. Crea **Note PN** dove manca un documento o c’è un’anomalia.
10. Genera le **ricevute** mancanti e, se serve, le fatture.
11. Esporta **Report incassi**, **Registro corrispettivi** e **ZIP commercialista**.

---

## 7. Dashboard

La home mostra il percorso del database, i conteggi per tabella e il riepilogo di riconciliazione Shopify/TikTok.

Pulsanti principali:

| Pulsante | Cosa fa |
|----------|---------|
| **Riconcilia banca** | Abbina gli incassi in conto a TikTok, payout Shopify, trasferimenti PayPal, YouTube/Google |
| **Scarica ordini Shopify (API)** | Inserisce ordini nuovi e aggiorna quelli già in archivio (totali, resi, righe) |
| **Scarica payout Shopify (API)** | Scarica i bonifici Shopify Payments |
| **Sync PayPal (anno lavoro)** | Scarica l’estratto PayPal dall’inizio dell’anno di lavoro |
| **Sync PayPal (3 anni)** | Scarica lo storico massimo consentito dall’API |
| **Riconcilia PayPal** | Abbina gli ordini pagati con PayPal alle righe dell’estratto PayPal |

La sync Shopify/PayPal usa l’anno di lavoro. Se l’anno non è impostato, la sync Shopify parte dal 1° gennaio 2026.

---

## 8. Caricare i file

Menu **Carica**. Basta **un** file; gli altri sono facoltativi.

| Campo | File da usare | Note |
|-------|---------------|------|
| Shopify CSV | Export ordini Shopify | Preferisci l’export dettagliato (con righe articolo e indirizzi). Reimportare aggiorna l’anagrafica degli ordini già presenti. |
| TikTok | `.xlsx` reddito oppure CSV «Tutti ordini» | Per l’Excel lascia i nomi foglio suggeriti: `Order details`, `Payments`. |
| Klarna | `settlements.*.csv` | Delimitatore `;`, dal Merchant Portal. |
| Estratto banca | PDF Banca Sella | Un PDF al mese. Compila il periodo, es. `2025-12`. |
| Carta di credito | `ListaMovimentiCarta*.csv` | Preferisci il CSV: l’Excel può alterare date e centesimi. |
| GoodBarber | `export-ordersclosed-*.csv` | Ordini chiusi dell’app. |
| Stripe | `Stripe_all_payouts.csv` | Payout verso banca. |
| Shopify Payments | `*_payouts_export_*.csv` e `*_payment_transactions_export_*.csv` | Per Vanille Shop le transazioni sono obbligatorie. Indica lo store (`VS` / `VC`). |
| Anno ordini Shopify | `0` = tutti gli anni | Es. `2025` importa solo quell’anno. |
| Svuota e reimporta tiktok_payments | Casella | Usala solo se i pagamenti TikTok in archivio sono incompleti o con colonne vecchie. |

Dopo **Importa** torni in dashboard con i conteggi inseriti/saltati.

I file originali restano sul computer, nelle cartelle `data/` (estratti banca in `data/estratti_ba`, PayPal in `data/estratti_pp`, carta in `data/credit_card`, e così via). Nella pagina **Carica** c’è lo **storico file caricati**, raggruppato per fonte (banca, PayPal, carta, Klarna…), con link per aprirli. PayPal oggi si aggiorna soprattutto dalla sync API: se c’è un PDF di estratto, lo trovi comunque in quello storico.

Se un estratto banca è stato caricato in passato dalla pagina web, i movimenti restano nel database anche quando il PDF originale non è più disponibile: lo storico in **Carica** lo segnala.

### 8.1 Cosa succede se ricarichi lo stesso file

| Dato | Comportamento |
|------|----------------|
| Ordine Shopify già presente | Non viene duplicato; l’anagrafica viene aggiornata se il CSV è dettagliato |
| Riga TikTok identica | Saltata |
| Movimento banca identico | Saltato |
| Payout / PayPal già visti | Aggiornati o saltati, senza duplicati |

---

## 9. Ordini Shopify e TikTok

### 9.1 Ordini Shopify (`SH`)

Cerca per numero (`#2393`, `VS-…`) o ID, filtra per importo e date.

- **Solo senza incasso**: ordini bonifico/manuali ancora senza traccia di pagamento.
- Di default gli ordini a totale zero (ebook, virtuali) sono nascosti. **Vedi tutti** li mostra.
- Un clic sul numero apre la scheda ordine: dati, righe, eventuale link TikTok, etichetta di spedizione.

Le righe gialle segnalano un ordine senza incasso.

### 9.2 Riconciliazione ordini (`Riconc.`)

Confronta ogni ordine Shopify con TikTok.

| Stato | Significato |
|-------|-------------|
| `matched` | Ordine trovato su TikTok |
| `shopify_missing_tiktok_tag` | Nei tag Shopify manca l’ID TikTok (`TikTokOrderID:…` o `TikTok Shop #…`) |
| `tiktok_order_not_found` | Il tag c’è, ma l’ordine non è negli export TikTok importati |

`Dett.` unisce ordine, pagamento TikTok, banca e ricevuta.

---

## 10. Banca

Pagina **Banca**.

### 10.1 Filtri

- **Da / A** e **Ricerca**, poi **Filtra**.
- **Anno intero** ripristina 1° gennaio – 31 dicembre dell’anno di lavoro.
- **Solo bonifici da riconciliare**: mostra solo i bonifici privati in entrata senza reg PN.

### 10.2 Colori delle righe

| Colore | Significato |
|--------|-------------|
| Arancio | Bonifico privato in entrata non ancora riconciliato |
| Rosso | Bonifico senza nessun ordine candidato: va chiuso a mano |
| Indaco | Payout di piattaforma (PayPal / Stripe / Google) non riconciliato |

### 10.3 Azioni

| Pulsante | Uso |
|----------|-----|
| **Riconcilia banca** | Rilancia gli abbinamenti automatici |
| **Ripristina ordini** | Riscrive sulle righe già abbinate le etichette ordine prese dall’indice ricevute |
| **Salva reg PN** | Salva i progressivi della pagina corrente |
| **Stampa PDF** / **Excel** | Esporta la vista filtrata |

Sulla cella reg PN:

- il numero si può scrivere a mano;
- il pulsante di suggerimento copia il valore proposto;
- l’icona nota crea o apre una **Nota PN** collegata al movimento.

Se l’app propone un bonifico ↔ ordine, puoi **accettare** la proposta: il movimento viene collegato a quell’ordine.

I bonifici in entrata «DA» il titolare del conto (`BANK_OWNER_NAMES`) sono trattati come pagamenti cliente girati: l’abbinamento usa importo e data, non il nome.

### 10.4 Dopo l’import del PDF

1. Controlla che date e importi siano plausibili (il parser è euristico).
2. Lancia **Riconcilia banca**.
3. Lavora prima i bonifici arancio/rossi e i payout indaco.
4. Numera i reg PN in ordine di data contabile.

---

## 11. PayPal

Gli ordini pagati con PayPal **non** arrivano subito in banca: restano sul conto PayPal fino al trasferimento.

1. Dalla home o dalla pagina **PayPal**: **Sync** (anno di lavoro, da una data, o storico 3 anni).
2. **Riconcilia PayPal**: abbina gli ordini Shopify con metodo PayPal alle righe in entrata.
3. Assegna i reg PN e **Salva reg PN**.

Criteri di match, in ordine:

1. `invoice_id` PayPal uguale al nome ordine;
2. altrimenti data ordine + importo.

I trasferimenti PayPal → banca restano visibili ma **non** si usano per abbinare i singoli ordini. Quei trasferimenti si riconciliano poi sulla **Banca** con **Riconcilia banca**.

---

## 12. Klarna

1. Carica `settlements.*.csv`.
2. Apri **Klarna** → **Riconcilia Klarna**.
3. Apri **Kl. ord.** (di default mostra le proposte da confermare).

Molti pagamenti Klarna arrivano da TikTok: nel CSV spesso manca il numero Shopify. L’app propone un ordine con stesso importo lordo e data vendita entro ±5 giorni.

Sulle righe rosse:

- **Conferma** la proposta;
- **Rifiuta**;
- oppure scrivi l’ordine a mano (`VS-1004`) e salva.

Solo gli ordini collegati o confermati entrano nel riferimento banca. Finché è solo una proposta, sul payout compare `?VS-1004`.

Il payout Klarna si abbina al bonifico `BONIFICO … KLARNA` per importo e data (entro 14 giorni). In colonna **Banca** usa il link data/importo: non cercare l’id interno nella ricerca banca.

Un payout senza ancora l’incasso in conto resta senza movimento banca: è normale se l’estratto del mese non è ancora stato caricato.

---

## 13. Shopify Payments, Stripe, GoodBarber, carta

### 13.1 Shopify Payments

Scarica i payout da API (**Pag. SH**) oppure carica i CSV da **Carica**. Poi **Riconcilia banca**. Il riferimento tipico è `SP:…`.

### 13.2 Stripe

Carica `Stripe_all_payouts.csv`. La pagina **Stripe** mostra se ogni payout ha un riscontro in banca (importo + data). **Solo senza banca** elenca quelli aperti. Dopo un nuovo estratto, usa il ricalcolo del match banca se presente in pagina.

### 13.3 GoodBarber

Carica l’export ordini chiusi. La pagina collega, quando possibile:

fattura / reg IVA → payout Stripe → movimento banca.

**Solo senza reg IVA** mostra gli ordini ancora aperti. `mov.N` è l’id interno del movimento, non il reg PN.

### 13.4 Carta

Dopo il caricamento, pagina **Carta**: filtra per data operazione, cerca, assegna reg PN, **Salva reg PN**. Stesse regole di salvataggio della banca: vale la pagina corrente.

---

## 14. Reg PN — come numerare

1. Imposta l’anno di lavoro.
2. Apri Banca, PayPal o Carta sul mese da chiudere.
3. Controlla il segnalibro **Reg PN** (prossimo numero e prossima riga).
4. Scrivi o accetta il progressivo su ogni movimento da registrare.
5. Clicca **Salva reg PN** prima di cambiare pagina.
6. Usa **Cerca reg** per ritrovare un numero già assegnato.

Le Note PN hanno un proprio progressivo annuale, sempre modificabile. Campo vuoto in modifica = riassegna il progressivo e aggiorna l’estratto collegato.

---

## 15. Note PN

Menu **Note PN**. Sono promemoria da registrare in contabilità.

Puoi crearle:

- dalla pagina Note PN;
- dall’icona nota su un movimento di banca, carta o PayPal;
- da un ordine Shopify senza incasso.

Campi principali: data, importo, estratto (Banca / Carta / PayPal), reg PN, testo, eventuale allegato.

- **Salva modifiche** dopo aver editato le righe.
- Spunta **Risolta** per chiudere la nota (le risolte sono nascoste di default).
- Le note in evidenza rossa sono da trattare per prime.
- Si possono esportare.

Nel report incassi, una Nota PN può **giustificare** un corrispettivo altrimenti aperto.

---

## 16. Ricevute e fatture

Menu **Ricevute**.

- Una ricevuta PDF per ordine Shopify.
- File in `data/ricevute/<anno>/REGIVA-<n>-<ordine>.pdf`.
- Dal 2026 il PDF è nel formato dettagliato; gli anni precedenti usano il formato semplificato.
- Il progressivo segue `regiva_sequence` (dopo 398 viene 399, e così via).

### 16.1 Generare

1. Filtra per date, ordine, o **Solo senza ricevuta**.
2. **Seleziona senza ricevuta**, poi **Genera selezionate**.
3. Oppure **Genera tutte mancanti** per l’anno del filtro.
4. **Rigenera PDF** ricrea il file anche se esiste già (stesso numero).

Dalla scheda: **Apri**, **Scarica**, **Rigenera**, **Fattura**.

### 16.2 Fattura

Se il cliente chiede fattura: pulsante **Fattura** sulla riga dell’ordine. Si apre la fattura elettronica già compilata con i dati dell’ordine (vedi 17.5).

Le vecchie fatture solo in PDF restano consultabili, ma non sono fatture elettroniche: sono elencate in **Fatture ai clienti** per poterle regolarizzare. Nello ZIP delle ricevute, per gli ordini fatturati elettronicamente c’è ancora la ricevuta; le fatture hanno uno ZIP proprio.

### 16.3 ZIP commercialista

**Prepara ZIP commercialista** → scegli anno e mesi → **Scarica ZIP**.

### 16.4 Archivio ricevute già emesse

Se le ricevute storiche sono già in PDF (es. cartella FAT), importale da CLI:

```powershell
tiktok-shopify-import receipt-archive-import --dir "C:\Users\User\Documents\2025\FAT 2025" --year 2025
```

I PDF devono essere riconoscibili (numero ricevuta / ordine). Dopo l’import, **Ripristina ordini** in Banca riallinea le etichette.

Per impostare il prossimo numero REGIVA:

```powershell
tiktok-shopify-import regiva-sequence-status --year 2026
tiktok-shopify-import set-regiva-sequence --year 2026 --next 399
```

---

## 17. Report per il commercialista

### 17.1 Report incassi

Tab: **Banca**, **PayPal**, **Carta**, **Senza incasso**.

Contiene movimenti, canale di pagamento, REGIVA suggeriti, commissioni e Note PN.

- **Senza incasso**: ordini bonifico/manuali senza traccia in banca.
- Se un ordine collegato non ha ricevuta (es. ordine di dicembre incassato a gennaio), compare tra gli ordini senza ricevuta: genera il PDF da **Ricevute**.
- **Genera ricevute mancanti** crea i PDF degli ordini nel filtro corrente.
- **Esporta CSV** per l’invio.

### 17.2 Registro corrispettivi

Excel mensile: data ordine, numero, imponibile, IVA 22%, totale. Esclusi ordini annullati e a totale zero. Imponibile = totale ÷ 1,22.

Scegli l’anno → **Scarica Excel**.

### 17.3 Fatture estere (TD17, TD18, TD19)

Menu **Contabilità → Fatture estere (TD17-18-19)**. Registra le fatture dei fornitori esteri e genera l’XML per lo SDI. Regole: [guida AdE v1.9](Guida_compilazione-FE-Esterometro-V_1.9_2024-03-05.pdf), pagine 11-17.

| Che cosa hai acquistato | Documento | Data del documento |
|---|---|---|
| Servizi (SaaS, domini, commissioni…) | **TD17** | UE: ricezione; altri: effettuazione |
| Merce spedita da un altro Paese UE | **TD18** | ricezione |
| Merce già in Italia, o da San Marino | **TD19** | UE e San Marino: ricezione; altri: effettuazione |
| Merce importata da fuori UE | nessuno: bolletta doganale | – |

Conta da dove parte la merce, non dove ha sede chi incassa (es. Alibaba “Luxembourg”). Il tipo scelto viene riproposto per lo stesso fornitore.

1. **Impostazioni** (una volta): dati azienda, codice destinatario, formati di numerazione (uno per tipo, tutti diversi).
2. **Importa fattura (PDF)**: fino a 20 file insieme. Il testo è letto in locale; **Leggi con AI** invia il documento ad Anthropic solo dopo la tua conferma. I doppioni (stesso file, o stesso fornitore, numero e data) vengono segnalati e rifiutati.
3. **Controlla e salva** indicando che cosa hai acquistato, poi **Genera XML** e scarica il file.
4. Portale Fatture e Corrispettivi → **Trasmissione** (non “Generazione → Importa”, che scambia fornitore e cliente e dà errore).
5. Con la ricevuta, compila **Esito SDI**. Un documento inviato o consegnato non si può più rigenerare.

- **Note di credito** del fornitore: spunta la casella nel modulo. Stesso tipo di documento, importi negativi (il segno viene cambiato da solo).
- Se correggi il tipo dopo aver generato l’XML, il documento prende un numero della serie giusta e il vecchio numero resta libero: fallo solo se non l’hai già trasmesso.
- Numero e data della fattura originale vanno nel blocco `DatiFattureCollegate`.
- Se rigeneri, il numero resta uguale e cambia solo il progressivo d’invio: lo SDI scarta due file con lo stesso nome.
- L’**anno di lavoro** in alto non filtra questa sezione, che ha i propri filtri.

### 17.4 Fatture ricevute (PEC)

Menu **Contabilità → Fatture ricevute (PEC)**. Premi **Aggiorna dalla PEC**: l'hub legge i messaggi del Sistema di Interscambio e salva una copia delle fatture in `data/fatture_pec/`. La casella è aperta in sola lettura: niente viene segnato come letto, spostato o cancellato.

- Vengono letti solo i messaggi **ricevuti dal 1° gennaio 2026**. Una fattura datata dicembre 2025 ma arrivata a gennaio 2026 compare.
- Ogni aggiornamento dura al massimo circa un minuto; se restano messaggi, premi di nuovo.
- **Dai fornitori**: gli acquisti. **I miei TD16-TD29**: i documenti che hai emesso tu e che lo SDI ti riconsegna. **Non intestate a noi**: cliente diverso dalla P.IVA nelle impostazioni delle fatture estere.
- Le note di credito hanno importo negativo e sono sottratte dai totali.
- **I tuoi TD17/18/19 tornati dallo SDI**: riconosciuti dal numero e dalla data della fattura estera collegata. **Segna come consegnati** aggiorna il registro; quelli trasmessi due volte o con totale diverso non vengono toccati e vanno controllati.
- Dalla scheda di una fattura scarichi XML, file firmato e allegati. La firma non viene riverificata dall'hub.

Configurazione nel file `.env`: `PEC_IMAP_HOST`, `PEC_IMAP_PORT`, `PEC_USER`, `PEC_PASSWORD`, `PEC_PASSWORD_SCADENZA` (AAAA-MM-GG). Con Aruba serve la **password per programmi di posta** (Sicurezza → Password per programmi di posta), che dura 6 mesi: l'avviso compare 21 giorni prima della data indicata. Prova del collegamento:

```powershell
.venv\Scripts\python.exe -m tiktok_shopify_reconcile.pec
```

### 17.5 Fatture ai clienti

Menu **Contabilità → Fatture ai clienti**. Solo clienti italiani (aziende e privati), IVA 22, 10, 5 e 4%. Non gestite: clienti esteri, Pubblica Amministrazione, operazioni esenti o non imponibili.

1. **Impostazioni e invio** (una volta): regime fiscale, REA, capitale, IBAN.
2. **Nuova fattura**, oppure **Fattura** sulla riga dell’ordine. Completa P.IVA o codice fiscale e codice destinatario o PEC.
3. **Genera XML**: qui viene assegnato il numero. La serie è unica per fatture e note di credito, e continua quella delle vecchie fatture PDF.
4. **Invia**: vedi sotto. In alternativa scarica l’XML e caricalo su Fatture e Corrispettivi → Trasmissione.
5. **Aggiorna esito**: consegnata, non recapitata (valida, ma il cliente va avvisato) o scartata (correggi e rimanda entro 5 giorni, stesso numero e data).

- Termine: 12 giorni dall’operazione. Oltre, l’hub avvisa ma non blocca.
- Una fattura inviata non si modifica: **Crea nota di credito**, totale o parziale.
- Se la rete cade durante l’invio, la fattura resta **Invio da verificare**: **Verifica invio** chiede a Openapi se è arrivata, così non parte due volte.
- Si può eliminare solo una bozza o l’ultimo numero mai trasmesso.
- Il **registro corrispettivi** include ancora gli ordini fatturati, segnati «Si» nella colonna Fattura: come trattarli va concordato con il commercialista.
- La **conservazione a norma** (10 anni) non è fatta dall’hub.

**Openapi**, nel file `.env` (poi riavviare l’hub):

- `OPENAPI_SDI_TOKEN`: token creato su openapi.com. Quelli di prova e reale sono diversi.
- `OPENAPI_SDI_AMBIENTE`: `prova` (predefinito: il file viene controllato ma non arriva allo SDI) oppure `reale`.

Poi **Impostazioni e invio → Prova il collegamento** e, la prima volta, **Abilita la P.IVA all’invio**.

---

## 18. Spedizioni GLS

Menu **Spedizioni**. Flusso:

**prepara → valida → crea su GLS → invia tracking a Shopify → chiudi giornata**.

Le spedizioni create a mano sul portale GLS («Nuova spedizione») sono un sistema separato: non passano da Hub e non compaiono nel monitor.

### 18.1 Creare un’etichetta

1. Dalla lista **Da spedire**, apri l’ordine (oppure dalla scheda ordine: **Crea / modifica etichetta**).
2. Controlla destinatario, indirizzo, peso, colli.
3. **Salva e valida**.
4. **Anteprima e invio GLS (MU162)**.
5. Scarica il PDF etichetta.
6. **Invia tracking a Shopify** (scheda **Da inviare** se non è partito da solo).

Per più ordini già validati: **Crea etichette (validate)** e conferma.

Stati tipici: `bozza` → `validata` → `stampata`.

### 18.2 Fine giornata

Le spedizioni create da Hub restano **in attesa di chiusura** finché non lanci **Chiudi giornata GLS**. Senza chiusura, GLS non le prende in carico in modo definitivo.

### 18.3 Monitor GLS

**Monitor GLS** → **Sincronizza GLS**.

- Consegna attesa: 2–3 giorni, oppure i giorni delle località disagiate (si carica il PDF GLS).
- **Nascondi** una riga se hai accorpato più ordini in un solo collo: resta su GLS ma esce dal monitor.
- Filtri per ritardi, giacenze, alert.

Spedizioni extra-UE: servono telefono destinatario e dati doganali (vedi `.env`: incoterm, valore, contenuto).

---

## 19. Attività

Menu **Attività**: kanban **Nuovo / In corso / Terminato**.

1. Crea un’attività (titolo, priorità, scadenza).
2. Aprilа per descrizione, note, allegati, reminder.
3. **Inizia lavoro** → **Segna terminata**.

Se SMTP è configurato: **Invia riepilogo email** (ritardi e reminder del giorno). In alternativa, da CLI:

```powershell
tiktok-shopify-import activities-digest --dry-run
tiktok-shopify-import activities-digest
```

---

## 20. Comandi da terminale

Attiva prima l’ambiente:

```powershell
cd C:\Users\User\projects\nixxis-hub
.\.venv\Scripts\activate
```

Il database predefinito è `data\reconcile.db`. Quasi tutti i comandi accettano `--db`.

### Import e consultazione

```powershell
tiktok-shopify-import import --shopify C:\path\ordini.csv --tiktok C:\path\income.xlsx
tiktok-shopify-import import --shopify C:\path\VC.csv --shopify C:\path\VS.csv
tiktok-shopify-import list-sheets --tiktok C:\path\income.xlsx
tiktok-shopify-import report
tiktok-shopify-import import-bank --pdf C:\path\estratto.pdf --period 2025-12
tiktok-shopify-import import-klarna --csv C:\path\settlements.csv
```

### Riconciliazione

```powershell
tiktok-shopify-import match-bank
tiktok-shopify-import match-paypal
tiktok-shopify-import match-klarna
```

### Shopify e PayPal

```powershell
tiktok-shopify-import shopify-probe
tiktok-shopify-import shopify-bonifica --since 2026-01-01 --store VC
tiktok-shopify-import shopify-sync-payments --since 2026-01-01 --store VC
tiktok-shopify-import paypal-probe
tiktok-shopify-import paypal-sync-statement --since 2026-01-01
tiktok-shopify-import paypal-sync-statement --years 3
```

### Ricevute

```powershell
tiktok-shopify-import receipt --shopify-order-id 7042070217040
tiktok-shopify-import receipt-archive-import --dir "C:\path\FAT 2025" --year 2025
tiktok-shopify-import audit-receipts-vs-orders --year 2025
```

### Operazioni delicate

Usale solo se sai cosa stai facendo. Fai prima una copia di `data\reconcile.db`.

```powershell
tiktok-shopify-import clear-tiktok-payments --yes
tiktok-shopify-import import --tiktok C:\path\income.xlsx --replace-tiktok-payments
tiktok-shopify-import reclassify-bank
tiktok-shopify-import clear-shopify --yes
tiktok-shopify-import purge-regiva-year --year 2026 --dry-run
```

`clear-shopify` svuota ordini e righe Shopify. `purge-regiva-year` cancella PDF e record ricevute.

Per unire gli export VC e VS in un unico CSV etichettato:

```powershell
tiktok-shopify-import label-shopify-exports --vc C:\path\VC.csv --vs C:\path\VS.csv --out C:\path\ordini_unificati.csv
```

### Trasferimento dal vecchio generatore TD17

Già eseguito il 27/12/2026. Il comando copia i dati, li riconfronta e non sovrascrive mai dati esistenti; `--solo-verifica` fa solo il confronto.

```powershell
python -m tiktok_shopify_reconcile.td17.trasferisci C:\Users\User\projects\generatore-td17\data --solo-verifica
```

---

## 21. Backup

Il patrimonio dati è:

- `data/reconcile.db`
- `data/ricevute/`
- `data/td17/` (PDF delle fatture estere e importazioni in corso)
- eventuali allegati di Note PN e Attività sotto `data/`

Copia queste cartelle prima di purge, clear, o reimport massivi. Per chiudere un anno, conserva anche gli export originali (CSV, XLSX, PDF).

---

## 22. Problemi frequenti

| Problema | Cosa fare |
|----------|-----------|
| La pagina non si apre | Controlla che `nixxis-hub-web` sia in esecuzione; apri `http://127.0.0.1:8765` |
| Porta già in uso | Chiudi l’altra istanza, oppure imposta `TSR_PORT` |
| Dopo un aggiornamento vedi la vecchia pagina | `Ctrl+F5`; se serve, riavvia il server |
| Sync Shopify/PayPal fallisce | Controlla `.env`, riavvia il server, prova `shopify-probe` / `paypal-probe` |
| PayPal 403 | Abilita Transaction Search sull’app REST, poi `paypal-probe --refresh-token` |
| Pagamenti TikTok tutti saltati | Su **Carica** spunta **Svuota e reimporta tiktok_payments**, oppure CLI `--replace-tiktok-payments` |
| Match banca a zero | Verifica di aver importato banca + pagamenti TikTok/payout; controlla che le date coincidano; rilancia **Riconcilia banca** |
| Bonifico rosso | Nessun ordine candidato: cerca l’ordine a mano, collega o crea una Nota PN |
| Klarna senza `#NNNN` | Vai su **Kl. ord.**, conferma/rifiuta/scrivi l’ordine, poi ricalcola |
| Etichetta GLS non parte | Compila le 4 credenziali MU162 in `.env` e riavvia; lo stato deve essere **validata** |
| Tracking non arriva su Shopify | Servono gli scope di scrittura fulfillment; usa **Invia tracking a Shopify** |
| Date carta sbagliate | Ricarica il CSV, non l’Excel |
| Ordini di un altro anno “spariti” | Controlla l’anno di lavoro in alto a destra |

---

## 23. Documenti collegati

| File | Contenuto |
|------|-----------|
| [README.md](../README.md) | Setup rapido e comandi base |
| [ARCHITETTURA.md](ARCHITETTURA.md) | Moduli, database, flussi tecnici |
| [PAYPAL.md](PAYPAL.md) | Dettaglio API e match PayPal |
| [KLARNA.md](KLARNA.md) | Settlement e conferma ordini |
| [SHOPIFY_ENRICHMENT.md](SHOPIFY_ENRICHMENT.md) | Anagrafica ordini e sync API |
| [GLS_MU162.md](GLS_MU162.md) | Webservice GLS e chiusura giornata |

---

*Manuale allineato all’interfaccia Nixxis Hub. Se aggiungi una pagina o un flusso, aggiorna questo file.*
