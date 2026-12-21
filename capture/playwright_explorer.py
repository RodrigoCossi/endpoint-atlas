"""Captura genérica: navega por qualquer URL seguindo um roteiro de ações e grava um HAR.

Generaliza o nyt_capture.py. O roteiro é uma lista de passos (YAML), por exemplo:

    start: https://www.nytimes.com
    vars: {query: artificial intelligence}
    steps:
      - goto: /
      - dismiss_banners: [Accept, Continue]
      - scroll: 8
      - follow_links: {pattern: '^https://www\\.nytimes\\.com/\\d{4}/', max: 3, scroll: 5}
      - goto: /search?query={query}
      - click: {role: button, name: Show More}
      - fill: {selector: 'input[type=search]', text: '{query}', submit: true}
      - hover_links: {pattern: '/wiki/', max: 5}
      - pause: [1, 2.5]

Sem roteiro, usa DEFAULT_STEPS: home, banners, rolagem e até 3 links do mesmo host.
Se a página principal vier bloqueada por anti-bot (403/429 ou página de captcha), avisa e para:
o apirev não tenta contornar proteções.
"""
from __future__ import annotations

import base64
import json
import os
import random
import re
import time
import urllib.request
import urllib.robotparser
from urllib.parse import quote_plus, urljoin, urlparse

import yaml

# Recusar vem antes de aceitar: menos rastreadores no HAR e nenhum consentimento dado em nome do usuário.
DEFAULT_BANNERS = ["Do not consent", "Reject all", "Reject", "Rejeitar", "Accept", "Accept all", "I agree",
                   "Continue", "Aceitar", "Concordo"]

DEFAULT_STEPS = [
    {"goto": "/"},
    {"dismiss_banners": DEFAULT_BANNERS},
    {"scroll": 8},
    {"follow_links": {"same_host": True, "max": 3, "scroll": 5}},
]

BLOCK_MARKERS = ("captcha-delivery.com", "challenges.cloudflare.com", "px-captcha", "/cdn-cgi/challenge")


class Blocked(RuntimeError):
    pass


