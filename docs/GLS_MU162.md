# GLS Italia — documentazione webservice (MU162 + kit)

Sintesi della documentazione in `Downloads` / `Downloads/Webservice_` e confronto con il progetto (`gls_api.py` = **ShipIT**, `shipping_print.py` = **Web Labeling**).

## File principali

| File | Versione | Ruolo |
|------|----------|--------|
| **Manuale_MU162.pdf** | **v30** (53 pag.) | Label Service — riferimento **attuale** (AddOrderS2S, parcel export, …) |
| **Webservice_/MU162_Label Service_v26.pdf** | v26 (56 pag.) | Stessa famiglia MU162, **più vecchio**; utile solo per confronto |
| **MU162bis_Label Service - Data Mapping_v1 (1).xlsx** | — | Mapping tag XML per AddParcel / CloseWorkDay / CWDBSN |
| **Webservice_/MU163_Check Address_v5.pdf** | v5 | Validazione indirizzo prima della spedizione |
| **Webservice_/MU40 - Track & Trace_ver.9.pdf** | v9 | Tracking (link sito + XML) |
| **Webservice_/MU302_Ritiri XML_v3.pdf** | v3 | Ritiri a domicilio (POST XML dedicati) |
| **Webservice_/MU276_Svincolo Giacenze XML_v2.pdf** | v2 | Svincolo giacenze (POST XML dedicato) |

Usa **Manuale_MU162 v30** + **excel mapping** per implementare le spedizioni; gli altri PDF sono servizi **satellite** sullo stesso contratto GLS.

---

## Due (tre) integrazioni GLS diverse

```
┌─────────────────────┐     ┌──────────────────────────────┐     ┌─────────────────────┐
│ Web Labeling        │     │ MU162 Label Service (SOAP)   │     │ ShipIT API v1       │
│ weblabeling.gls…    │     │ labelservice.gls-italy.com    │     │ api.gls-group.net   │
│ Playwright (già)    │     │ ← documentazione appena      │     │ gls_api.py (già)    │
│ GLS_USER/PASSWORD   │     │   ricevuta                   │     │ OAuth2 + CONTACT_ID │
└─────────────────────┘     └──────────────────────────────┘     └─────────────────────┘
```

Per **spedire dall’Italia con contratto GLS Italia**, il percorso naturale della documentazione MU162 è il **webservice SOAP**, non ShipIT da solo.

ShipIT resta utile per:
- sandbox internazionale (`GLS_API_*` in `.env`)
- ristampa etichette **parcel export** (il manuale MU162 dice esplicitamente che `GetPdf` / `GetPdfBySped` per export chiamano **Re Label** su ShipIT)

---

## Endpoint MU162 (Italia)

| Risorsa | URL |
|---------|-----|
| **Web Service** | `https://labelservice.gls-italy.com/ilswebservice.asmx` |
| **WSDL** | `https://labelservice.gls-italy.com/ilswebservice.asmx?WSDL` |
| **Check indirizzo** (opzionale) | `https://checkaddress.gls-italy.com/wscheckaddress.asmx` |

Autenticazione: **per ogni chiamata** nei tag XML (non OAuth2):

- `<SedeGls>` — 2 caratteri (es. `FS`, come `GLS_SEDE` nel `.env`)
- `<CodiceClienteGls>` — 6 cifre
- `<PasswordClienteGls>` — fino a 10 caratteri
- `<CodiceContrattoGls>` — 4 cifre (per ogni `<Parcel>`)

Queste credenziali sono le stesse famiglia del **Web Labeling** (`GLS_USER` / `GLS_PASSWORD`), **diverse** da `GLS_API_CLIENT_ID` / `GLS_API_CONTACT_ID` ShipIT.

---

## Flusso operativo consigliato (spedizioni standard IT)

