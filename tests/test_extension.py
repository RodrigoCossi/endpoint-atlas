"""The real Endpoint Atlas recorder extension, loaded into Chromium, recording the demo site;
and `endpoint-atlas serve` receiving its HAR."""
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
import yaml

import cli
import serve
from tests.fixtures.demo_site import serve as demo_serve

pytestmark = pytest.mark.browser
EXT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "extension")


def record_with_extension(tmp_path, url):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(tmp_path / "profile"), channel="chromium", headless=True,
            args=[f"--disable-extensions-except={EXT}", f"--load-extension={EXT}"])
        try:
            sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker")
            page = ctx.new_page()
            page.goto(url + "/")
            tab_id = sw.evaluate(f"""async () => (await chrome.tabs.query({{}}))
                                     .find(t => (t.url || '').startsWith({json.dumps(url)})).id""")
            st = sw.evaluate(f"endpointAtlas.start({tab_id}, {{reload: true}})")
            assert st["state"] == "recording"
            page.wait_for_timeout(2500)          # reload: REST, GraphQL, gRPC-web, WebSocket
            page.goto(url + "/story/202")
            page.wait_for_timeout(2500)
            st = sw.evaluate("endpointAtlas.stop()")
            assert st["state"] == "stopped" and st["requests"] > 5 and st["frames"] >= 4, st
            har_text = sw.evaluate("endpointAtlas.harText()")
        finally:
            ctx.close()
    har = tmp_path / "ext.har"
    har.write_text(har_text)
    return har


def test_extension_records_everything(tmp_path):
    url, srv = demo_serve()
    try:
        har = record_with_extension(tmp_path, url)
    finally:
        srv.shutdown()

    raw = json.loads(har.read_text())
    entries = raw["log"]["entries"]
    assert raw["log"]["creator"]["name"] == "Endpoint Atlas recorder"
    ws = [e for e in entries if e.get("_resourceType") == "websocket"]
    assert ws and any(m["type"] == "send" for m in ws[0]["_webSocketMessages"])
    grpc = next(e for e in entries if "/grpc/" in e["request"]["url"])
    assert grpc["request"]["postData"]["_encoding"] == "base64"   # binary bytes preserved
    me = next(e for e in entries if e["request"]["url"].endswith("/api/v1/me"))
    assert me["response"]["status"] == 401                         # no session: correct

    out = tmp_path / "out"
    res = cli.analyze(str(har), str(out), introspect=False, log=lambda *a: None, domain="127.0.0.1")
    doc = yaml.safe_load(open(next(w for w in res["written"] if "openapi-" in w)))
    assert "/api/v1/stories/{storyId}" in doc["paths"]
    sdl = open(out / next(d for d in os.listdir(out) if d.startswith("graphql-")) / "schema.partial.graphql").read()
    assert "feed(first: Int!): [Story]" in sdl
    asyncapi = yaml.safe_load(open(out / "asyncapi-127.0.0.1.yaml"))
    assert {"ListenSent", "PingSent", "Message", "Pong"} <= set(asyncapi["components"]["messages"])
    proto = open(out / "grpc-127.0.0.1.proto").read()
    assert "int64 field_3 = 3;  // e.g. 300" in proto
    for secret in ("tok_ABC123456789", "tok_WS987654321", "wstok_55554444333", "st_11112222333"):
        for w in res["written"]:
            assert secret not in open(w, errors="replace").read(), (secret, w)


# ---------------------------------------------------------------- Endpoint Atlas serve


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(serve, "CAPTURES", str(tmp_path / "captures"))
    monkeypatch.setattr(serve, "OUT_ROOT", str(tmp_path / "out"))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _post(url, data: bytes, headers=None):
    req = urllib.request.Request(url, data=data, method="POST", headers=headers or {})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_serve_analyzes_and_rejects_websites(server, tmp_path):
    from tests.fixtures.builders import entry, har
    h = har([entry("https://api.example.com/v1/items/1", resp_body={"id": 1, "name": "a"},
                   req_headers={"Cookie": "sid=s3cr3t_cookie_123"}),
             entry("https://api.example.com/v1/items/2", resp_body={"id": 2, "name": "b"})])
    body = json.dumps(h).encode()

    code, _ = _post(server + "/analyze?site=https://api.example.com", body, {"Origin": "https://evil.example"})
    assert code == 403
    code, _ = _post(server + "/analyze", b"not json", {"Origin": "chrome-extension://abc"})
    assert code == 400

    code, resp = _post(server + "/analyze?site=https://www.example.com&llm=0", body,
                       {"Origin": "chrome-extension://abc", "content-type": "application/json"})
    assert code == 202
    job = json.loads(resp)["job"]
    for _ in range(100):
        st = json.loads(urllib.request.urlopen(f"{server}/jobs/{job}.json").read())
        if st["state"] != "running":
            break
        time.sleep(0.1)
    assert st["state"] == "done", st
    report = urllib.request.urlopen(server + st["report"]).read().decode()
    assert "/v1/items/{itemId}" in report and "s3cr3t_cookie_123" not in report

    cap = next((tmp_path / "captures").iterdir())
    assert oct(cap.stat().st_mode & 0o777) == "0o600"
    # nothing outside the job folder
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(f"{server}/reports/{job}/../../etc/passwd")