class Robots:
    """robots.txt do site, para o agente "*". Sem arquivo (ou erro de rede) = tudo permitido.

    Vale para as navegações do roteiro (goto e links seguidos). Interações dentro da página
    (digitar, clicar em botões) não são navegações de robô e não passam por aqui.
    """

    def __init__(self, start: str, ignore: bool = False, log=print):
        self.ignore = ignore
        self.parsers: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self.log = log
        if not ignore:
            self._load(start)

    def _load(self, url: str):
        u = urlparse(url)
        origin = f"{u.scheme}://{u.netloc}"
        if origin in self.parsers:
            return self.parsers[origin]
        rp = None
        try:
            req = urllib.request.Request(origin + "/robots.txt", headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                if r.status == 200:
                    rp = urllib.robotparser.RobotFileParser()
                    rp.parse(r.read().decode("utf-8", "replace").splitlines())
        except Exception:
            rp = None
        self.parsers[origin] = rp
        return rp

    def allowed(self, url: str) -> bool:
        if self.ignore:
            return True
        rp = self._load(url)
        return True if rp is None else rp.can_fetch("*", url)


def pause(a=1.0, b=2.5):
    # Ritmo de gente, não de robô.
    time.sleep(random.uniform(a, b))


def load_profile(path: str | None) -> dict:
    if not path:
        return {}
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _fmt(text: str, variables: dict, url: bool = False) -> str:
    vals = {k: (quote_plus(str(v)) if url else str(v)) for k, v in variables.items()}
    return re.sub(r"\{(\w+)\}", lambda m: vals.get(m.group(1), m.group(0)), text)


class Explorer:
    def __init__(self, page, start: str, variables: dict, log=print, robots: Robots | None = None):
        self.page = page
        self.start = start
        self.vars = variables
        self.log = log
        self.robots = robots or Robots(start, ignore=True)
        self.blocked: str | None = None
        page.on("response", self._watch)

    def _watch(self, response):
        try:
            if response.request.resource_type != "document":
                return
            url = response.url
            if response.status in (403, 429) and response.request.frame == self.page.main_frame:
                self.blocked = f"HTTP {response.status} em {url}"
            elif any(m in url for m in BLOCK_MARKERS):
                self.blocked = f"página de desafio anti-bot: {urlparse(url).netloc}"
        except Exception:
            pass

    def _check(self):
        if self.blocked:
            raise Blocked(self.blocked)

    # ------------------------------------------------------------ ações

    def goto(self, target):
        url = urljoin(self.start, _fmt(target, self.vars, url=True))
        if not self.robots.allowed(url):
            self.log(f"  (robots.txt proíbe {url}, pulando; --ignore-robots para forçar)")
            return
        self.log(f"→ {url}")
        self.page.goto(url, wait_until="domcontentloaded")
        pause(0.8, 1.6)
        self._check()

    def scroll(self, steps=8):
        for _ in range(int(steps)):
            self.page.mouse.wheel(0, random.randint(600, 1200))
            pause(0.5, 1.2)

    def dismiss_banners(self, labels=None):
        for label in labels or DEFAULT_BANNERS:
            try:
                self.page.get_by_role("button", name=label).first.click(timeout=1500)
                return
            except Exception:
                pass

    def click(self, spec):
        try:
            if "selector" in spec:
                self.page.locator(spec["selector"]).first.click(timeout=spec.get("timeout", 3000))
            else:
                self.page.get_by_role(spec.get("role", "button"), name=_fmt(spec["name"], self.vars)) \
                    .first.click(timeout=spec.get("timeout", 3000))
            self.log(f"  clique: {spec.get('name') or spec.get('selector')}")
            pause()
        except Exception:
            self.log(f"  (não achei {spec.get('name') or spec.get('selector')}, seguindo)")

    def fill(self, spec):
        try:
            box = self.page.locator(spec["selector"]).first
            box.click(timeout=3000)
            for ch in _fmt(spec["text"], self.vars):
                box.type(ch, delay=random.randint(60, 160))
            if spec.get("submit"):
                box.press("Enter")
            pause()
            self._check()
        except Blocked:
            raise
        except Exception:
            self.log(f"  (campo {spec['selector']} indisponível, seguindo)")

    def follow_links(self, spec):
        pattern = re.compile(spec["pattern"]) if spec.get("pattern") else None
        host = urlparse(self.page.url).netloc
        hrefs = self.page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)")
        found: list[str] = []
        for href in hrefs:
            href = href.split("#")[0].split("?")[0]
            if not href.startswith("http") or href in found or href.rstrip("/") == self.page.url.rstrip("/"):
                continue
            if pattern and not pattern.search(href):
                continue
            if spec.get("same_host", not pattern) and urlparse(href).netloc != host:
                continue
            if not self.robots.allowed(href):
                continue
            found.append(href)
        origin = self.page.url
        for url in found[: int(spec.get("max", 3))]:
            try:
                # Clicar como uma pessoa: SPAs só chamam a API na navegação dentro do app;
                # abrir a URL direto costuma vir com os dados já embutidos no HTML.
                if spec.get("click", True):
                    if self.page.url != origin:
                        self.page.go_back(wait_until="domcontentloaded")
                        pause(0.8, 1.6)
                    if not self._click_link(url):
                        self.goto(url)
                else:
                    self.goto(url)
                self.scroll(spec.get("scroll", 5))
            except Blocked:
                raise
            except Exception as exc:
                self.log(f"  ({type(exc).__name__}, pulando)")

    def hover_links(self, spec):
        """Passa o mouse sobre links visíveis (prévias, menus e tooltips costumam chamar a API)."""
        pattern = re.compile(spec["pattern"]) if spec.get("pattern") else None
        links = self.page.locator("a[href]")
        done = 0
        for i in range(min(links.count(), 300)):
            if done >= int(spec.get("max", 5)):
                break
            a = links.nth(i)
            try:
                href = a.evaluate("e => e.href")
                if (pattern and not pattern.search(href)) or not a.is_visible():
                    continue
                a.scroll_into_view_if_needed(timeout=2000)
                a.hover(timeout=2000)
                pause(1.2, 2.0)
                self.page.mouse.move(5, 5)
                pause(0.3, 0.6)
                done += 1
            except Exception:
                continue
        self.log(f"  passou o mouse em {done} links")

    def explore_llm(self, spec=None):
        """O Claude decide o que clicar, passo a passo, para achar endpoints novos (capture/llm_explorer.py)."""
        from capture.llm_explorer import LLMExplorer

        spec = spec or {}
        self.log(f"→ exploração com o Claude: até {spec.get('steps', 20)} ações")
        LLMExplorer(self, max_steps=int(spec.get("steps", 20)), goal=spec.get("goal", ""), log=self.log,
                    backend=getattr(self, "llm_backend", "auto"), decide=getattr(self, "llm_decide", None)).run()

    def _click_link(self, url) -> bool:
        """Clica (mouse de verdade) no primeiro <a> visível que aponta para url. False se não achar."""
        marked = self.page.evaluate(
            """url => {
                const norm = h => h.split('#')[0].split('?')[0];
                const a = [...document.querySelectorAll('a[href]')]
                    .find(e => norm(e.href) === url && e.offsetParent !== null);
                if (!a) return false;
                document.querySelectorAll('[data-apirev-target]').forEach(e => e.removeAttribute('data-apirev-target'));
                a.setAttribute('data-apirev-target', '1');
                return true;
            }""",
            url,
        )
        if not marked:
            return False
        try:
            self.page.locator("[data-apirev-target]").first.click(timeout=4000)
        except Exception:
            return False
        self.log(f"→ clique: {url}")
        try:
            self.page.wait_for_load_state("networkidle", timeout=6000)
        except Exception:
            pass
        pause(0.8, 1.6)
        self._check()
        return True

    def run(self, steps):
        for step in steps:
            (action, arg), = step.items()
            if action == "pause":
                pause(*(arg if isinstance(arg, list) else [arg, arg]))
                continue
            fn = getattr(self, action, None)
            if fn is None or action.startswith("_") or action == "run":
                raise ValueError(f"ação desconhecida no roteiro: {action}")
            fn(arg) if arg is not None else fn()


