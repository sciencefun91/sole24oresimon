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

## Android

Playwright non gira nativamente su Android. Opzioni: Termux + proot-distro
(Debian) con gli stessi comandi, oppure usare lo script su un PC/Raspberry e
sincronizzare la cartella `downloads/`.

## Stato

Login e scelta edizione sono verificati sulla pagina pubblica. Il passaggio
"lettore -> PDF" richiede un account: se non trova il PDF, scrive `probe.json`.