```mermaid
sequenceDiagram
  participant Hub as Shopify Hub
  participant LS as Label Service MU162
  participant GLS as Rete GLS

  Hub->>LS: AddParcel (XML Info/Parcel)
  LS-->>Hub: Infolabel (numero spedizione, ContatoreProgressivo, PDF opz.)
  Note over Hub,LS: Stato: Aperto / In attesa di chiusura
  Hub->>LS: CloseWorkDay (stessi destinatari)
  LS-->>Hub: Chiusura + DistintaPDF (opz.)
  LS->>GLS: Trasferimento spedizioni
  Hub->>LS: GetPdfBySped (alternativa ristampa etichetta)
  LS-->>Hub: PDF base64
```

### 1. `AddParcel`

- Input: **stringa XML** radice `<Info>` con credenziali + uno o più `<Parcel>`.
- **Un collo = un tag `<Parcel>`** (in AddParcel `<Colli>` è sempre trattato come 1; il multicollo = N chiamate Parcel).
- Risposta: `<Infolabel>` con numero spedizione GLS (se instradata) o etichetta **GLS CHECK** se indirizzo non in stradario.
- Opzionale `<AddParcelResult>S</AddParcelResult>` dopo password → dettaglio esito.
- Opzionale `<GeneraPdf>` nel Parcel → PDF già in risposta (valori documentati nel manuale, es. `3` negli esempi).

### 2. `CloseWorkDay` (obbligatorio per “mandare” a GLS)

- **Stesso destinatario/indirizzo** di AddParcel, altrimenti la spedizione resta solo “aperta”.
- Consolida: stato **CHIUSO** vs **IN ATTESA DI CHIUSURA**.
- Opzionale `<CloseWorkDayResult>S</CloseWorkDayResult>` → esito per spedizione + **DistintaPDF** base64.
- Alternativa puntuale: `CloseWorkDayByShipmentNumber` (un numero spedizione).

### 3. Etichetta PDF

| Metodo | Quando usarlo |
|--------|----------------|
| PDF in risposta AddParcel | `<GeneraPdf>` valorizzato |
| `GetPdf` | Serve `ContatoreProgressivo` da AddParcel |
| **`GetPdfBySped`** | Più pratico: `NumeroSpedizione` + `CodiceContratto` + `Bda` (ultimi ~2 mesi) |

---

## Excel “Data Mapping” — come leggerlo

Fogli:

1. **Tag description** — dizionario tag (`<RagioneSociale>`, `<PesoReale>`, …) con tipo e lunghezza.
2. **National / CEE / ExtraCEE Shipment** — per ogni tag: obbligatorietà e comportamento su AddParcel (prima/altre chiamate), CloseWorkDay, CloseWorkDayByShipmentNumber.

Tag **obbligatori** tipici (spedizione nazionale, AddParcel prima chiamata, tag “set”):

| Tag XML | Campo Hub (`shipping`) |
|---------|-------------------------|
| `<SedeGls>` | `GLS_SEDE` |
| `<CodiceClienteGls>` / `<PasswordClienteGls>` | credenziali contratto |
| `<CodiceContrattoGls>` | da configurare (manca in `.env` oggi) |
| `<RagioneSociale>` | `recipient_name` |
| `<Indirizzo>` | `address` |
| `<Localita>` | `city` |
| `<Zipcode>` | `zip` |
| `<Provincia>` | `province` (IT) o codice stato (estero) |
| `<Bda>` | `bda_ddt` (riferimento DDT / ordine) |
| `<PesoReale>` | `peso_reale_kg` — **formato italiano con virgola** (`10,1`) |
| `<Colli>` | `colli` (in AddParcel sempre 1 per chiamata) |
| `<TipoPorto>` | `F` Franco (default ecommerce) |
| `<TipoSpedizione>` | `N` nazionale; `P` Parcel Europa/extra-CEE (Hub imposta `P` per UE e extra-UE) |
| `<Provincia>` (Parcel) | Codice stato ISO2 (es. `CH`, `DE`) al posto della provincia IT |
| `<Incoterm>` | Obbligatorio extra-CEE (`10`/`20`/`30`/`40`); opzionale CEE. Hub default `20` via `GLS_INCOTERM` |
| `<NoteIncoterm>` | Etichetta commerciale (es. `DAP`); opzionale, vedi tabella sotto |
| `<ValoreDichiarato>` | Obbligatorio extra-CEE (valore merce, formato `12,50`) |

