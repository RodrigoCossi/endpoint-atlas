"""Regression tests for code-review findings R02, R03, R07, R08, R11 and the explorer's novelty pre-filter."""
import json
import re
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import serve
from capture.llm_explorer import SNAPSHOT_JS, ExploreState, LLMExplorer, base_domain, in_site, is_safe, \
    is_search_field

EXPLORE_JS = (Path(__file__).resolve().parent.parent / "extension" / "explore.js").read_text()

FORMS_PAGE = """<html><body>
<form id="profile" action="/profile/update" method="post">
  <input name="nickname" placeholder="Nickname">
  <input type="search" name="q" placeholder="Search friends">
  <button onclick="window.fired = 'confirm'">Confirm</button>
</form>
<form role="search" action="/s"><input type="search" name="q" placeholder="Search stories"><button>Find</button></form>
<form action="/find"><input type="text" name="query" placeholder="Look up"><button>Go</button></form>
<input type="search" placeholder="Filter list">
<input type="text" name="nick" placeholder="Your nick">
<button id="more" onclick="window.fired = 'more'">Show More</button>
<a href="/story/1">first</a>
</body></html>"""


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        yield b
        b.close()


def _page(browser, html, url="https://shop.example.com/a"):
    page = browser.new_page()
    page.route("https://shop.example.com/**", lambda r: r.fulfill(body=html, content_type="text/html"))
    page.goto(url)
    return page


def _by_text(snap, text):
    return next(e for e in snap["elements"] if e["text"] == text)


# ------------------------------------------------------------------ R02

def test_r02_snapshot_reports_effective_type_and_form_semantics(browser):
    page = _page(browser, FORMS_PAGE)
    raw = page.evaluate(SNAPSHOT_JS, {"max": 140})
    page.close()
    confirm = _by_text(raw, "Confirm")
    assert confirm["type"] == "submit" and confirm["inForm"] is True and confirm["formSearch"] is False
    assert _by_text(raw, "Find")["formSearch"] is True            # role=search
    assert _by_text(raw, "Go")["formSearch"] is True              # GET form with one search-like field
    assert _by_text(raw, "Show More")["inForm"] is False

    x = ExploreState("https://shop.example.com/a")
    kept = {e["text"] for e in x.filter(raw)["elements"]}
    assert "Confirm" not in kept                     # default-submit button in a non-search form
    assert "Nickname" not in kept                    # text field in a non-search form
    assert {"Find", "Go", "Show More", "first", "Search stories", "Filter list", "Your nick"} <= kept
    fields = {e["text"] for e in x.filter(raw)["elements"] if is_search_field(e)}
    assert fields == {"Search stories", "Look up", "Filter list"}   # not "Search friends", not "Your nick"


def test_r02_validator_rules():
    btn = {"tag": "button", "text": "Confirm", "href": "", "type": "submit", "inForm": True, "formSearch": False}
    assert not is_safe(btn)
    assert not is_safe({**btn, "type": ""})          # old snapshots: no type = submit
    assert is_safe({**btn, "formSearch": True})
    assert is_safe({**btn, "inForm": False, "formSearch": None})
    field = {"tag": "input", "type": "search", "text": "Search", "name": "q", "placeholder": "Search", "href": ""}
    assert not is_search_field({**field, "inForm": True, "formSearch": False})
    assert is_search_field({**field, "inForm": True, "formSearch": True})
    assert is_search_field({**field, "inForm": False, "formSearch": None})
    plain = {**field, "type": "text", "inForm": False, "formSearch": None}
    assert not is_search_field(plain)                 # standalone, but neither type=search nor a search role
    assert is_search_field({**plain, "role": "combobox"})
    assert not is_search_field({**plain, "role": "combobox", "name": "city", "placeholder": "City", "text": "City"})

    x = ExploreState("https://s.com/")
    x.offered = {0: {**field, "inForm": True, "formSearch": False}, 1: btn}
    assert x.check({"action": "search", "element": 0, "text": "a"}).startswith("search refused")
    assert x.check({"action": "click", "element": 1}).startswith("click refused")