# O HAR do Playwright não guarda frames de WebSocket; eles vão num arquivo ao lado (<har>.ws.json).
WS_MAX_FRAMES = 2000      # por conexão
WS_MAX_FRAME_BYTES = 64_000


def ws_sidecar(har_path: str) -> str:
    return har_path + ".ws.json"


class SocketRecorder:
    def __init__(self):
        self.sockets: list[dict] = []

    def attach(self, page):
        page.on("websocket", self._on_socket)

    def _on_socket(self, ws):
        rec = {"url": ws.url, "opened": time.time(), "closed": None, "frames": [], "dropped": 0}
        self.sockets.append(rec)

        def add(direction):
            def handler(payload):
                if len(rec["frames"]) >= WS_MAX_FRAMES:
                    rec["dropped"] += 1
                    return
                frame = {"dir": direction, "t": round(time.time() - rec["opened"], 3)}
                if isinstance(payload, (bytes, bytearray)):
                    frame["size"] = len(payload)
                    frame["binary"] = base64.b64encode(bytes(payload[:WS_MAX_FRAME_BYTES])).decode()
                else:
                    frame["size"] = len(payload)
                    frame["text"] = payload[:WS_MAX_FRAME_BYTES]
                rec["frames"].append(frame)
            return handler

        ws.on("framesent", add("sent"))
        ws.on("framereceived", add("received"))
        ws.on("close", lambda *_: rec.update(closed=round(time.time() - rec["opened"], 3)))

    def save(self, har_path: str) -> str | None:
        path = ws_sidecar(har_path)
        if not self.sockets:
            if os.path.exists(path):
                os.remove(path)  # sobra de uma captura anterior com o mesmo nome
            return None
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "sockets": self.sockets}, f, ensure_ascii=False)
        return path


