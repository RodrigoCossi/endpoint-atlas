"""Generic capture: browses any URL following an action profile and records a HAR.

Generalizes nyt_capture.py. The profile is a list of steps (YAML), for example:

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

Without a profile, uses DEFAULT_STEPS: home, banners, scrolling and up to 3 same-host links.
If the main page is blocked by anti-bot (403/429 or a captcha page), it warns and stops:
Endpoint Atlas does not try to bypass protections.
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

# Reject comes before accept: fewer trackers in the HAR and no consent given on the user's behalf.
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
    """The site's robots.txt, for agent "*". No file (or a network error) = everything allowed.

    Applies to the profile's navigations (goto and followed links). In-page interactions
    (typing, clicking buttons) are not robot navigations and don't go through here.
    """

    def __init__(self, start: str, ignore: bool = False, log=print):
        self.ignore = ignore
        self.parsers: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self.log = log
        if start and not ignore:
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
    # Human pace, not robot pace.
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
        self.api_responses: list = []   # JSON API responses not yet read by the LLM explorer (account data)
        page.on("response", self._watch)

    def _watch(self, response):
        try:
            if response.request.resource_type in ("xhr", "fetch"):
                if "json" in (response.headers.get("content-type") or "") and len(self.api_responses) < 500:
                    self.api_responses.append(response)
                return
            if response.request.resource_type != "document":
                return
            url = response.url
            if response.status in (403, 429) and response.request.frame == self.page.main_frame:
                self.blocked = f"HTTP {response.status} at {url}"
            elif any(m in url for m in BLOCK_MARKERS):
                self.blocked = f"anti-bot challenge page: {urlparse(url).netloc}"
        except Exception:
            pass

    def _check(self):
        if self.blocked:
            raise Blocked(self.blocked)

    # ------------------------------------------------------------ actions

    def goto(self, target):
        url = urljoin(self.start, _fmt(target, self.vars, url=True))
        if not self.robots.allowed(url):
            self.log(f"  (robots.txt disallows {url}, skipping; --ignore-robots to force)")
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
            self.log(f"  click: {spec.get('name') or spec.get('selector')}")
            pause()
        except Exception:
            self.log(f"  ({spec.get('name') or spec.get('selector')} not found, continuing)")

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
            self.log(f"  (field {spec['selector']} unavailable, continuing)")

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
                # Click like a person: SPAs only call the API on in-app navigation;
                # opening the URL directly usually comes with the data already embedded in the HTML.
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
                self.log(f"  ({type(exc).__name__}, skipping)")

    def hover_links(self, spec):
        """Hovers over visible links (previews, menus and tooltips often call the API)."""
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
        self.log(f"  hovered over {done} links")

    def explore_llm(self, spec=None):
        """Claude decides what to click, step by step, to find new endpoints (capture/llm_explorer.py)."""
        from capture.llm_explorer import LLMExplorer

        spec = spec or {}
        self.log(f"→ exploring with Claude: up to {spec.get('steps', 20)} actions")
        LLMExplorer(self, max_steps=int(spec.get("steps", 20)), goal=spec.get("goal", ""), log=self.log,
                    backend=getattr(self, "llm_backend", "auto"), decide=getattr(self, "llm_decide", None)).run()

    def _click_link(self, url) -> bool:
        """Clicks (real mouse) the first visible <a> pointing to url. False if none is found."""
        marked = self.page.evaluate(
            """url => {
                const norm = h => h.split('#')[0].split('?')[0];
                const a = [...document.querySelectorAll('a[href]')]
                    .find(e => norm(e.href) === url && e.offsetParent !== null);
                if (!a) return false;
                document.querySelectorAll('[data-endpoint-atlas-target]').forEach(e => e.removeAttribute('data-endpoint-atlas-target'));
                a.setAttribute('data-endpoint-atlas-target', '1');
                return true;
            }""",
            url,
        )
        if not marked:
            return False
        try:
            self.page.locator("[data-endpoint-atlas-target]").first.click(timeout=4000)
        except Exception:
            return False
        self.log(f"→ click: {url}")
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
                raise ValueError(f"unknown action in profile: {action}")
            fn(arg) if arg is not None else fn()


# Playwright's HAR does not keep WebSocket frames; they go into a sidecar file (<har>.ws.json).
WS_MAX_FRAMES = 2000      # per connection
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
                os.remove(path)  # leftover from an earlier capture with the same name
            return None
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "sockets": self.sockets}, f, ensure_ascii=False)
        return path


class BodyRecorder:
    """Playwright's HAR decodes request bodies as UTF-8 and mangles binary (gRPC-web protobuf
    becomes \ufffd). Here we keep the real bytes of every body that is not valid UTF-8."""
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
            return  # text: the HAR stores it correctly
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
    """Runs the profile and records the HAR. Returns {'har': path, 'blocked': reason or None}."""
    from playwright.sync_api import sync_playwright

    profile = profile or {}
    start = url or profile.get("start")
    if not start:
        raise ValueError("give a URL or a profile with 'start'")
    variables = {**(profile.get("vars") or {}), **(variables or {})}
    steps = profile.get("steps") or DEFAULT_STEPS
    if explore:
        # With a profile: exploration comes after it. Without one: open the URL, reject banners and explore.
        base = profile.get("steps") or [{"goto": start}, {"dismiss_banners": None}]
        steps = list(base) + [{"explore_llm": {"steps": explore, "goal": goal}}]

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed)
        context = browser.new_context(
            record_har_path=har_path,
            record_har_content="embed",
            viewport={"width": 1366, "height": 900},
            locale=profile.get("locale", "en-US"),
            storage_state=state,  # path of the login saved by 'endpoint-atlas login' (or None)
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
            log(f"\n⚠ Blocked by anti-bot protection ({blocked}). Capture stopped; "
                "the HAR only has what came before the block.")
        finally:
            # The HAR is only written to disk when the context closes.
            context.close()
            browser.close()
    bodies.save(har_path)
    ws_path = sockets.save(har_path)
    if ws_path:
        n = sum(len(s["frames"]) for s in sockets.sockets)
        log(f"WebSocket: {len(sockets.sockets)} connections, {n} messages → {ws_path}")
    return {"har": har_path, "blocked": blocked, "ws": ws_path}
