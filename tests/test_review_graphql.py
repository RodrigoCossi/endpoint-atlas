"""Regression tests for code review 2026-12-21: R04, R12 and the GraphQL parts of R01.

All data is synthetic; network access is replaced by mocks.
"""
import io
import json
import os
from urllib.parse import quote, urlencode

import pytest

from core.plugin import dispatch
from plugins import graphql as gqlmod
from plugins.gql_lang import parse_sdl
from plugins.graphql import (
    CapturedOp,
    GraphQLPlugin,
    SchemaBuilder,
    extract_ops,
    is_graphql,
    mask_query_literals,
)
from plugins.rest import RestPlugin
from tests.fixtures.builders import entry, har

FAKE_PW = "Sample-Pw-4417"
FAKE_KEY = "fakeKeyQ9x"

# ---------------------------------------------------------------- R04 classification


def _rest_search():
    return entry("https://example.test/search?query=hello",
                 resp_body={"results": [{"title": "Hello", "id": 1}], "total": 1})


def test_r04_rest_search_with_query_param_stays_rest():
    e = _rest_search()
    assert not is_graphql(e)
    calls = []
    gql = GraphQLPlugin(introspect=True, post=lambda *a: calls.append(a) or {})
    rest = RestPlugin()
    claimed = dispatch([e], [gql, rest])
    assert claimed["rest"] == [e] and claimed["graphql"] == []
    assert calls == [], "a false positive must never trigger introspection"


def test_r04_other_rest_lookalikes_stay_rest():
    # Plain words in `query`, `operationName` alone, response without data/errors.
    assert not is_graphql(entry("https://example.test/api/find", "POST",
                                req_body={"query": "red shoes"}, resp_body={"items": []}))
    assert not is_graphql(entry("https://example.test/api/log", "POST",
                                req_body={"operationName": "checkout"}, resp_body={"ok": True}))
    assert not is_graphql(entry("https://example.test/search?query=hello&operationName=x",
                                resp_body={"data": []}))


def test_r04_no_introspection_through_real_transport(monkeypatch, tmp_path):
    """End to end via cli.analyze with the HTTP layer mocked: nothing must be sent."""
    import cli

    sent = []

    def fake_urlopen(req, *a, **k):
        sent.append(req.full_url)
        return io.BytesIO(b'{"data": null}')

    monkeypatch.setattr(gqlmod.urllib.request, "urlopen", fake_urlopen)
    p = tmp_path / "c.har"
    p.write_text(json.dumps(har([_rest_search()])))
    cli.analyze(str(p), str(tmp_path / "out"), introspect=True, log=lambda *_: None)
    assert sent == []
    yaml_text = "".join(open(os.path.join(dp, f)).read() for dp, _, fs in os.walk(tmp_path / "out")
                        for f in fs if f.endswith((".yaml", ".yml")))
    assert "/search" in yaml_text
    assert not any(d.startswith("graphql-") for d in os.listdir(tmp_path / "out"))


def test_r04_valid_graphql_still_detected():
    # GET with a real document
    assert is_graphql(entry("https://example.test/api?query=" + quote("{ viewer { id } }"),
                            resp_body={"data": {"viewer": {"id": "1"}}}))
    # POST with a real document, at a path without any hint
    assert is_graphql(entry("https://example.test/api", "POST",
                            req_body={"query": "query Q { a }"}, resp_body={"data": {"a": 1}}))
    # batched
    assert is_graphql(entry("https://example.test/api", "POST",
                            req_body=[{"query": "{ a }"}, {"query": "{ b }"}],
                            resp_body=[{"data": {"a": 1}}, {"data": {"b": 2}}]))
    # persisted (APQ) GET and POST, without any query text
    ext = quote(json.dumps({"persistedQuery": {"version": 1, "sha256Hash": "ab12"}}))
    assert is_graphql(entry(f"https://example.test/q?operationName=Home&extensions={ext}",
                            resp_body={"data": {}}))
    assert is_graphql(entry("https://example.test/q", "POST",
                            req_body={"extensions": {"persistedQuery": {"version": 1, "sha256Hash": "ab12"}}},
                            resp_body={"data": {}}))
    # operationName + variables in a JSON body (Twitch-style)
    assert is_graphql(entry("https://example.test/q", "POST",
                            req_body={"operationName": "Home", "variables": {}}, resp_body={"data": {}}))
    # path hint + GraphQL response envelope
    assert is_graphql(entry("https://example.test/gql", "POST", req_body={"x": 1},
                            resp_body={"errors": [{"message": "bad"}]}))


# ---------------------------------------------------------------- R01 GraphQL redaction