class BodyRecorder:
    """O HAR do Playwright decodifica o corpo das requisições como UTF-8 e estraga binário (protobuf do
    gRPC-web vira \ufffd). Aqui guardamos os bytes de verdade de todo corpo que não é UTF-8 válido."""
    MAX = 256_000

    def __init__(self):
        self.bodies: list[dict] = []

    def attach(self, page):
        page.on("request", self._on_request)

    def _on_request(self, request):
        try:
            buf = request.post_data_buffer
        except Exception:
            return
        if not buf:
            return
        try:
            buf.decode("utf-8")
            return  # texto: o HAR guarda certo
        except UnicodeDecodeError:
            pass
        self.bodies.append({"method": request.method, "url": request.url,
                            "body": base64.b64encode(buf[:self.MAX]).decode()})

    def save(self, har_path: str) -> str | None:
        path = har_path + ".bodies.json"
        if not self.bodies:
            if os.path.exists(path):
                os.remove(path)
            return None
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "bodies": self.bodies}, f)
        return path


def capture(url: str, har_path: str, profile: dict | None = None, headed: bool = False,
            variables: dict | None = None, log=print, ignore_robots: bool = False,
            state: str | None = None, explore: int = 0, goal: str = "", llm_backend: str = "auto",
            llm_decide=None) -> dict:
    """Roda o roteiro e grava o HAR. Devolve {'har': caminho, 'blocked': motivo ou None}."""
    from playwright.sync_api import sync_playwright

    profile = profile or {}
    start = url or profile.get("start")
    if not start:
        raise ValueError("informe uma URL ou um roteiro com 'start'")
    variables = {**(profile.get("vars") or {}), **(variables or {})}
    steps = profile.get("steps") or DEFAULT_STEPS
    if explore:
        # Com roteiro: a exploração vem depois dele. Sem roteiro: abre a URL, recusa banners e explora.
        base = profile.get("steps") or [{"goto": start}, {"dismiss_banners": None}]
        steps = list(base) + [{"explore_llm": {"steps": explore, "goal": goal}}]

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed)
        context = browser.new_context(
            record_har_path=har_path,
            record_har_content="embed",
            viewport={"width": 1366, "height": 900},
            locale=profile.get("locale", "en-US"),
            storage_state=state,  # caminho do login salvo por 'apirev login' (ou None)
        )
        page = context.new_page()
        sockets = SocketRecorder()
        sockets.attach(page)
        bodies = BodyRecorder()
        bodies.attach(page)
        robots = Robots(start, ignore=ignore_robots, log=log)
        explorer = Explorer(page, start, variables, log, robots)
        explorer.llm_backend, explorer.llm_decide = llm_backend, llm_decide
        blocked = None
        try:
            explorer.run(steps)
        except Blocked as b:
            blocked = str(b)
            log(f"\n⚠ Bloqueado por proteção anti-bot ({blocked}). Captura interrompida; "
                "o HAR só tem o que veio antes do bloqueio.")
        finally:
            # O HAR só é escrito no disco quando o contexto fecha.
            context.close()
            browser.close()
    bodies.save(har_path)
    ws_path = sockets.save(har_path)
    if ws_path:
        n = sum(len(s["frames"]) for s in sockets.sockets)
        log(f"WebSocket: {len(sockets.sockets)} conexões, {n} mensagens → {ws_path}")
    return {"har": har_path, "blocked": blocked, "ws": ws_path}