### Incoterm Parcel (Web Labeling «ICT» ↔ MU162 `<Incoterm>`)

| Codice | Etichetta ICT | Chi paga cosa a destino |
|--------|---------------|-------------------------|
| **10** | DDP | Mittente: operazioni doganali, IVA e dazi |
| **20** | DAP | Destinatario: operazioni doganali, IVA e dazi *(default Hub, es. Svizzera)* |
| **30** | DAP/DDP | Mittente: operazioni doganali e dazi · Destinatario: IVA *(non verso GB)* |
| **40** | DAP/DDP | Mittente: operazioni doganali · Destinatario: dazi e IVA |

Configurazione Hub (`.env`): `GLS_INCOTERM=20`, `GLS_NOTE_INCOTERM=DAP`. Per altri codici cambiare `GLS_INCOTERM` e, se serve, `GLS_NOTE_INCOTERM` (`DAP`, `DDP` o `DAP/DDP`).

Utili ma spesso opzionali: `<Email>`, `<Cellulare1>`, `<NoteSpedizione>`, `<RiferimentoCliente>`, contrassegno, Shop/FD/AFMI (paragrafi dedicati nel PDF).

---

## Metodi extra (solo se servono)

- **ListSped** / **ListSpedPeriod** / **ListSpedByStato** — controllo spedizioni e stato CHIUSO vs IN ATTESA DI CHIUSURA.
  - Parametro **Stato** su `ListSpedByStato`: `0` = solo **in attesa di chiusura**, `1` = solo **chiuse** (doc su `weblabeling.gls-italy.com/IlsWebService.asmx`).
  - Le spedizioni create con **AddParcel** (Hub/MU162) compaiono su **Web Labeling** in **Gestione spedizioni Integrated** — elenco di sola consultazione/chiusura, **non** è il form di creazione. Stato tipico: **IN ATTESA DI CHIUSURA** finché non si esegue `CloseWorkDay`.
  - Le spedizioni create a mano dal portale (**Nuova spedizione nazionale/internazionale**) sono un **sistema separato** da Hub/MU162: non compaiono in Integrated né nel monitor Hub e non sono integrabili via `ListSped`.
- **DeleteSped** — annullo prima della chiusura.
- **PickUpRequest** — ritiro a domicilio.
- **AddOrderS2S** / **DeleteOrderS2S** — Shop-to-shop (v29+).
- **RequestQuotation** / **GetQuotation** — preventivi (cap. 6).
- **MU163** Check Address — validazione indirizzo prima di spedire.

---

## Cosa fare nel progetto (raccomandazione)

| Opzione | Pro | Contro |
|---------|-----|--------|
| **A. Client MU162 SOAP** (`gls_labelservice.py`) | Allineato alla doc GLS Italia; stesse credenziali del portale; niente browser; PDF + tracking ufficiali | XML verboso; **serve `CloseWorkDay`** a fine giornata (o CWDBSN); implementazione SOAP |
| **B. ShipIT REST** (già `gls_api.py`) | JSON, OAuth2, etichetta in una chiamata | Credenziali **diverse**; va richiesto `CONTACT_ID` a GLS; flusso “internazionale” |
| **C. Web Labeling Playwright** (già presente) | Funziona senza integrare XML | Fragile, lento, dipende da UI |

**Per la tua attivazione MU162:** conviene **A** come backend principale per stampa/tracking, tenendo **C** come fallback finché il SOAP non è in produzione.

Passi concreti successivi:

1. Chiedere a GLS: **CodiceClienteGls**, **PasswordClienteGls**, **CodiceContrattoGls** (uno o più), ambiente test se esiste.
2. Aggiungere in `.env`: `GLS_CODICE_CLIENTE`, `GLS_CODICE_CONTRATTO` (oltre a `GLS_SEDE` / user / password).
3. Implementare: `build_add_parcel_xml(shipping_row)` → SOAP `AddParcel` → salvare `NumSpedizione`, `ContatoreProgressivo` in tabella `shipping`.
4. Job o pulsante **Chiudi giornata** → `CloseWorkDay` con lista parcel del giorno.
5. Ristampa etichetta → `GetPdfBySped`.

