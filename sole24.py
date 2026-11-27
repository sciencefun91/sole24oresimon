#!/usr/bin/env python3
"""Scarica il PDF del Sole 24 Ore dal tuo abbonamento (uso personale).

Uso:
    python sole24.py                 # ultima edizione "SOLE"
    python sole24.py --date 2026-11-26
    python sole24.py --show          # mostra il browser (utile al primo avvio)
    python sole24.py --probe         # salva il log di rete per debug

Credenziali: variabili d'ambiente S24_USER / S24_PASS, altrimenti le chiede
a terminale. Non vengono salvate: resta solo il cookie di sessione nella
cartella ./.profile (aggiunta a .gitignore).
"""
import argparse
import datetime as dt
import getpass
import json
import os
import re
import sys
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

BASE = "https://www.quotidiano.ilsole24ore.com/"
PROFILE = Path(__file__).with_name(".profile")


def is_logged(page) -> bool:
    # Nella pagina anonima il link "Accedi" ha classe not-logged.
    return page.locator("#loginpopup.not-logged").count() == 0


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
    page.goto(BASE, wait_until="domcontentloaded")
    dismiss_cookies(page)
    if is_logged(page):
        return
    page.click("#loginpopup")
    page.wait_for_selector("input[name=txtUsername]", timeout=15000)
    page.fill("input[name=txtUsername]", user)
    page.fill("input[name=txtPassword]", pwd)
    page.click("#loginform2 button.btn")
    page.wait_for_load_state("domcontentloaded")
    page.goto(BASE, wait_until="domcontentloaded")
    if not is_logged(page):
        sys.exit("Login non riuscito: controlla username/password.")


def pick_issue(page, date: str | None, edition: str) -> str:
    issues = page.eval_on_selector_all(
        f"img[data-edizione='{edition}'][data-issue]",
        "els => els.map(e => e.dataset.issue)",
    )
    if not issues:
        sys.exit(f"Nessuna edizione '{edition}' trovata nella pagina.")
    if date is None:
        return max(issues)
    want = date.replace("-", "")
    if want not in issues:
        sys.exit(f"Edizione {date} non disponibile. Disponibili: {sorted(set(issues))}")
    return want


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="AAAA-MM-GG (default: ultima disponibile)")
    ap.add_argument("--edition", default="SOLE", help="SOLE, ULTIMAPAGINA, DOMENICA, ...")
    ap.add_argument("--out", default="downloads", help="cartella di destinazione")
    ap.add_argument("--show", action="store_true", help="mostra il browser")
    ap.add_argument("--probe", action="store_true", help="salva probe.json con le richieste di rete")
    args = ap.parse_args()
    if args.date:
        dt.date.fromisoformat(args.date)  # valida il formato

    user = os.environ.get("S24_USER") or input("Username o email: ")
    pwd = os.environ.get("S24_PASS") or getpass.getpass("Password: ")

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

        login(page, user, pwd)
        issue = pick_issue(page, args.date, args.edition)
        name = out / f"sole24ore_{issue}_{args.edition}.pdf"

        # Apre il lettore cliccando "Sfoglia" sull'edizione scelta.
        target = page.locator(f"span[data-issue='{issue}'][data-edizione='{args.edition}']").first
        try:
            with page.expect_download(timeout=8000) as dl:
                target.click()
            dl.value.save_as(name)
            print(f"Scaricato: {name}")
            return
        except PWTimeout:
            pass  # nessun download diretto: guardiamo le risposte di rete

        page.wait_for_timeout(8000)
        for r in pdfs:
            body = r.body()
            if body[:4] == b"%PDF":
                name.write_bytes(body)
                print(f"Scaricato: {name} ({len(body)//1024} KB)")
                return

        if args.probe or True:
            Path("probe.json").write_text(json.dumps(seen, indent=1))
        sys.exit(
            "PDF non trovato automaticamente. Ho salvato probe.json con le "
            "richieste di rete del lettore: mandamelo (senza cookie/password) "
            "e completo il passaggio mancante."
        )


if __name__ == "__main__":
    main()
