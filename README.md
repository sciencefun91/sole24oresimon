# sole24oresimon

Script personale per scaricare il PDF del Sole 24 Ore con il **proprio** abbonamento.

## Windows (consigliato)

```powershell
py -m pip install playwright
py -m playwright install chromium
py sole24.py --show          # primo avvio: vedi il browser
py sole24.py --date 2026-11-26
```

Credenziali: `S24_USER` / `S24_PASS` oppure le chiede a terminale. Non vengono
salvate; resta solo il cookie di sessione in `.profile/`.

## Cosa scarica

Lo script apre il numero, va su "Seleziona le pagine che desideri scaricare",
seleziona **tutte** le pagine, clicca "Salva pagine selezionate" e salva lo
zip del sito in `downloads/S24_SOLE_AAAAMMGG.zip` (un PDF per pagina). Poi
chiude il popup "Download completato con successo!" e fa logout.
Se lo zip c'è già non lo riscarica (`--force` per forzare).

## "Sessione di sfoglio non consentita"

Il sito permette **una sola sessione di sfoglio** per abbonato. Se ne resta
aperta una (script interrotto, scheda del browser sul PC, telefono), le altre
vengono rifiutate. Ora lo script:

- alla fine chiude sempre il lettore e fa logout, anche su errore o Ctrl+C;
- se trova la sessione occupata, fa logout, pulisce i cookie, aspetta
  (`--wait`, default 90 s, crescente) e riprova (`--retries`, default 3);
- scrive tutto in `sole24.log` (username mascherato, password mai).

Per chiudere a mano la sessione dello script: `py sole24.py --logout`.
Se è aperta su un altro dispositivo, va chiusa lì (logout o chiudere la scheda
del lettore).

## Android

Playwright non gira nativamente su Android. Opzioni: Termux + proot-distro
(Debian) con gli stessi comandi, oppure usare lo script su un PC/Raspberry e
sincronizzare la cartella `downloads/`.

## Stato

Login e scelta edizione sono verificati sulla pagina pubblica. I pulsanti del
lettore (Scarica, seleziona tutte, Salva pagine selezionate, Ok) sono cercati
per testo. Se uno non viene trovato, lo script salva `probe.json` e
`probe_page*.html` (nessuna password) per sistemare il selettore.