def test_r01_mask_query_literals_unit():
    q = ('mutation L($apiKey: String = "%s") { login(user: "bob", password: "%s", '
         'input: {sessionToken: """%s""", tokens: ["%s", "%s"], note: "keep"}) { ok } }'
         % (FAKE_KEY, FAKE_PW, FAKE_PW, FAKE_PW, FAKE_KEY))
    m = mask_query_literals(q)
    assert FAKE_PW not in m and FAKE_KEY not in m
    assert '"bob"' in m and '"keep"' in m and 'password: "***"' in m
    from plugins.gql_lang import parse
    parse(m)  # still valid GraphQL
    # regex fallback for text that does not tokenize
    bad = 'query { login(password: "%s") ` }' % FAKE_PW
    assert FAKE_PW not in mask_query_literals(bad)


def _analyze(tmp_path, entries, monkeypatch):
    import cli

    monkeypatch.setattr(gqlmod.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    p = tmp_path / "c.har"
    p.write_text(json.dumps(har(entries)))
    out = tmp_path / "out"
    cli.analyze(str(p), str(out), introspect=False, log=lambda *_: None)
    blobs = {}
    for dp, _, fs in os.walk(out):
        for f in fs:
            if f.endswith((".json", ".graphql", ".html", ".yaml")):
                blobs[os.path.join(dp, f)] = open(os.path.join(dp, f), encoding="utf-8").read()
    return blobs


def test_r01_json_encoded_get_variables_masked(tmp_path, monkeypatch):
    q = "query Login($user: String, $password: String) { login(user: $user, password: $password) { ok } }"
    url = "https://example.test/graphql?" + urlencode({
        "query": q, "variables": json.dumps({"user": "bob", "password": FAKE_PW})})
    e = entry(url, resp_body={"data": {"login": {"ok": True}}})
    (op,) = extract_ops(e)
    assert op.variables == {"user": "bob", "password": "***"}
    blobs = _analyze(tmp_path, [e], monkeypatch)
    ops_json = next(v for k, v in blobs.items() if k.endswith("operations.json"))
    assert '"bob"' in ops_json
    leaks = [k for k, v in blobs.items() if FAKE_PW in v]
    assert leaks == []


def test_r01_inline_literal_credentials_masked(tmp_path, monkeypatch):
    q = 'mutation { login(user: "bob", password: "%s", apiKey: "%s") { ok } }' % (FAKE_PW, FAKE_KEY)
    e = entry("https://example.test/graphql", "POST", req_body={"query": q},
              resp_body={"data": {"login": {"ok": True}}})
    blobs = _analyze(tmp_path, [e], monkeypatch)
    assert any(k.endswith("operations.json") for k in blobs)
    assert any(k.endswith("report.html") for k in blobs)
    leaks = [k for k, v in blobs.items() if FAKE_PW in v or FAKE_KEY in v]
    assert leaks == []
    ops_json = next(v for k, v in blobs.items() if k.endswith("operations.json"))
    assert 'user: \\"bob\\"' in ops_json


# ---------------------------------------------------------------- R12 polymorphic response-only


def _resp_op(data, name="Pet"):
    return CapturedOp("https://example.test/gql", name, None, "h", None, {"data": data}, 200)


def test_r12_response_only_union_single_field():
    b = SchemaBuilder()
    b.add_response_only(_resp_op({"pet": {"__typename": "Dog", "name": "Rex"}}))
    b.add_response_only(_resp_op({"pet": {"__typename": "Cat", "name": "Tom"}}))
    sdl = b.to_sdl()
    assert "pet: PetUnion" in sdl
    assert "union PetUnion = Cat | Dog" in sdl
    assert "type Dog {" in sdl and "type Cat {" in sdl
    parse_sdl(sdl)


def test_r12_response_only_union_keeps_list_shape():
    b = SchemaBuilder()
    b.add_response_only(_resp_op({"pets": [{"__typename": "Dog", "name": "Rex"}]}))
    b.add_response_only(_resp_op({"pets": [{"__typename": "Cat", "name": "Tom"}]}))
    b.add_response_only(_resp_op({"pets": [{"__typename": "Bird", "name": "Tweety"}]}))
    sdl = b.to_sdl()
    assert "pets: [PetsUnion]" in sdl
    assert "union PetsUnion = Bird | Cat | Dog" in sdl
    parse_sdl(sdl)


def test_r12_response_only_single_type_unchanged():
    b = SchemaBuilder()
    b.add_response_only(_resp_op({"pet": {"__typename": "Dog", "name": "Rex"}}))
    b.add_response_only(_resp_op({"pet": {"__typename": "Dog", "name": "Fido"}}))
    b.add_response_only(_resp_op({"owner": {"name": "Ann"}}))
    sdl = b.to_sdl()
    assert "pet: Dog" in sdl and "Union" not in sdl and "owner: Owner" in sdl
    parse_sdl(sdl)


def test_parse_sdl_rejects_broken_sdl():
    with pytest.raises(Exception):
        parse_sdl("type Query {\n  pet: PetUnion\n}\n")  # undefined type
    with pytest.raises(Exception):
        parse_sdl("type Query { pet: }")
