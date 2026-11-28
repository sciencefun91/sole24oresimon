#!/usr/bin/env python3
"""Scarica il PDF del Sole 24 Ore dal tuo abbonamento (uso personale).

Uso:
    python sole24.py                 # ultima edizione "SOLE"
    python sole24.py --date 2026-11-26
    python sole24.py --show          # mostra il browser (utile al primo avvio)
    python sole24.py --probe         # salva il log di rete per debug
    python sole24.py --logout        # chiude solo la sessione e esce

Credenziali: variabili d'ambiente S24_USER / S24_PASS, altrimenti le chiede
a terminale. Non vengono salvate ne' scritte nei log.

Il sito consente UNA sola "sessione di sfoglio" per abbonato. Se una sessione
resta aperta (questo script interrotto, un'altra scheda, il telefono) il
sito risponde "Sessione di sfoglio non consentita". Per evitarlo lo script:
  * chiude sempre il lettore e fa logout alla fine, anche in caso di errore
    o Ctrl+C (try/finally);
  * se all'avvio trova la sessione bloccata, fa logout, pulisce i cookie,
    aspetta e riprova (--retries volte).
"""
import argparse
import datetime as dt
import getpass
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin

from playwright.sync_api import Error as PWError
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

BASE = "https://www.quotidiano.ilsole24ore.com/"
HERE = Path(__file__).resolve().parent
PROFILE = HERE / ".profile"
LOGFILE = HERE / "sole24.log"

# Testi del popup "ACCESSO AI CONTENUTI" quando le credenziali sono in uso altrove.
BLOCK_PATTERNS = re.compile(
    r"sessione di sfoglio non consentita|credenziali risultano gi[aà] in uso",
    re.I,
)
LOGOUT_HINT = re.compile(r"logout|logoff|esci|disconnetti", re.I)

log = logging.getLogger("sole24")


class SessionBlocked(Exception):
    """Il sito rifiuta una nuova sessione di sfoglio: ce n'e' gia' una aperta."""


def setup_logging(verbose: bool) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    log.setLevel(logging.DEBUG)
    out = logging.StreamHandler(sys.stdout)
    out.setLevel(logging.DEBUG if verbose else logging.INFO)
    out.setFormatter(fmt)
    f = logging.FileHandler(LOGFILE, encoding="utf-8")
    f.setLevel(logging.DEBUG)
    f.setFormatter(fmt)
    log.addHandler(out)
    log.addHandler(f)


def mask(user: str) -> str:
    """Per i log: mai l'username completo."""
    if "@" in user:
        name, dom = user.split("@", 1)
        return f"{name[:2]}***@{dom}"
    return f"{user[:2]}***"


def is_logged(page) -> bool:
    # Nella pagina anonima il link "Accedi" ha classe not-logged.
    return page.locator("#loginpopup.not-logged").count() == 0


def is_blocked(page) -> bool:
    """Riconosce il popup 'Sessione di sfoglio non consentita'."""
    try:
        if "errorcode=" in page.url:
            log.debug("URL con errorcode: %s", page.url)
            text = page.inner_text("body", timeout=3000)
            # errorcode senza il testo puo' anche voler dire "non loggato":
            # lo trattiamo come blocco solo se il messaggio c'e'.
            return bool(BLOCK_PATTERNS.search(text))
        return bool(BLOCK_PATTERNS.search(page.inner_text("body", timeout=3000)))
    except (PWTimeout, PWError):
        return False


def any_page_blocked(ctx) -> bool:
    return any(is_blocked(p) for p in ctx.pages if not p.is_closed())


def dismiss_cookies(page) -> None:
    """Il banner OneTrust intercetta i click: lo chiude se presente."""
    btn = page.locator("#onetrust-accept-btn-handler")
    try:
        btn.wait_for(state="visible", timeout=5000)
        btn.click()
        page.locator("#onetrust-consent-sdk .onetrust-pc-dark-filter").wait_for(
            state="hidden", timeout=5000
        )
    except PWTimeout:
        pass


