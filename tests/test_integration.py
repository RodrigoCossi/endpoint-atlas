"""End to end with a real browser (headless Chromium) against a local site.

Runs with the rest of the suite; skip with `pytest -m "not browser"` if Chromium is not installed.
"""
import json
import os

import pytest
import yaml
from openapi_spec_validator import validate

import cli
from capture.playwright_explorer import capture
from tests.fixtures.demo_site import Handler, serve

pytestmark = pytest.mark.browser


def test_capture_and_analyze_local_site(tmp_path):
    url, srv = serve()
    Handler.visited.clear()
    try:
        profile = {"start": url, "steps": [
            {"goto": "/"},
            {"scroll": 1},
            {"follow_links": {"pattern": r"/(story|secret)/\d+$", "max": 4, "scroll": 1}},
            {"goto": "/secret/2"},
            {"goto": "/"},
            {"pause": [2, 2]},
        ]}
        har = str(tmp_path / "demo.har")
        result = capture(url, har, profile, log=lambda *a: None)
    finally:
        srv.shutdown()

    assert result["blocked"] is None
    # robots.txt: no /secret page was visited
    assert not any(p.startswith("/secret") for p in Handler.visited)

    out = tmp_path / "out"
    res = cli.analyze(har, str(out), introspect=True, log=lambda *a: None, domain="127.0.0.1")
    host = os.path.basename(next(w for w in res["written"] if "openapi-" in w))
    doc = yaml.safe_load(open(out / host))
    validate(doc)
    op = doc["paths"]["/api/v1/stories/{storyId}"]["get"]
    assert op["security"] == [{"bearerAuth": []}]
    sch = op["responses"]["200"]["content"]["application/json"]["schema"]
    assert sch["properties"]["published"]["format"] == "date-time"

    gql_dir = next(d for d in os.listdir(out) if d.startswith("graphql-"))
    sdl = open(out / gql_dir / "schema.partial.graphql").read()
    assert "introspection refused" in sdl
    assert "feed(first: Int!): [Story]" in sdl
    assert "trending: [Story]  # ← from response" in sdl
    persisted = json.load(open(out / gql_dir / "persisted_queries.json"))
    assert persisted[0]["operationName"] == "Trending"

    # WebSocket: frames saved next to the HAR, turned into AsyncAPI, secrets masked
    assert result["ws"] and os.path.exists(result["ws"])
    ws_doc = yaml.safe_load(open(out / "asyncapi-127.0.0.1.yaml"))
    ch = ws_doc["channels"]["/ws"]
    sent = {r["$ref"].rsplit("/", 1)[1] for r in ch["publish"]["message"]["oneOf"]}
    got = {r["$ref"].rsplit("/", 1)[1] for r in ch["subscribe"]["message"]["oneOf"]}
    assert sent == {"ListenSent", "PingSent"} and got == {"Response", "Message", "Pong"}
    assert ws_doc["components"]["messages"]["Message"]["summary"].endswith("type = MESSAGE")
    assert set(ch["bindings"]["ws"]["query"]["properties"]) == {"client_id", "session_token"}

    # gRPC-web: request bytes recovered from .bodies.json (the HAR corrupts them); .proto compiles
    proto = open(out / "grpc-127.0.0.1.proto").read()
    assert "rpc GetStory (GetStoryRequest) returns (GetStoryResponse);" in proto
    assert "int64 field_3 = 3;  // e.g. 300" in proto
    assert "repeated string field_4 = 4;" in proto and "double field_5 = 5;" in proto

    report = open(out / "report.html").read()
    assert "WebSocket" in report and "gRPC" in report
    for secret in ("tok_WS987654321", "wstok_55554444333", "st_11112222333"):
        for w in res["written"]:
            assert secret not in open(w, errors="replace").read(), (secret, w)
    assert "Trending" in report and "/api/v1/stories/{storyId}" in report
    assert "tok_ABC123456789" not in report


def test_logged_in_capture_reuses_saved_session(tmp_path):
    """'endpoint-atlas login' saves cookies; capture --state sends them; output has neither the cookie nor the account e-mail."""
    from capture.session import load_state, write_state

    url, srv = serve()
    host = url.split("//")[1].split(":")[0]
    state = write_state({"cookies": [{"name": "sid", "value": "sess_XYZ98765432", "domain": host,
                                      "path": "/", "expires": -1, "httpOnly": True, "secure": False,
                                      "sameSite": "Lax"}], "origins": []},
                        str(tmp_path / "state" / "demo.json"))
    assert oct(os.stat(state).st_mode & 0o777) == "0o600"
    try:
        har = str(tmp_path / "logged.har")
        capture(url, har, {"start": url, "steps": [{"goto": "/"}, {"scroll": 1}]},
                log=lambda *a: None, state=load_state(state))
    finally:
        srv.shutdown()

    out = tmp_path / "out"
    res = cli.analyze(har, str(out), introspect=False, log=lambda *a: None, domain="127.0.0.1")
    spec = next(w for w in res["written"] if "openapi-" in w)
    doc = yaml.safe_load(open(spec))
    me = doc["paths"]["/api/v1/me"]["get"]["responses"]
    assert "200" in me, "the saved session was not used"
    for w in res["written"]:
        if os.path.isfile(w):
            text = open(w, errors="replace").read()
            assert "sess_XYZ98765432" not in text, w
            assert "ana.silva@corp.example" not in text, w


def test_llm_explorer_safety_and_actions(tmp_path):
    """LLM explorer with a scripted 'Claude': what reaches the model and what gets executed."""
    import re as _re
    prompts = []

    def find(prompt, text):
        m = _re.search(rf"^(\d+) \| [^|]+ \| {_re.escape(text)}", prompt, _re.M)
        return int(m.group(1)) if m else -1

    script = [
        lambda p: {"action": "search", "element": find(p, "Search stories"), "text": "climate", "reason": "r"},
        lambda p: {"action": "click", "element": find(p, "Show More"), "text": "", "reason": "r"},
        lambda p: {"action": "click", "element": 999, "text": "", "reason": "nonexistent"},
        lambda p: {"action": "click", "element": find(p, "b"), "text": "", "reason": "r"},
        lambda p: {"action": "done", "element": -1, "text": "", "reason": "end"},
    ]

    def decide(prompt):
        prompts.append(prompt)
        return script[len(prompts) - 1](prompt)

    url, srv = serve()
    Handler.visited.clear()
    lines = []
    try:
        har = str(tmp_path / "explore.har")
        capture(url, har, {}, log=lines.append, explore=10, llm_decide=decide)
    finally:
        srv.shutdown()

    first = prompts[0]
    for banned in ("Delete account", "Log out", "segredo", "example.org", "Elsewhere"):
        assert banned not in first, banned
    assert "search-field" in first
    for p_ in prompts:   # account data from /api/v1/viewer never reaches the model
        assert "demo_viewer" not in p_ and "Demo Viewer" not in p_
    assert any("[you]" in p_ for p_ in prompts)
    log = "\n".join(lines)
    assert "search 'climate'" in log and "click 'Show More'" in log
    assert "refused: element 999" in log
    assert "/story/202" in log
    assert "/api/v1/danger" not in Handler.visited and "/logout" not in Handler.visited
    urls = [e["request"]["url"] for e in json.load(open(har))["log"]["entries"]]
    assert any("/api/v1/search?q=climate" in u for u in urls)
    assert any("/api/v1/feed" in u for u in urls)
    assert "+1 endpoints" in log or "+2 endpoints" in log   # the search revealed a new endpoint
    assert "Endpoints seen so far" in prompts[1] and "/api/v1/search" in prompts[1]