def test_extension_explore_button(tmp_path, monkeypatch):
    """"Explore with Claude" button: the extension observes and clicks in the tab; serve decides and validates."""
    import re as _re
    import socket
    from playwright.sync_api import sync_playwright

    from tests.fixtures.demo_site import Handler as Demo

    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", serve.PORT)) == 0:
            pytest.skip("port 8765 in use (Endpoint Atlas serve running?)")

    prompts = []

    def find(prompt, text):
        m = _re.search(rf"^(\d+) \| [^|]+ \| {_re.escape(text)}", prompt, _re.M)
        return int(m.group(1)) if m else -1

    script = [
        lambda p: {"action": "search", "element": find(p, "Search stories"), "text": "climate", "reason": "search"},
        lambda p: {"action": "click", "element": 999, "text": "", "reason": "nonexistent"},
        lambda p: {"action": "click", "element": find(p, "Show More"), "text": "", "reason": "more"},
        lambda p: {"action": "click", "element": find(p, "b"), "text": "", "reason": "detail"},
        lambda p: {"action": "done", "element": -1, "text": "", "reason": "end of script"},
    ]

    def decide(prompt):
        prompts.append(prompt)
        return script[min(len(prompts), len(script)) - 1](prompt)

    monkeypatch.setattr(serve, "EXPLORE_DECIDE", decide)
    api = ThreadingHTTPServer(("127.0.0.1", serve.PORT), serve.Handler)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    url, demo = demo_serve()
    Demo.visited.clear()
    try:
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                str(tmp_path / "profile"), channel="chromium", headless=True,
                viewport={"width": 1280, "height": 900},
                args=[f"--disable-extensions-except={EXT}", f"--load-extension={EXT}"])
            try:
                sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker")
                page = ctx.new_page()
                page.goto(url + "/")
                tab = sw.evaluate(f"""async () => (await chrome.tabs.query({{}}))
                                      .find(t => (t.url || '').startsWith({json.dumps(url)})).id""")
                sw.evaluate(f"endpointAtlas.start({tab}, {{reload: false}})")
                sw.evaluate("endpointAtlas.startExplore({steps: 10, goal: ''})")
                st = None
                for _ in range(120):
                    st = sw.evaluate("endpointAtlas.status()")
                    if not st["explore"]["running"]:
                        break
                    time.sleep(0.5)
                assert st["explore"]["finished"] == "end of script", st["explore"]
                assert not st["explore"]["error"]
                sw.evaluate("endpointAtlas.stop()")
                har = json.loads(sw.evaluate("endpointAtlas.harText()"))
            finally:
                ctx.close()
    finally:
        demo.shutdown()
        api.shutdown()
        api.server_close()

    urls = [e["request"]["url"] for e in har["log"]["entries"]]
    assert any("/api/v1/search?q=climate" in u for u in urls), urls
    assert any("/api/v1/feed" in u for u in urls)
    assert "/story/202" in Demo.visited
    assert "/api/v1/danger" not in Demo.visited and "/logout" not in Demo.visited
    for banned in ("Delete account", "Log out", "example.org"):
        assert banned not in prompts[0]
    for p_ in prompts:   # account data from /api/v1/viewer never reaches the model
        assert "demo_viewer" not in p_ and "Demo Viewer" not in p_, p_
    assert any("[you]" in p_ for p_ in prompts)
    # the refusal of id 999 and the search result appear in the history sent to "Claude"
    assert "refused: element 999" in prompts[2]
    assert _re.search(r"search 'climate' → [1-9] new", prompts[-1]), prompts[-1]