def login(page, user: str, pwd: str) -> None:
    log.info("Apro %s", BASE)
    page.goto(BASE, wait_until="domcontentloaded")
    dismiss_cookies(page)
    if is_logged(page):
        log.info("Gia' loggato (cookie del profilo).")
        return
    log.info("Login come %s", mask(user))
    page.click("#loginpopup")
    page.wait_for_selector("input[name=txtUsername]", timeout=15000)
    page.fill("input[name=txtUsername]", user)
    page.fill("input[name=txtPassword]", pwd)
    page.click("#loginform2 button.btn")
    page.wait_for_load_state("domcontentloaded")
    page.goto(BASE, wait_until="domcontentloaded")
    if is_blocked(page):
        raise SessionBlocked("bloccato subito dopo il login")
    if not is_logged(page):
        raise SystemExit("Login non riuscito: controlla username/password.")
    log.info("Login riuscito.")


def close_reader_pages(ctx, keep) -> None:
    """Chiude le schede del lettore facendo girare i loro handler di uscita
    (beforeunload/pagehide), cosi' il sito puo' rilasciare la sessione."""
    for p in list(ctx.pages):
        if p is keep or p.is_closed():
            continue
        log.info("Chiudo scheda lettore: %s", p.url.split("?")[0])
        try:
            p.goto("about:blank", timeout=10000)
        except (PWTimeout, PWError):
            pass
        try:
            p.close(run_before_unload=True)
        except PWError:
            pass
    # Se il lettore era nella scheda principale, la riportiamo alla home.
    if keep and not keep.is_closed() and "sfoglio" in keep.url:
        try:
            keep.goto("about:blank", timeout=10000)
        except (PWTimeout, PWError):
            pass


def logout(ctx, page) -> bool:
    """Logout best-effort: cerca il link di uscita nella pagina e lo segue.
    In ogni caso cancella i cookie locali. Ritorna True se il sito conferma."""
    ok = False
    try:
        if page.is_closed():
            page = ctx.new_page()
        page.goto(BASE, wait_until="domcontentloaded", timeout=30000)
        dismiss_cookies(page)
        if not is_logged(page):
            log.info("Logout: risultavo gia' disconnesso.")
            ok = True
        else:
            # Il menu utente (icona con le iniziali) contiene il link di uscita.
            links = page.eval_on_selector_all(
                "a[href], button",
                """els => els.map(e => ({href: e.getAttribute('href') || '',
                                         text: (e.innerText || e.title || '').trim()}))""",
            )
            cands = [
                l for l in links
                if LOGOUT_HINT.search(l["href"]) or LOGOUT_HINT.fullmatch(l["text"] or "-")
            ]
            log.debug("Link di logout trovati: %s", cands)
            for c in cands:
                href = c["href"]
                try:
                    if href and not href.startswith("javascript"):
                        page.goto(urljoin(page.url, href), wait_until="domcontentloaded",
                                  timeout=20000)
                    else:
                        page.get_by_text(c["text"], exact=True).first.click(
                            force=True, timeout=5000
                        )
                        page.wait_for_load_state("domcontentloaded")
                    page.goto(BASE, wait_until="domcontentloaded", timeout=30000)
                    if not is_logged(page):
                        ok = True
                        log.info("Logout eseguito sul sito.")
                        break
                except (PWTimeout, PWError) as e:
                    log.debug("Tentativo logout fallito (%s): %s", c, e)
            if not ok:
                log.warning(
                    "Non ho trovato un logout funzionante sul sito; cancello "
                    "comunque i cookie locali. (Dettagli in %s)", LOGFILE.name
                )
    except (PWTimeout, PWError) as e:
        log.warning("Logout non completato: %s", e)
    finally:
        try:
            ctx.clear_cookies()
            log.info("Cookie locali cancellati.")
        except PWError:
            pass
    return ok


def pick_issue(page, date: str | None, edition: str) -> str:
    issues = page.eval_on_selector_all(
        f"img[data-edizione='{edition}'][data-issue]",
        "els => els.map(e => e.dataset.issue)",
    )
    if not issues:
        raise SystemExit(f"Nessuna edizione '{edition}' trovata nella pagina.")
    if date is None:
        return max(issues)
    want = date.replace("-", "")
    if want not in issues:
        raise SystemExit(f"Edizione {date} non disponibile. Disponibili: {sorted(set(issues))}")
    return want


