"""
Passo 1 do projeto de engenharia reversa de API:
navega pelo nytimes.com como um usuário e grava todo o tráfego num arquivo HAR.
No fim, mostra um resumo dos endpoints JSON e quantos parecem GraphQL.

Uso:
    pip install playwright
    playwright install chromium
    python nyt_capture.py               # headless
    python nyt_capture.py --headed      # com janela, pra ver o que ele faz
    python nyt_capture.py --articles 5 --query "climate"
"""
import argparse
import json
import random
import re
import time
from collections import Counter
from urllib.parse import quote_plus, urlparse

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

BASE = "https://www.nytimes.com"
ARTICLE_RE = re.compile(r"^https://www\.nytimes\.com/\d{4}/\d{2}/\d{2}/")


def pause(a=1.0, b=2.5):
    # Ritmo de gente, não de robô.
    time.sleep(random.uniform(a, b))


def scroll(page, steps=8):
    # Rolar dispara lazy loading e paginação, que são chamadas de API novas.
    for _ in range(steps):
        page.mouse.wheel(0, random.randint(600, 1200))
        pause(0.5, 1.2)


def dismiss_banners(page):
    # Banner de cookies/consentimento, se aparecer.
    for label in ("Accept", "Continue", "Aceitar"):
        try:
            page.get_by_role("button", name=label).first.click(timeout=1500)
            return
        except Exception:
            pass


def capture(har_path, headed, articles, query):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed)
        context = browser.new_context(
            record_har_path=har_path,
            record_har_content="embed",  # guarda os corpos das respostas no HAR
            viewport={"width": 1366, "height": 900},
            locale="en-US",
        )
        page = context.new_page()

        # 1. Home
        print("→ home")
        page.goto(BASE, wait_until="domcontentloaded")
        dismiss_banners(page)
        scroll(page)

        # 2. Algumas matérias
        hrefs = page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)")
        found = []
        for href in hrefs:
            href = href.split("?")[0]
            if ARTICLE_RE.match(href) and href not in found:
                found.append(href)

        for url in found[:articles]:
            print("→ matéria:", url)
            try:
                page.goto(url, wait_until="domcontentloaded")
                scroll(page, steps=5)
            except PWTimeout:
                print("  (timeout, pulando)")

        # 3. Busca + paginação
        print("→ busca:", query)
        page.goto(f"{BASE}/search?query={quote_plus(query)}", wait_until="domcontentloaded")
        scroll(page)
        try:
            page.get_by_role("button", name="Show More").first.click(timeout=3000)
            pause()
        except Exception:
            pass

        # O HAR só é escrito no disco quando o contexto fecha.
        context.close()
        browser.close()


def summarize(har_path):
    with open(har_path, encoding="utf-8") as f:
        entries = json.load(f)["log"]["entries"]

    endpoints = Counter()
    graphql = 0
    for e in entries:
        mime = e["response"]["content"].get("mimeType", "")
        if "json" not in mime:
            continue
        u = urlparse(e["request"]["url"])
        endpoints[f'{e["request"]["method"]} {u.netloc}{u.path}'] += 1

        body = (e["request"].get("postData") or {}).get("text", "")
        if "graphql" in (u.netloc + u.path).lower() or '"query"' in body:
            graphql += 1

    print(f"\n{len(entries)} requisições no total, {sum(endpoints.values())} com JSON")
    print(f"{graphql} parecem GraphQL\n")
    print("Endpoints JSON mais chamados:")
    for key, n in endpoints.most_common(25):
        print(f"{n:4}  {key}")


def main():
    ap = argparse.ArgumentParser(description="Captura tráfego do NYT num HAR")
    ap.add_argument("--out", default="nyt.har")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--articles", type=int, default=3)
    ap.add_argument("--query", default="artificial intelligence")
    args = ap.parse_args()

    capture(args.out, args.headed, args.articles, args.query)
    print(f"\nHAR salvo em {args.out}")
    summarize(args.out)


if __name__ == "__main__":
    main()
