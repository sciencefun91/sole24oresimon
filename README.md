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

Login e scelta edizione sono verificati sulla pagina pubblica. Il passaggio
"lettore -> PDF" richiede un account: se non trova il PDF, scrive `probe.json`.
