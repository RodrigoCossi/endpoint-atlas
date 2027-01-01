"""`endpoint-atlas ask`: the menu built from a capture, the rules on each call, and the loop (scripted model)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

import cli
from llm import ask
from llm.ask import AskSession, Refused, http_send, keep_fields, outline
from tests.fixtures.builders import entry, har

TOKEN = "Bearer tok_ABC123456789xyz"
QUERY = "query Menu($city: String!, $first: Int!) { menu(city: $city, first: $first) { name price } }"


def step(status="call", calls=(), **kw):
    return {"status": status, "calls": list(calls), "answer": "", "columns": [], "rows": [], "sources": [],
            "missing": "", **kw}


def call(endpoint, keep=(), **params):
    return {"endpoint": endpoint, "keep": list(keep), "params": [{"name": k, "value": v} for k, v in params.items()]}


def gql(query, **kw):
    return entry("https://api.x.com/graphql", "POST", req_body={"query": query, **kw},
                 resp_body={"data": {"menu": [{"name": "Burrito", "price": 9.5}]}})


def session(tmp_path, entries, **kw):
    p = tmp_path / "a.har"
    p.write_text(json.dumps(har(entries)))
    kw.setdefault("send", lambda *a: (200, "{}"))
    return AskSession(str(p), delay=0, log=lambda *a: None, **kw)


def stores():
    return [entry(f"https://api.x.com/v1/stores/{i}?lang=en&api_key=k3y_SECRET98765", req_headers={
        "Authorization": TOKEN, ":authority": "api.x.com", "Accept-Encoding": "br"},
        resp_body={"id": i, "city": "Madrid", "menu": [{"name": "Burrito", "price": 9.5}]}) for i in (11, 12)]


def test_menu_has_only_reads(tmp_path):
    s = session(tmp_path, stores() + [
        entry("https://api.x.com/v1/cart/add?id=1", resp_body={"ok": True}),
        entry("https://api.x.com/v1/stores/11", "DELETE", resp_body={"ok": True}),
        entry("https://api.x.com/v1/broken", status=500, resp_body={"e": 1}),
        gql(QUERY, operationName="Menu", variables={"city": "Madrid", "first": 5}),
        gql("mutation Order { order { id } }", operationName="Order"),
        gql("query A { a } mutation B { b }", operationName="A"),
        entry("https://api.x.com/graphql", "POST", resp_body={"data": {"a": 1}}, req_body={
            "operationName": "Hashed", "extensions": {"persistedQuery": {"version": 1, "sha256Hash": "ab" * 32}}}),
    ])
    assert [t.label for t in s.tools.values()] == [
        "GET api.x.com/v1/stores/{storeId}", "GraphQL query Menu at api.x.com/graphql"]
    prompt = s.prompt("q", False)
    assert "path storeId (seen: 11, 12)" in prompt and "query api_key (locked)" in prompt
    assert "menu[].price: 9.5" in prompt
    assert "tok_ABC" not in prompt and "k3y_SECRET" not in prompt


def test_build_changes_parameters_and_keeps_credentials(tmp_path):
    sent = []
    s = session(tmp_path, stores(), send=lambda *a: sent.append(a) or (200, '{"menu": []}'))
    res = s.call(call("e1", storeId="7/../../admin?x=1", lang="es"))
    method, url, headers, body = sent[0]
    assert (method, body) == ("GET", None)
    assert url == ("https://api.x.com/v1/stores/7%2F..%2F..%2Fadmin%3Fx%3D1"
                   "?lang=es&api_key=k3y_SECRET98765")
    assert headers == {"Authorization": TOKEN}   # no pseudo-headers, no compression
    assert "k3y_SECRET" not in json.dumps(res)


@pytest.mark.parametrize("bad, why", [
    (call("e9"), "unknown endpoint"), (call("e1", admin="1"), "no parameter"),
    (call("e1", api_key="x"), "locked"), (call("e1", storeId=".."), "invalid value"),
    (call("e1", storeId="delete"), "looks like an action"),
])
def test_refused_calls_never_reach_the_network(tmp_path, bad, why):
    s = session(tmp_path, stores(), send=lambda *a: pytest.fail("sent"))
    assert why in s.call(bad)["error"]


def test_robots(tmp_path):
    s = session(tmp_path, stores(), robots_allowed=lambda url: False, send=lambda *a: pytest.fail("sent"))
    assert "robots.txt" in s.call(call("e1"))["error"]


def test_graphql_variables_keep_their_type_and_query_text(tmp_path):
    sent = []
    s = session(tmp_path, [gql(QUERY, operationName="Menu", variables={"city": "Madrid", "first": 5})],
                send=lambda *a: sent.append(a) or (200, '{"data": {}}'))
    s.call(call("e1", city="10", first="3"))
    assert json.loads(sent[0][3]) == {"query": QUERY, "operationName": "Menu", "variables": {"city": "10", "first": 3}}
    with pytest.raises(Refused, match="wrong type"):
        s.build(call("e1", first="many"))


def test_response_secrets_are_masked_before_the_model(tmp_path):
    body = json.dumps({"access_token": "abc12345xyz", "echo": "tok_ABC123456789xyz", "price": 3})
    s = session(tmp_path, stores(), send=lambda *a: (200, body))
    s.turns.append(s.call(call("e1")))
    prompt = s.prompt("q", False)
    assert "abc12345xyz" not in prompt and "tok_ABC" not in prompt and '"price":3' in prompt


def test_cache_limit_and_stop_on_refusals(tmp_path):
    s = session(tmp_path, stores(), max_calls=2)
    for _ in range(3):
        s.call(call("e1", storeId="1"))
    assert s.sent == 1
    s.call(call("e1", storeId="2"))
    assert "limit of 2" in s.call(call("e1", storeId="3"))["error"]

    s = session(tmp_path, stores(), send=lambda *a: (429, ""), decide=lambda p: (
        step("answer", answer="Nothing.") if "last turn" in p else
        step(calls=[call("e1", storeId=str(i)) for i in range(9)])))
    res = s.run("q")
    assert res["calls"] == 3 and "3 calls in a row" in res["stopped"]


def test_loop_answers_and_flags_unseen_numbers(tmp_path):
    prices = {"11": 9.5, "12": 8.25}

    def send(method, url, headers, body):
        return 200, json.dumps({"price": prices[urlparse(url).path.rsplit("/", 1)[1]]})
    steps = iter([
        step(calls=[call("e1", storeId="11"), call("e1", storeId="12")]),
        step("answer", answer="The cheapest is 8.25.", columns=["Store", "Price"],
             rows=[["11", "€9.50"], ["12", "8,25 €"], ["13", "€7.77"]], sources=["r1", "r2", "r99"])])
    s = session(tmp_path, stores(), send=send, decide=lambda p: next(steps))
    res = s.run("price per store?")
    assert res["unverified"] == ["13", "€7.77"]
    assert [x["id"] for x in res["sources"]] == ["r1", "r2"]
    text = ask.format_result(res)
    assert "€9.50" in text and "⚠" in text


def test_no_endpoints(tmp_path):
    s = session(tmp_path, [entry("https://x.com/", resp_body="<p>", resp_mime="text/html")],
                decide=lambda p: pytest.fail("asked"))
    assert "no readable endpoint" in s.run("q")["answer"]


def test_keep_and_outline():
    data = {"items": [{"n": "a", "p": {"v": 1, "c": "EUR"}}, {"n": "b", "p": {"v": 2}}], "x": 1}
    assert keep_fields(data, ["items[].p.v"]) == {"items": [{"p": {"v": 1}}, {"p": {"v": 2}}]}
    assert keep_fields(data, ["items[].n", "x"]) == {"items": [{"n": "a"}, {"n": "b"}], "x": 1}
    assert keep_fields([{"a": 1, "b": 2}], ["[].a"]) == [{"a": 1}]
    assert keep_fields(data, ["items"]) == {"items": data["items"]}
    assert keep_fields(data, []) is data
    assert outline(data)[:2] == ['items[].n: "a"', "items[].p.v: 1"]


class _Site(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/old/1":
            self.send_response(302)
            self.send_header("location", "http://127.0.0.1:1/")
            self.end_headers()
            return
        ok = self.headers.get("authorization") == TOKEN
        data = json.dumps({"city": parse_qs(u.query).get("city", [""])[0], "price": 4}).encode()
        self.send_response(200 if ok and u.path != "/robots.txt" else 404)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def test_cli_end_to_end_over_http(tmp_path, monkeypatch, capsys):
    srv = HTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert http_send("GET", base + "/old/1", {}, None)[0] == 302   # not followed
        p = tmp_path / "s.har"
        p.write_text(json.dumps(har([entry(base + "/price?city=Madrid", req_headers={"Authorization": TOKEN},
                                           resp_body={"city": "Madrid", "price": 1})])))
        steps = iter([step(calls=[call("e1", city="São Paulo")]),
                      step("answer", answer="It costs 4.", sources=["r1"])])
        prompts = []
        monkeypatch.setattr("llm.client.ask_json", lambda system, user, *a, **k: prompts.append(user) or next(steps))
        cli.main(["ask", str(p), "price in São Paulo?", "--out", str(tmp_path / "out")])
    finally:
        srv.shutdown()
    assert '"city":"São Paulo","price":4' in prompts[1]
    assert "It costs 4." in capsys.readouterr().out
    assert json.loads((tmp_path / "out" / "answer.json").read_text())["calls"] == 1


def test_cli_rejects_a_target_that_is_neither_url_nor_har():
    with pytest.raises(SystemExit, match="neither a URL"):
        cli.main(["ask", "nope", "q"])


# A React Router `.data` response: [{"_1": 2}, key, value…], every number an index.
FLAT = [{"_1": 2}, "image", {"_3": 4, "_5": 6, "_7": 8, "_9": -5, "_10": 11}, "name", "nginx", "star_count", 21451,
        "tags", [4, 12], "logo", "access_token", "tok_in_flat_list_123", "web"]


def test_flat_list_responses_are_rebuilt_and_masked(tmp_path):
    assert ask.unflatten(FLAT) == {"image": {"name": "nginx", "star_count": 21451, "tags": ["nginx", "web"],
                                             "logo": None, "access_token": "tok_in_flat_list_123"}}
    for same in ([{"a": 1}, 2], [{"_1": 99}, "x"], [{"_1": 0}, "loop"], [], {"_1": 2}, [1, 2]):
        assert ask.unflatten(same) == same
    s = session(tmp_path, [entry("https://x.com/nginx.data", resp_body=FLAT)], send=lambda *a: (200, json.dumps(FLAT)))
    res = s.call(call("e1", keep=["image.star_count"]))
    assert res["data"] == {"image": {"star_count": 21451}}
    s.turns.append(s.call(call("e1")))
    assert "image.star_count: 21451" in s.prompt("q", False) and "tok_in_flat" not in s.prompt("q", False)


def test_a_cut_response_still_names_the_fields_past_the_cut(tmp_path):
    big = {**{f"filler{i}": "x" * 200 for i in range(150)}, "stats": {"stars": 7}}
    s = session(tmp_path, stores(), send=lambda *a: (200, json.dumps(big)))
    s.turns.append(s.call(call("e1")))
    prompt = s.prompt("q", False)
    assert "[cut:" in prompt and "stats.stars" in prompt
    assert s.call(call("e1", keep=["stats.stars"]))["data"] == {"stats": {"stars": 7}}


def test_keep_handles_keys_with_dots_and_reports_a_wrong_path(tmp_path):
    data = {"routes/_layout": {"data": {}}, "routes/_layout.[_].$id": {"data": {"repo": {"stars": 7, "tags": [{"n": 1, "z": 2}]}}}}
    base = "routes/_layout.[_].$id.data.repo"
    assert keep_fields(data, [f"{base}.stars", f"{base}.tags[].n"])["routes/_layout.[_].$id"] == {
        "data": {"repo": {"stars": 7, "tags": [{"n": 1}]}}}
    s = session(tmp_path, stores(), send=lambda *a: (200, json.dumps(data)))
    res = s.call(call("e1", keep=["repo.stars"]))
    assert "matched nothing" in res["error"] and f"{base}.stars" in res["error"]