class _FakeExplorer:
    def __init__(self, page, start):
        self.page, self.start, self.api_responses = page, start, []
        self.robots = type("R", (), {"allowed": staticmethod(lambda u: True)})()

    def scroll(self, n):
        pass

    def _check(self):
        pass


def test_r02_playwright_aborts_when_element_changed(browser, monkeypatch):
    import capture.playwright_explorer as pe
    monkeypatch.setattr(pe, "pause", lambda *a: None)
    page = _page(browser, FORMS_PAGE)
    ex = LLMExplorer(_FakeExplorer(page, "https://shop.example.com/a"), decide=lambda p: {}, log=lambda *a: None)
    snap = ex.snapshot()
    more = _by_text(snap, "Show More")
    # the page swaps what the tagged element is between observation and action
    page.evaluate("""() => { const b = document.getElementById('more'); b.textContent = 'Confirm order';
                             b.onclick = () => { window.fired = 'order'; }; }""")
    with pytest.raises(LookupError):
        ex.act({"action": "click", "element": more["id"], "text": "", "reason": ""}, snap)
    assert page.evaluate("window.fired || null") is None
    # unchanged element: still works
    page.evaluate("() => { document.getElementById('more').textContent = 'Show More'; }")
    snap = ex.snapshot()
    ex.act({"action": "click", "element": _by_text(snap, "Show More")["id"], "text": "", "reason": ""}, snap)
    assert page.evaluate("window.fired") == "order"
    page.close()


def test_r02_extension_locate_checks_identity(browser):
    locate = re.search(r"const LOCATE_JS = `(.*?)`;", EXPLORE_JS, re.S).group(1).encode().decode("unicode_escape")
    from capture.llm_explorer import _ELEMENT_INFO_JS
    assert _ELEMENT_INFO_JS in locate   # the extension's copy is identical to the snapshot's
    page = _page(browser, FORMS_PAGE)
    snap = page.evaluate(SNAPSHOT_JS, {"max": 140})
    more = _by_text(snap, "Show More")
    target = {k: more.get(k) for k in ("id", "tag", "text", "href", "type", "inForm", "formSearch")}
    assert page.evaluate(f"({locate})({json.dumps(target)})")["x"] > 0
    page.evaluate("() => { document.getElementById('more').textContent = 'Confirm order'; }")
    pos = page.evaluate(f"({locate})({json.dumps(target)})")
    assert not pos or pos.get("changed")
    page.close()


# ------------------------------------------------------------------ R03

def test_r03_prompt_never_contains_secrets(browser):
    html = """<html><head><title>Shop</title></head><body>
    <form role="search" action="/s"><input type="search" name="q" placeholder="Search products"></form>
    <input type="text" name="nick" placeholder="Your nick">
    <a href="/orders?session=SESSSECRET999&page=2">orders</a><a href="/c">c</a></body></html>"""
    page = _page(browser, html, "https://shop.example.com/a?token=URLSECRET123")
    page.fill("input[name=q]", "PRIVATEQUERY42")
    page.fill("input[name=nick]", "PRIVATENICK42")
    raw = page.evaluate(SNAPSHOT_JS, {"max": 140})
    page.close()
    prompts = []
    x = ExploreState(raw["url"], decide=lambda p: prompts.append(p) or {"action": "done"})
    x.add_request("GET", "https://shop.example.com/api/users/alice@example.com/orders?token=URLSECRET123", "fetch")
    x.record("click 'c' (/c?api_key=HISTSECRET777&x=1)", 0)
    x.record("search 'x' https://shop.example.com/s?auth=HISTSECRET888", 0)
    x.decide(x.describe(x.filter(raw)))
    prompt = prompts[0]
    for secret in ("URLSECRET123", "PRIVATEQUERY42", "PRIVATENICK42", "SESSSECRET999", "HISTSECRET777",
                   "HISTSECRET888", "alice@example.com"):
        assert secret not in prompt, secret
    assert "Search products" in prompt and "Your nick" in prompt and "/orders" in prompt


