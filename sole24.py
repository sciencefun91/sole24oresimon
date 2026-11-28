#!/usr/bin/env python3
"""Scarica il Sole 24 Ore (zip con i PDF di tutte le pagine) dal tuo abbonamento.

Flusso: apre il numero, "Seleziona le pagine che desideri scaricare",
seleziona TUTTE le pagine, "Salva pagine selezionate", salva
downloads/S24_SOLE_AAAAMMGG.zip, chiude il popup "Ok" e fa logout.
Se lo zip esiste gia' non lo riscarica (--force per forzare).

Uso:
    python sole24.py                 # ultima edizione "SOLE"
    python sole24.py --date 2026-11-26
    python sole24.py --show          # mostra il browser (utile al primo avvio)
    python sole24.py --probe         # salva il log di rete per debug
    python sole24.py --logout        # chiude solo la sessione e esce

Credenziali: Gestione credenziali di Windows (salvate una volta con
--save-credentials), poi variabili S24_USER / S24_PASS, altrimenti le chiede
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


KEYRING_SERVICE = "sole24oresimon"


def get_credentials():
    """Ordine: Gestione credenziali di Windows, variabili d'ambiente, terminale."""
    try:
        import keyring
        user = keyring.get_password(KEYRING_SERVICE, "__user__")
        pwd = keyring.get_password(KEYRING_SERVICE, user) if user else None
        if user and pwd:
            log.info("Credenziali lette da Gestione credenziali di Windows.")
            return user, pwd
    except Exception as e:  # noqa: BLE001 - keyring facoltativo
        log.debug("keyring non disponibile: %s", e)
    user = os.environ.get("S24_USER")
    pwd = os.environ.get("S24_PASS")
    if user and pwd:
        return user, pwd
    if not sys.stdin or not sys.stdin.isatty():
        raise SystemExit("Credenziali mancanti: lancia una volta  py sole24.py --save-credentials")
    return input("Username o email: "), getpass.getpass("Password: ")


def save_credentials() -> None:
    import keyring
    user = input("Username o email: ").strip()
    pwd = getpass.getpass("Password (non si vede mentre scrivi): ")
    keyring.set_password(KEYRING_SERVICE, "__user__", user)
    keyring.set_password(KEYRING_SERVICE, user, pwd)
    print("Salvate in Gestione credenziali di Windows (voce 'sole24oresimon').")


def notify(title: str, text: str) -> None:
    """Notifica Windows a fine lavoro (best effort, non blocca)."""
    if os.name != "nt":
        return
    import subprocess
    t = title.replace("'", "''")
    m = text.replace("'", "''")
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms;"
        "$n=New-Object System.Windows.Forms.NotifyIcon;"
        "$n.Icon=[System.Drawing.SystemIcons]::Information;$n.Visible=$true;"
        f"$n.ShowBalloonTip(15000,'{t}','{m}','Info');Start-Sleep 16;$n.Dispose()"
    )
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                         creationflags=0x08000000)
    except OSError:
        pass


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


def zip_name(issue: str, edition: str) -> str:
    """Nome usato dal sito per lo zip: S24_SOLE_20261128.zip"""
    return f"S24_{edition}_{issue}.zip"


def first_visible(page, locators, timeout=15000):
    """Ritorna il primo locator visibile fra quelli dati (prova a turno)."""
    deadline = time.time() + timeout / 1000
    while time.time() < deadline:
        for loc in locators:
            try:
                if loc.first.is_visible():
                    return loc.first
            except PWError:
                pass
        page.wait_for_timeout(500)
    return None


def dump_probe(ctx, seen: list) -> None:
    """Salva rete + HTML delle schede aperte per completare i selettori."""
    Path("probe.json").write_text(json.dumps(seen, indent=1))
    for i, p in enumerate(ctx.pages):
        if p.is_closed():
            continue
        try:
            Path(f"probe_page{i}.html").write_text(p.content(), encoding="utf-8")
        except PWError:
            pass
    log.info("Salvati probe.json e probe_page*.html (niente password).")


def open_reader(ctx, page, issue: str, edition: str):
    """Clicca "Sfoglia" sull'edizione e ritorna la scheda del lettore."""
    target = page.locator(f"span[data-issue='{issue}'][data-edizione='{edition}']").first
    before = set(ctx.pages)
    target.click()
    page.wait_for_timeout(3000)
    new = [p for p in ctx.pages if p not in before and not p.is_closed()]
    reader = new[-1] if new else page
    reader.wait_for_load_state("domcontentloaded")
    log.info("Lettore aperto: %s", reader.url.split("?")[0])
    return reader