---

## Panoramica servizi GLS Italia (dal kit `Webservice_`)

Non è un solo API: sono **4 famiglie** di integrazione con credenziali simili ma endpoint diversi.

```
                    ┌─────────────────────────────────────┐
                    │  Credenziali sede (SedeGls + cliente) │
                    └─────────────────────────────────────┘
         │                    │                    │              │
         ▼                    ▼                    ▼              ▼
  Label Service          Check Address         Track & Trace    PHP XML apps
  (SOAP asmx)            (SOAP asmx)           (GET infoweb)    (POST)
  MU162                  MU163                 MU40             MU302 / MU276
  AddParcel…             CheckAddress…         get_xml_track    addpickup…
```

### MU163 — Check Address (MU163 v5)

| | |
|--|--|
| **URL** | `https://checkaddress.gls-italy.com/wscheckaddress.asmx` |
| **WSDL / test** | `…?op=CheckAddress`, `CheckAddressParcel`, `CheckDepotPickUp` |
| **Scopo** | Verificare instradamento **nazionale** o **parcel** prima di `AddParcel` (evita etichette GLS CHECK) |

Metodi:

| Metodo | Input principale | Output utile |
|--------|------------------|--------------|
| **CheckAddress** | `SiglaProvincia`, `Cap`, `Localita`, `Indirizzo` | `Esito`, `Sede`, `Zona`, ZTL, Express12, … |
| **CheckAddressParcel** | `SiglaNazione`, `Zipcode` | Instradamento internazionale |
| **CheckDepotPickUp** | (ritiri / deposito) | Pick-up point |

Credenziali: `SedeGls`, `CodiceClienteGls`, `PasswordClienteGls` (come Label Service).

**Integrazione Hub:** opzionale in validazione modulo `shipping` (pulsante “Verifica indirizzo GLS”) prima di creare la spedizione.

---

### MU40 — Track & Trace (v9)

Due modalità:

**A) Redirect al sito GLS** (per link al cliente finale, senza login):

- Per **BDA**: `https://www.gls-italy.com/index.php?…&locpartenza=<sede>&numbda=<bda>&tiporicerca=numbda&codice=<contratto>&cl=1`
- Per **ID collo**: `…&numsped=<idcollo>&tiporicerca=numidc`
- Per **ritiro**: `https://www.gls-italy.com/track_trace_user.asp?numrit=<SedeNumeroRitiro>`

**B) XML per il vostro sito** (backend):

| Ricerca | URL (esempio) |
|---------|----------------|
| BDA | `https://infoweb.gls-italy.com/XML/get_xml_track.php?locpartenza=<sede>&bda=<bda>&CodCli=<contratto>` |
| N. spedizione | `…&NumSped=<numsped>&CodCli=<contratto>` oppure `&Cli=<codiceanagrafica>` |
| ID collo | `…&Numidc=<idcollo>&CodCli=…` |
| N. internazionale | `…&Numint=<numint>&CodCli=…` |
| Ritiro | `…&locpartenza=<sede>&numrit=<numrit>&CodCli=…` |

Parametri di ricerca: BDA, numero spedizione, ID collo, numero ritiro, BDA ritiro, numero internazionale, (XML anche **IDReso**).

TLS: il manuale richiede protocolli aggiornati (niente TLS 1.0/1.1).

**Integrazione Hub:** dopo `AddParcel`, salvare `NumSpedizione` / tracking in `shipping` → link T&T in dettaglio ordine o job di aggiornamento stato.

---

### MU302 — Ritiri XML (v3)

Servizio **separato** dal `PickUpRequest` dentro MU162: POST XML su PHP, non su `labelservice.asmx`.

| Operazione | URL |
|------------|-----|
| **Crea ritiri** | `POST https://www.gls-italy.com/PHPApps/addpickup.php` |
| **Annulla ritiri** | `POST https://www.gls-italy.com/PHPApps/deletepickup.php` |

XML radice `<Info>` con blocchi `<Ritiro>…</Ritiro>` (più ritiri per chiamata).

Credenziali (attenzione ai nomi tag):