# ------------------------------------------------------------------ R07

@pytest.fixture
def api(monkeypatch):
    calls = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def post(path, body):
        req = urllib.request.Request(base + path, json.dumps(body).encode(), {"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    def setup(decide):
        monkeypatch.setattr(serve, "EXPLORE_DECIDE", lambda p: calls.append(p) or decide(p))
        return post, calls
    yield setup
    srv.shutdown()
    srv.server_close()


SNAP = {"url": "http://127.0.0.1:9/", "title": "t",
        "elements": [{"id": 0, "tag": "a", "text": "x", "href": "http://127.0.0.1:9/x"}]}


def test_r07_refusals_stop_at_action_limit(api):
    post, calls = api(lambda p: {"action": "click", "element": 999, "text": "", "reason": ""})
    sid = post("/explore/start", {"url": "http://127.0.0.1:9/", "steps": 2})["session"]
    actions = [post("/explore/step", {"session": sid, "snapshot": SNAP})["action"] for _ in range(4)]
    assert actions == ["skip", "done", "done", "done"]
    assert len(calls) == 2


def test_r07_refusals_stop_at_stale_limit(api):
    post, calls = api(lambda p: {"action": "click", "element": 999, "text": "", "reason": ""})
    sid = post("/explore/start", {"url": "http://127.0.0.1:9/", "steps": 50})["session"]
    actions = [post("/explore/step", {"session": sid, "snapshot": SNAP})["action"] for _ in range(9)]
    assert actions == ["skip"] * 5 + ["done"] * 4 and len(calls) == 6


@pytest.mark.parametrize("result", [None, {"desc": "back"}])
def test_r07_no_safe_element_counts(api, result):
    post, calls = api(lambda p: {"action": "scroll", "element": -1, "text": "", "reason": ""})
    sid = post("/explore/start", {"url": "http://127.0.0.1:9/", "steps": 2})["session"]
    empty = {**SNAP, "elements": []}
    actions = [post("/explore/step", {"session": sid, "snapshot": empty, "result": result})["action"]
               for _ in range(4)]
    assert actions == ["back", "done", "done", "done"] and not calls


def test_r07_normal_actions_still_stop(api):
    post, calls = api(lambda p: {"action": "click", "element": 0, "text": "", "reason": ""})
    sid = post("/explore/start", {"url": "http://127.0.0.1:9/", "steps": 2})["session"]
    a1 = post("/explore/step", {"session": sid, "snapshot": SNAP})
    a2 = post("/explore/step", {"session": sid, "snapshot": SNAP, "result": {"desc": "click 'x'"}})
    a3 = post("/explore/step", {"session": sid, "snapshot": SNAP, "result": {"desc": "click 'x'"}})
    a4 = post("/explore/step", {"session": sid, "snapshot": SNAP})
    assert [a["action"] for a in (a1, a2, a3, a4)] == ["click", "click", "done", "done"]
    assert a3["reason"] == "action limit reached" and len(calls) == 2


class _FakePage:
    url = "https://s.com/"

    def __init__(self, elements):
        self.elements = elements
        self.context = self

    def on(self, *a):
        pass

    def evaluate(self, js, arg=None):
        return {"url": self.url, "title": "t", "elements": list(self.elements)}

    def go_back(self, **k):
        pass

    def wait_for_load_state(self, *a, **k):
        pass


@pytest.mark.parametrize("elements", [[{"id": 0, "tag": "a", "text": "x", "href": "https://s.com/x"}], []])
def test_r07_playwright_loop_counts_refusals_and_empty_pages(monkeypatch, elements):
    import capture.playwright_explorer as pe
    monkeypatch.setattr(pe, "pause", lambda *a: None)
    calls = []
    fake = _FakeExplorer(_FakePage(elements), "https://s.com/")
    ex = LLMExplorer(fake, decide=lambda p: calls.append(p) or {"action": "click", "element": 999, "text": "",
                                                                  "reason": ""}, max_steps=3, log=lambda *a: None)
    assert ex.run()["steps"] == 3
    assert len(calls) == (3 if elements else 0)


# ------------------------------------------------------------------ R08

@pytest.mark.parametrize("host,expected", [
    ("www.example.co.uk", "example.co.uk"), ("example.co.uk", "example.co.uk"), ("a.b.example.com.br", "example.com.br"),
    ("shop.example.com.au", "example.com.au"), ("www.example.co.jp", "example.co.jp"), ("x.y.gov.uk", "y.gov.uk"),
    ("en.wikipedia.org", "wikipedia.org"), ("anilist.co", "anilist.co"), ("localhost", "localhost"),
    ("127.0.0.1", "127.0.0.1"), ("10.0.0.5", "10.0.0.5"), ("::1", "::1"), ("https://www.nytimes.com/x", "nytimes.com"),
    ("http://127.0.0.1:8000/a", "127.0.0.1"), ("https://user.github.io/p", "user.github.io"), ("co.uk", "co.uk"),
])
def test_r08_base_domain(host, expected):
    assert base_domain(host) == expected


def test_r08_scope_and_single_implementation():
    import cli
    assert cli.base_domain is base_domain
    assert ExploreState("https://www.example.co.uk/").domain == "example.co.uk"
    d = ExploreState("https://example.com.br/").domain
    assert in_site("https://api.example.com.br/x", d) and not in_site("https://other.com.br/x", d)
    assert not in_site("https://evil.co.uk/", ExploreState("https://example.co.uk").domain)
    assert ExploreState("http://127.0.0.1:8000/").domain == "127.0.0.1"
    assert in_site("http://127.0.0.1:8000/api", "127.0.0.1") and not in_site("http://127.0.0.2/", "127.0.0.1")


# ------------------------------------------------------------------ R11

def test_r11_same_second_jobs_do_not_collide(monkeypatch, tmp_path):
    from datetime import datetime as real_dt

    class Frozen(real_dt):
        @classmethod
        def now(cls, tz=None):
            return real_dt(2026, 12, 21, 12, 0, 0)

    monkeypatch.setattr(serve, "datetime", Frozen)
    monkeypatch.setattr(serve, "run_job", lambda job, body: None)
    monkeypatch.setattr(serve, "JOBS", {})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        har = json.dumps({"log": {"entries": []}}).encode()
        jids = []
        for _ in range(2):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/analyze?site=https://a.com/",
                                         har, {"content-type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                jids.append(json.loads(r.read())["job"])
    finally:
        srv.shutdown()
        srv.server_close()
    a, b = (serve.JOBS[j] for j in jids)
    assert a["har"] != b["har"] and a["out"] != b["out"]
    assert jids[0] in a["har"] and jids[0] in a["out"]


# ------------------------------------------------------------------ novelty pre-filter

def test_novelty_drops_links_to_visited_templates():
    x = ExploreState("https://news.example.com/")
    links = [{"id": i, "tag": "a", "text": t, "href": "https://news.example.com" + h}
             for i, (t, h) in enumerate([("s202", "/story/202"), ("s303", "/story/303"), ("about", "/about"),
                                         ("top", "/story/101#comments")])]
    first = x.filter({"url": "https://news.example.com/", "title": "", "elements": links})
    assert len(first["elements"]) == 4                      # nothing visited yet
    on_story = x.filter({"url": "https://news.example.com/story/101", "title": "", "elements": links})
    assert [e["text"] for e in on_story["elements"]] == ["about", "top"]   # in-page anchor kept
    # nothing else left → a few repeated links are still offered
    only = x.filter({"url": "https://news.example.com/story/101", "title": "",
                     "elements": [{"id": i, "tag": "a", "text": f"s{i}", "href": f"https://news.example.com/story/{500 + i}"}
                                  for i in range(6)]})
    assert 1 <= len(only["elements"]) <= 3