def select_all_and_save(reader, dest: Path) -> Path:
    """Schermata 'Seleziona le pagine che desideri scaricare': seleziona TUTTE
    le pagine, clicca 'Salva pagine selezionate', salva lo zip, chiude il popup."""
    # 1) Apre la schermata di selezione pagine (icona/voce "Scarica").
    if not reader.get_by_text(re.compile(r"seleziona le pagine", re.I)).first.is_visible():
        btn = first_visible(reader, [
            reader.get_by_role("button", name=re.compile(r"scarica|download", re.I)),
            reader.get_by_role("link", name=re.compile(r"scarica|download", re.I)),
            reader.locator("[title*='carica' i], [title*='download' i], "
                           "[aria-label*='carica' i], [aria-label*='download' i]"),
            reader.get_by_text(re.compile(r"^\s*(scarica|download)", re.I)),
        ])
        if btn is None:
            raise RuntimeError("pulsante 'Scarica' del lettore non trovato")
        btn.click()
    reader.get_by_text(re.compile(r"seleziona le pagine", re.I)).first.wait_for(timeout=30000)
    log.info("Schermata 'Seleziona le pagine' aperta.")

    # 2) Seleziona tutte le pagine.
    sel_all = first_visible(reader, [
        reader.get_by_role("checkbox", name=re.compile(r"tutt", re.I)),
        reader.get_by_role("button", name=re.compile(r"seleziona tutt", re.I)),
        reader.get_by_text(re.compile(r"seleziona tutt|tutte le pagine", re.I)),
    ], timeout=8000)
    if sel_all is not None:
        sel_all.click()
        log.info("Selezionate tutte le pagine.")
    else:
        # Nessun "seleziona tutte": clicca ogni pagina non ancora selezionata.
        n = reader.evaluate(
            """() => {
                const cbs = [...document.querySelectorAll('input[type=checkbox]')]
                    .filter(c => !c.checked && c.offsetParent !== null);
                cbs.forEach(c => c.click());
                return cbs.length;
            }"""
        )
        if not n:
            raise RuntimeError("non trovo come selezionare tutte le pagine")
        log.info("Selezionate %d pagine una a una.", n)

    # 3) "Salva pagine selezionate" -> zip.
    save = first_visible(reader, [
        reader.get_by_role("button", name=re.compile(r"salva pagine selezionate", re.I)),
        reader.get_by_text(re.compile(r"salva pagine selezionate", re.I)),
    ])
    if save is None:
        raise RuntimeError("pulsante 'Salva pagine selezionate' non trovato")
    log.info("Clic su 'Salva pagine selezionate', attendo lo zip (anche 1-2 minuti)...")
    with reader.expect_download(timeout=300000) as dl:
        save.click()
    dl.value.save_as(dest)
    log.info("Scaricato: %s (%d MB)", dest, dest.stat().st_size // 1_000_000)

    # 4) Popup "Download completato con successo!" -> Ok.
    ok = first_visible(reader, [
        reader.get_by_role("button", name=re.compile(r"^\s*ok\s*$", re.I)),
        reader.get_by_text(re.compile(r"^\s*ok\s*$", re.I)),
    ], timeout=15000)
    if ok is not None:
        ok.click()
        log.info("Popup di conferma chiuso.")
    return dest


def download(ctx, page, args, user, pwd, out: Path, seen: list, pdfs: list) -> Path:
    login(page, user, pwd)
    issue = pick_issue(page, args.date, args.edition)
    dest = out / zip_name(issue, args.edition)
    log.info("Edizione scelta: %s %s", issue, args.edition)
    if dest.exists() and not args.force:
        log.info("Gia' presente: %s (uso --force per riscaricarlo).", dest)
        return dest

    reader = open_reader(ctx, page, issue, args.edition)
    reader.wait_for_timeout(5000)
    if any_page_blocked(ctx):
        raise SessionBlocked("il lettore ha rifiutato la sessione")
    try:
        return select_all_and_save(reader, dest)
    except (RuntimeError, PWTimeout) as e:
        dump_probe(ctx, seen)
        raise SystemExit(
            f"Download non riuscito: {e}. Ho salvato probe.json e "
            "probe_page*.html: mandameli e sistemo il passaggio mancante."
        )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="AAAA-MM-GG (default: ultima disponibile)")
    ap.add_argument("--edition", default="SOLE", help="SOLE, ULTIMAPAGINA, DOMENICA, ...")
    ap.add_argument("--out", default=str(HERE / "downloads"), help="cartella di destinazione")
    ap.add_argument("--show", action="store_true", help="mostra il browser")
    ap.add_argument("--probe", action="store_true", help="salva probe.json con le richieste di rete")
    ap.add_argument("--logout", action="store_true", help="chiude la sessione sul sito ed esce")
    ap.add_argument("--save-credentials", action="store_true",
                    help="salva username/password in Gestione credenziali di Windows ed esce")
    ap.add_argument("--force", action="store_true", help="riscarica anche se lo zip c'e' gia'")
    ap.add_argument("--retries", type=int, default=3,
                    help="tentativi se la sessione risulta gia' in uso (default 3)")
    ap.add_argument("--wait", type=int, default=90,
                    help="secondi di attesa tra un tentativo e l'altro (default 90)")
    ap.add_argument("-v", "--verbose", action="store_true", help="log dettagliato a schermo")
    args = ap.parse_args()
    if args.date:
        dt.date.fromisoformat(args.date)  # valida il formato
    setup_logging(args.verbose)
    if args.save_credentials:
        save_credentials()
        return
    try:
        run(args)
        if not args.logout:
            notify("Sole 24 Ore", "Fatto: zip in " + str(Path(args.out).resolve()))
    except SystemExit as e:
        if e.code not in (None, 0):
            notify("Sole 24 Ore - errore", str(e.code)[:200])
        raise


def run(args) -> None:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    # Evita anche il login se lo zip di oggi c'e' gia' (avvio + 07:00 nello stesso giorno).
    day = (args.date or dt.date.today().isoformat()).replace("-", "")
    already = out / zip_name(day, args.edition)
    if not args.logout and not args.force and already.exists():
        log.info("Gia' presente: %s. Niente da fare.", already)
        return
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

            user, pwd = get_credentials()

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