| Tag | Note |
|-----|------|
| `SedeGls` | 2 caratteri |
| **`CodiceProfiloGls`** | 6 cifre — **profilo web**, non sempre uguale a `CodiceClienteGls` MU162 |
| `PasswordClienteGls` | |
| `CodiceContrattoGls` | contratto abilitato ai ritiri |

Obbligatori tipici: `NomeRichiedente`, `Colli`, `PesoReale`, `DataRitiro` (GG/MM/AAAA), fascia `Dalle1/Alle1` o `Dalle2/Alle2`, `TipoCollo`, indirizzo ritiro (`Clienteritiro` + CAP/località **tutti o nessuno**).

Risposta: `<RisultatiRitiri>` con `<RitiroCreato NumeroRitiro="YH9570000077">` o errori globali / per singolo ritiro.

**Integrazione Hub:** solo se fate ritiri merci dal magazzino; per ecommerce “spedizione outbound” di solito basta MU162.

---

### MU276 — Svincolo giacenze (v2)

Per pacchi **fermi in giacenza** (consegna fallita, ecc.): svincolo multiplo via XML.

| | |
|--|--|
| **URL** | `POST https://www.gls-italy.com/PHPApps/redelivery_parcel.php` |

Credenziali: `SedeProfiloGls`, `CodiceProfiloGls` (profilo con gestione giacenze), `PasswordClienteGls`.

Per ogni `<Redelivery>`:

| Tag | Note |
|-----|------|
| `NumeroSpedizione` | 11 caratteri (sede + numero) |
| `TipoSvincolo` | 1=riconsegna stesso indirizzo, 2=altro indirizzo, 3=reso mittente, 4=distruggi, 7=ritiro in sede, … |
| Campi indirizzo / contrassegno | Dipendono dal codice svincolo (vedi tabella MU276) |

Risposta: `<Risultati><Spedizione Numero="…"><Svincolo>OK</Svincolo>…`.

**Integrazione Hub:** back-office / notifiche “pacco in giacenza”; non serve per creare etichette.

---

### MU162 v26 vs v30

Il PDF nel kit è **v26** (ultima modifica citata: luglio 2024). Il **Manuale_MU162.pdf** in Downloads è **v30** (giugno 2025) con:

- `AddOrderS2S` / `DeleteOrderS2S` (Shop-to-shop)
- Parcel export / ShipIT Re-Label su GetPdf
- Aggiornamenti PickUpRequest / aggregazioni AddParcel

Per sviluppo usare **sempre v30**; v26 solo se GLS non ha ancora aggiornato il contratto.

---

## Priorità per Shopify Hub

| Priorità | Servizio | Perché |
|----------|----------|--------|
| 1 | **MU162** Label Service | Etichette + numeri spedizione + `CloseWorkDay` — core shipping |
| 2 | **MU163** Check Address | Meno errori instradamento; opzionale ma utile |
| 3 | **MU40** Track XML | Stato consegna su ordine / notifica cliente |
| 4 | **MU302** Ritiri | Solo se ritirate merce dal mittente |
| 5 | **MU276** Giacenze | Solo gestione eccezioni consegna |
| — | **ShipIT** (`gls_api.py`) | Parallelo / export / sandbox internazionale |

---

## Riferimenti nel repo

- ShipIT OpenAPI: `docs/gls-shipit-farm.yaml`
- Client ShipIT: `src/tiktok_shopify_reconcile/gls_api.py`
- **Client MU162 SOAP:** `src/tiktok_shopify_reconcile/gls_labelservice.py`
- Modulo spedizioni UI: `src/tiktok_shopify_reconcile/shipping.py` — `/shipping` → **Crea etichette** / **Chiudi giornata GLS**
- Env: `.env.example` (`GLS_SEDE`, `GLS_PASSWORD`, `GLS_CODICE_CLIENTE`, `GLS_CODICE_CONTRATTO`)
- Test XML: `tests/test_gls_labelservice.py`

---

## Cartella kit

PDF estratti in: `c:\Users\User\Downloads\Webservice_\` (stesso contenuto del file `Webservice_.rar`).