def download(ctx, page, args, user, pwd, out: Path, seen: list, pdfs: list) -> Path:
    login(page, user, pwd)
    issue = pick_issue(page, args.date, args.edition)
    name = out / f"sole24ore_{issue}_{args.edition}.pdf"
    log.info("Edizione scelta: %s %s", issue, args.edition)

    # Apre il lettore cliccando "Sfoglia" sull'edizione scelta.
    target = page.locator(f"span[data-issue='{issue}'][data-edizione='{args.edition}']").first
    try:
        with page.expect_download(timeout=8000) as dl:
            target.click()
        dl.value.save_as(name)
        log.info("Scaricato: %s", name)
        return name
    except PWTimeout:
        log.debug("Nessun download diretto: guardo le risposte di rete.")

    page.wait_for_timeout(8000)
    if any_page_blocked(ctx):
        raise SessionBlocked("il lettore ha rifiutato la sessione")

    for r in pdfs:
        try:
            body = r.body()
        except PWError:
            continue
        if body[:4] == b"%PDF":
            name.write_bytes(body)
            log.info("Scaricato: %s (%d KB)", name, len(body) // 1024)
            return name

    Path("probe.json").write_text(json.dumps(seen, indent=1))
    raise SystemExit(
        "PDF non trovato automaticamente. Ho salvato probe.json con le "
        "richieste di rete del lettore: mandamelo (senza cookie/password) "
        "e completo il passaggio mancante."
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="AAAA-MM-GG (default: ultima disponibile)")
    ap.add_argument("--edition", default="SOLE", help="SOLE, ULTIMAPAGINA, DOMENICA, ...")
    ap.add_argument("--out", default="downloads", help="cartella di destinazione")
    ap.add_argument("--show", action="store_true", help="mostra il browser")
    ap.add_argument("--probe", action="store_true", help="salva probe.json con le richieste di rete")
    ap.add_argument("--logout", action="store_true", help="chiude la sessione sul sito ed esce")
    ap.add_argument("--retries", type=int, default=3,
                    help="tentativi se la sessione risulta gia' in uso (default 3)")
    ap.add_argument("--wait", type=int, default=90,
                    help="secondi di attesa tra un tentativo e l'altro (default 90)")
    ap.add_argument("-v", "--verbose", action="store_true", help="log dettagliato a schermo")
    args = ap.parse_args()
    if args.date:
        dt.date.fromisoformat(args.date)  # valida il formato
    setup_logging(args.verbose)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    seen, pdfs = [], []

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE), headless=not args.show, accept_downloads=True
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def on_response(r):
            ct = r.headers.get("content-type", "")
            seen.append({"url": r.url, "status": r.status, "type": ct})
            if "pdf" in ct.lower() or r.url.lower().split("?")[0].endswith(".pdf"):
                pdfs.append(r)

        ctx.on("response", on_response)

        try:
            if args.logout:
                logout(ctx, page)
                return

            user = os.environ.get("S24_USER") or input("Username o email: ")
            pwd = os.environ.get("S24_PASS") or getpass.getpass("Password: ")

            for attempt in range(1, args.retries + 1):
                try:
                    log.info("Tentativo %d/%d", attempt, args.retries)
                    download(ctx, page, args, user, pwd, out, seen, pdfs)
                    return
                except SessionBlocked as e:
                    log.warning(
                        "Sessione di sfoglio gia' in uso altrove (%s). Chiudo la "
                        "sessione di questo script e riprovo.", e
                    )
                    close_reader_pages(ctx, page)
                    logout(ctx, page)
                    if attempt < args.retries:
                        wait = args.wait * attempt
                        log.info("Attendo %d s prima di riprovare...", wait)
                        time.sleep(wait)
                    pdfs.clear()
            raise SystemExit(
                "La sessione risulta ancora in uso da un altro dispositivo "
                "(telefono, altro PC o scheda del browser aperta su "
                "quotidiano.ilsole24ore.com). Chiudi il lettore li' o fai "
                "logout, poi rilancia. Se non sai dove e' aperta, il Servizio "
                "Clienti (02.30.300.600) puo' chiuderla."
            )
        finally:
            # Sempre: chiude il lettore e la sessione sul sito, anche su errore/Ctrl+C.
            log.info("Chiusura: rilascio la sessione di sfoglio.")
            try:
                close_reader_pages(ctx, page)
                if not args.logout:
                    logout(ctx, page)
            except Exception as e:  # noqa: BLE001 - la chiusura non deve mai fallire
                log.warning("Errore in chiusura (ignorato): %s", e)
            try:
                ctx.close()
            except PWError:
                pass
            log.info("Browser chiuso.")


if __name__ == "__main__":
    main()
