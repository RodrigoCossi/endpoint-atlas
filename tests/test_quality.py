"""Quality features: formats, enums, maps, discriminators, authentication, forms,
real examples, retemplating, GraphQL from responses, multiple HARs and OpenAPI validity."""
import json
import os
import pytest

import yaml
from openapi_spec_validator import validate

import cli
from core import schema as js
from core.har import load_masked
from llm.refine import apply_review
from plugins.graphql import GraphQLPlugin, SchemaBuilder, extract_ops
from plugins.rest import RestPlugin, find_discriminator
from tests.fixtures.builders import entry, har


# ---------------------------------------------------------------- schema

def test_string_formats():
    s = js.infer_many([{"at": "2026-12-20T10:00:00Z", "d": "2026-12-20", "u": "https://x.com/a",
                        "id": "550e8400-e29b-41d4-a716-446655440000", "m": "a@b.com", "ip": "10.0.0.1"}])
    p = s["properties"]
    assert [p[k]["format"] for k in ("at", "d", "u", "id", "m", "ip")] == \
        ["date-time", "date", "uri", "uuid", "email", "ipv4"]


def test_format_dropped_when_samples_disagree():
    s = js.infer_many(["2026-12-20", "yesterday"])
    assert "format" not in s


def test_enum_for_few_repeated_values():
    s = js.infer_many([{"kind": k} for k in ["article", "video", "article", "video", "article", "live"]])
    assert s["properties"]["kind"]["enum"] == ["article", "live", "video"]


def test_no_enum_for_free_text():
    s = js.infer_many([{"t": f"title {i}"} for i in range(8)])
    assert "enum" not in s["properties"]["t"]


def test_map_by_id_becomes_additional_properties():
    obj = {str(1000 + i): {"name": f"n{i}", "score": i} for i in range(10)}
    s = js.infer_many([obj])
    assert "properties" not in s and s["additionalProperties"]["properties"]["score"]["type"] == "integer"
    assert "Map keyed by ID" in s["description"]


def test_null_only_gets_description_and_no_internal_keys():
    s = js.infer_many([{"a": None}, {"a": None}])
    assert "Always null" in s["properties"]["a"]["description"]
    assert "x-n" not in json.dumps(s)


# ---------------------------------------------------------------- REST

def _wiki_like():
    out = []
    for action, resp in [("query", {"query": {"pages": [{"title": "A"}]}}),
                         ("parse", {"parse": {"text": "<p>x</p>"}}),
                         ("query", {"query": {"pages": []}})]:
        out.append(entry(f"https://w.org/w/api.php?action={action}&format=json", resp_body=resp))
    return out


def test_discriminator_detection():
    assert find_discriminator([{"action": "a", "x": "1"}, {"action": "b"}]) == "action"
    assert find_discriminator([{"page": "1"}, {"page": "2"}]) is None
    assert find_discriminator([{"action": "a"}, {"other": "b"}]) is None  # not present in all of them


def test_discriminated_endpoint_documents_variants():
    p = RestPlugin()
    p.ingest(_wiki_like())
    op = p.openapi_by_host()["w.org"]["paths"]["/w/api.php"]["get"]
    assert op["x-endpoint-atlas-discriminator"] == "action"
    values = {v["value"]: v["count"] for v in op["x-endpoint-atlas-variants"]}
    assert values == {"parse": 1, "query": 2}
    titles = {s["title"] for s in op["responses"]["200"]["content"]["application/json"]["schema"]["oneOf"]}
    assert titles == {"action=parse", "action=query"}


def test_security_schemes():
    ents = [entry("https://api.x.com/v1/me", req_headers={"Authorization": "Bearer abc12345678", "X-Api-Key": "k1234567890"},
                  resp_body={"id": 1})]
    p = RestPlugin()
    p.ingest([e for e in [__import__("core.har", fromlist=["mask_entry"]).mask_entry(x) for x in ents]])
    doc = p.openapi_by_host()["api.x.com"]
    schemes = doc["components"]["securitySchemes"]
    assert schemes["bearerAuth"] == {"type": "http", "scheme": "bearer"}
    assert schemes["xApiKey"]["in"] == "header"
    op = doc["paths"]["/v1/me"]["get"]
    assert {list(s)[0] for s in op["security"]} == {"bearerAuth", "xApiKey"}
    assert not any(x["in"] == "header" and x["name"] in ("authorization", "x-api-key")
                   for x in op.get("parameters", []))


def test_form_body_and_real_examples():
    e = entry("https://x.com/api/login", "POST", resp_body={"ok": True, "user": {"id": 7}})
    e["request"]["postData"] = {"mimeType": "application/x-www-form-urlencoded", "text": "user=bob&remember=1"}
    p = RestPlugin()
    p.ingest([e])
    op = p.openapi_by_host()["x.com"]["paths"]["/api/login"]["post"]
    form = op["requestBody"]["content"]["application/x-www-form-urlencoded"]
    assert set(form["schema"]["properties"]) == {"user", "remember"}
    assert form["example"] == {"user": "bob", "remember": "1"}
    assert op["responses"]["200"]["content"]["application/json"]["example"] == {"ok": True, "user": {"id": 7}}


def test_long_examples_are_trimmed():
    e = entry("https://x.com/api/list", resp_body={"items": [{"i": i} for i in range(50)]})
    p = RestPlugin()
    p.ingest([e])
    ex = p.openapi_by_host()["x.com"]["paths"]["/api/list"]["get"]["responses"]["200"]["content"][
        "application/json"]["example"]
    assert len(ex["items"]) == 3


def test_retemplate_only_when_paths_match():
    p = RestPlugin()
    p.ingest([entry("https://w.org/api/page/summary/API_(disambiguation)", resp_body={"t": "x"})])
    old = "/api/page/summary/API_(disambiguation)"
    assert not p.retemplate("w.org", "GET", old, "/api/page/other/{title}")
    assert p.retemplate("w.org", "GET", old, "/api/page/summary/{title}")
    assert "/api/page/summary/{title}" in p.openapi_by_host()["w.org"]["paths"]


def test_apply_review_uses_path_template_and_graphql_descriptions():
    rest = RestPlugin()
    rest.ingest([entry("https://w.org/api/page/summary/Foo_Bar", resp_body={"t": "x"})])
    gql = GraphQLPlugin(introspect=False)
    result = {"rest": [{"host": "w.org", "method": "GET", "path": "/api/page/summary/Foo_Bar",
                        "summary": "Summary", "description": "d", "path_template": "/api/page/summary/{title}",
                        "param_renames": []}],
              "graphql": [{"endpoint": "https://a.com/gql", "operation": "Home", "description": "Home page"}],
              "grouping_issues": []}
    log = apply_review(rest, result, gql)
    assert any("→ /api/page/summary/{title}" in line for line in log)
    op = rest.openapi_by_host()["w.org"]["paths"]["/api/page/summary/{title}"]["get"]
    assert op["summary"] == "Summary"
    assert gql.descriptions[("https://a.com/gql", "Home")] == "Home page"


# ---------------------------------------------------------------- GraphQL from responses

def test_response_only_reconstruction_for_persisted_queries():
    e = entry("https://a.com/gql", "POST",
              req_body={"operationName": "DirectoryPage_Game", "variables": {"slug": "chess"},
                        "extensions": {"persistedQuery": {"version": 1, "sha256Hash": "abc"}}},
              resp_body={"data": {"game": {"__typename": "Game", "id": "1", "name": "Chess",
                                           "streams": {"edges": [{"node": {"__typename": "Stream",
                                                                           "viewersCount": 10}}]}}}})
    (op,) = extract_ops(e)
    b = SchemaBuilder()
    assert b.add_response_only(op)
    sdl = b.to_sdl()
    assert "game: Game  # ← from response" in sdl
    assert "type Game {" in sdl and "viewersCount: Int" in sdl


def test_mutation_guess_by_operation_name():
    e = entry("https://a.com/gql", "POST",
              req_body={"operationName": "UpdateConsentMutation",
                        "extensions": {"persistedQuery": {"version": 1, "sha256Hash": "h"}}},
              resp_body={"data": {"updateConsent": {"ok": True}}})
    b = SchemaBuilder()
    b.add_response_only(extract_ops(e)[0])
    assert "type Mutation {" in b.to_sdl()


# ---------------------------------------------------------------- CLI and validity

def _write(tmp_path, name, entries):
    p = tmp_path / name
    p.write_text(json.dumps(har(entries)))
    return str(p)


def test_multiple_hars_share_secrets(tmp_path):
    tok = "Zt0k3n99887766"
    a = _write(tmp_path, "a.har", [entry("https://x.com/api/a", req_headers={"X-Session-Id": tok}, resp_body={"a": 1})])
    b = _write(tmp_path, "b.har", [entry("https://x.com/api/b", resp_body={"echo": f"sess {tok}"})])
    text = json.dumps(load_masked([a, b]))
    assert tok not in text


def test_generated_openapi_is_valid(tmp_path):
    ents = _wiki_like() + [
        entry("https://w.org/v1/items/1", req_headers={"Authorization": "Bearer abcdefgh1234"},
              resp_body={"id": 1, "at": "2026-12-20T10:00:00Z", "tags": None}),
        entry("https://w.org/v1/items/2", resp_body={"id": 2, "at": "2026-12-21T10:00:00Z", "tags": ["x"]}),
        entry("https://w.org/v1/items/3", "POST", req_body={"name": "n"}, resp_body={"id": 3}, status=201),
    ]
    out = tmp_path / "out"
    cli.analyze(_write(tmp_path, "w.har", ents), str(out), introspect=False, log=lambda *a: None)
    validate(yaml.safe_load(open(out / "openapi-w.org.yaml")))


# ---------------------------------------------------------------- components

def test_repeated_objects_become_components():
    from core.openapi import extract_components
    author = {"id": 1, "name": "A", "url": "https://x.com/a"}
    ents = [entry("https://x.com/api/articles/1", resp_body={"id": 1, "author": author, "editor": author}),
            entry("https://x.com/api/videos/9", resp_body={"id": 9, "creator": author, "title": "v",
                                                           "tags": ["a"]})]
    p = RestPlugin()
    p.ingest(ents)
    doc = p.openapi_by_host()["x.com"]
    validate(doc)
    comps = doc["components"]["schemas"]
    assert "Author" in comps and set(comps["Author"]["properties"]) == {"id", "name", "url"}
    art = doc["paths"]["/api/articles/{articleId}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert art["properties"]["author"] == {"$ref": "#/components/schemas/Author"}
    assert art["properties"]["editor"] == {"$ref": "#/components/schemas/Author"}
    # idempotent and a no-op when nothing repeats
    single = {"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": {}}
    assert extract_components(single) == single


def test_nullable_reference_uses_allof():
    from core.openapi import extract_components
    obj = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}, "c": {"type": "integer"}}}
    doc = {"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": {"/x": {"get": {
        "operationId": "getX", "responses": {"200": {"description": "ok", "content": {"application/json": {
            "schema": {"type": "object", "properties": {"first": obj, "second": {**obj, "nullable": True}}}}}}}}}}}
    out = extract_components(doc)
    validate(out)
    props = out["paths"]["/x"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["properties"]
    assert props["second"] == {"allOf": [{"$ref": "#/components/schemas/First"}], "nullable": True}


def test_component_named_after_common_parent():
    url = {"page": "https://x/p", "revisions": "https://x/r", "edit": "https://x/e"}
    p = RestPlugin()
    p.ingest([entry("https://x.com/api/summary/abc", resp_body={"content_urls": {"desktop": url, "mobile": url}})])
    comps = p.openapi_by_host()["x.com"]["components"]["schemas"]
    assert list(comps) == ["ContentUrl"]


def test_state_path_and_permissions(tmp_path, monkeypatch):
    from capture import session
    monkeypatch.setattr(session, "STATE_DIR", str(tmp_path / "st"))
    p = session.state_path("www.example.com")
    assert p == str(tmp_path / "st" / "www.example.com.json")
    session.write_state({"cookies": [], "origins": []}, p)
    assert os.stat(p).st_mode & 0o777 == 0o600
    assert session.load_state("www.example.com") == p
    with pytest.raises(FileNotFoundError):
        session.load_state("does-not-exist")


def test_emails_are_not_copied_into_examples():
    from core.schema import infer_many, trim_example
    sch = infer_many([{"email": "ana.silva@corp.example"}])
    assert sch["properties"]["email"]["example"] == "user@example.com"
    assert trim_example({"bio": "contact ana@corp.example"}) == {"bio": "contact user@example.com"}


def test_websocket_frames_masked_and_grouped(tmp_path):
    from core.har import load_capture
    from plugins.websocket import WebSocketAnalyzer, find_type_key

    h = tmp_path / "s.har"
    h.write_text(json.dumps(har([entry("https://x.example.com/api/a", resp_body={"ok": 1})])))
    inner = json.dumps({"viewers": 3, "access_token": "at_99887766554"})
    frames = [
        {"dir": "sent", "text": json.dumps({"type": "LISTEN", "data": {"auth_token": "tok_123456789"}})},
        {"dir": "sent", "text": json.dumps({"type": "PING"})},
        {"dir": "received", "text": json.dumps({"type": "MESSAGE", "data": {"message": inner}})},
        {"dir": "received", "text": json.dumps({"type": "MESSAGE", "data": {"message": inner}})},
        {"dir": "received", "text": "echo tok_123456789"},
    ]
    (tmp_path / "s.har.ws.json").write_text(json.dumps({"version": 1, "sockets": [
        {"url": "wss://ws.example.com/v1?session_token=wst_1234567890", "frames": frames}]}))
    entries, sockets = load_capture(str(h))
    text = json.dumps(sockets)
    for secret in ("tok_123456789", "at_99887766554", "wst_1234567890"):
        assert secret not in text
    assert len(entries) == 1

    w = WebSocketAnalyzer()
    w.ingest(sockets)
    doc = w.asyncapi_by_host()["ws.example.com"]
    msgs = doc["components"]["messages"]
    assert {"ListenSent", "PingSent", "Message", "Text"} <= set(msgs)
    assert msgs["Message"]["payload"]["properties"]["type"] == {"type": "string", "const": "MESSAGE"}
    assert "nullable" not in json.dumps(doc) and "example\"" not in json.dumps(doc)

    assert find_type_key([{"jsonrpc": "2.0", "method": "a", "id": 1}, {"jsonrpc": "2.0", "method": "b"}]) == "method"
    # a field with a different value in every message is data, not a type
    assert find_type_key([{"id": str(i), "kind": "x"} for i in range(10)]) == "kind"
    assert find_type_key([{"t": str(i)} for i in range(10)]) is None


# ---------------------------------------------------------------- gRPC-web


def _varint(n):
    out = b""
    while True:
        b, n = n & 0x7F, n >> 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def _ld(num, data):
    return _varint(num << 3 | 2) + _varint(len(data)) + data


def _grpc_entry(path, req_msg, resp_msg, status="0"):
    import base64
    import struct
    frame = lambda flag, m: bytes([flag]) + struct.pack(">I", len(m)) + m  # noqa: E731
    trailer = f"grpc-status:{status}\r\n".encode()
    e = entry("https://api.example.com" + path, method="POST",
              req_headers={"content-type": "application/grpc-web+proto"})
    e["request"]["postData"] = {"mimeType": "application/grpc-web+proto",
                                "text": base64.b64encode(frame(0, req_msg)).decode(), "_encoding": "base64"}
    e["response"]["content"] = {"mimeType": "application/grpc-web+proto", "encoding": "base64",
                                "text": base64.b64encode(frame(0, resp_msg) + frame(0x80, trailer)).decode()}
    return e


def test_grpc_web_reconstructs_proto(tmp_path):
    import struct
    from core.plugin import dispatch
    from plugins.grpcweb import GrpcWebPlugin

    user = _ld(1, b"Ana") + _varint(2 << 3) + _varint(1)
    resp = _varint(1 << 3) + _varint(300) + _ld(2, user) + _ld(3, b"a") + _ld(3, b"b") \
        + _varint(4 << 3 | 1) + struct.pack("<d", 2.5) + _ld(5, b"tok_ABCDEF0123456789xyz")
    entries = [_grpc_entry("/acme.v1.Users/Get", _varint(1 << 3) + _varint(7), resp),
               _grpc_entry("/acme.v1.Users/Get", _varint(1 << 3) + _varint(8), resp, status="5")]
    g = GrpcWebPlugin()
    claimed = dispatch(entries, [g])
    assert len(claimed["grpc-web"]) == 2   # passed even though it is not JSON
    proto = g.to_proto("api.example.com")
    assert "package acme.v1;" in proto and "rpc Get (GetRequest) returns (GetResponse);" in proto
    assert "grpc-status 0×1, grpc-status 5×1" in proto
    assert "GetResponseField2 field_2 = 2;" in proto
    assert "repeated string field_3 = 3;" in proto
    assert "double field_4 = 4;" in proto
    assert "bool field_2 = 2;" in proto            # only 0/1 seen
    assert "tok_ABCDEF0123456789xyz" not in proto  # looks like a token: example masked

    pytest.importorskip("grpc_tools")
    from grpc_tools import protoc
    (tmp_path / "x.proto").write_text(proto)
    assert protoc.main(["protoc", f"-I{tmp_path}", f"--python_out={tmp_path}", str(tmp_path / "x.proto")]) == 0


def test_short_text_is_not_mistaken_for_message():
    from plugins.grpcweb import classify_block
    assert classify_block(b"hi", 0) == "string"          # also happens to be valid protobuf
    assert classify_block(_ld(1, b"Ana Silva"), 0) == "message"
    assert classify_block(b"\xff\xfe\x00", 0) == "bytes"


def test_lossy_har_body_is_not_decoded():
    from plugins.grpcweb import body_bytes
    e = entry("https://api.example.com/a.B/C", method="POST")
    e["request"]["postData"] = {"mimeType": "application/grpc-web+proto", "text": "\x00\x00\ufffd"}
    assert body_bytes(e, "request") is None


def test_scrub_secret_after_backslash_keeps_valid_structure():
    # Real Twitch recording: a secret right after "\u0026" broke the serialized JSON.
    from core.har import scrub
    e = {"response": {"content": {"text": 'a=1\\u0026tok_9988776655 end'}}, "n": 1}
    out = scrub(e, {"u0026tok_9988776655", "tok_9988776655"})
    assert out["response"]["content"]["text"] == "a=1\\***" + " end"
    assert out["n"] == 1


def test_explorer_novelty_collapses_sibling_paths():
    from capture.llm_explorer import ExploreState, is_safe, is_search_field
    x = ExploreState("https://en.wikipedia.org/wiki/Main_Page")
    for t in ("Iliad", "Sappho", "Pindar"):
        x.add_request("GET", f"https://en.wikipedia.org/api/rest_v1/page/summary/{t}", "fetch")
    x.add_request("GET", "https://ads.example.net/track", "fetch")      # off-site: ignored
    x.add_request("GET", "https://en.wikipedia.org/static/a.png", "image")  # not an API
    assert x.endpoints == ["GET en.wikipedia.org/api/rest_v1/page/summary/{…}"]

    # action validation applies to any executor (Playwright or extension)
    snap = x.filter({"url": "https://en.wikipedia.org/", "title": "t", "elements": [
        {"id": 0, "tag": "input", "type": "search", "text": "", "name": "search", "placeholder": "Search", "href": ""},
        {"id": 1, "tag": "button", "text": "Log out", "href": ""},
        {"id": 2, "tag": "a", "text": "Iliad", "href": "https://en.wikipedia.org/wiki/Iliad"},
        {"id": 3, "tag": "a", "text": "Outside", "href": "https://example.org/"}]})
    assert [e["id"] for e in snap["elements"]] == [0, 2]
    assert x.check({"action": "click", "element": 1}).startswith("click refused")
    assert x.check({"action": "search", "element": 2, "text": "a"}).startswith("search refused")
    assert x.check({"action": "click", "element": 0}).startswith("click refused")
    assert x.check({"action": "search", "element": 0, "text": "Homer"}) is None
    assert x.check({"action": "rm -rf"}) is not None

    assert not is_safe({"tag": "button", "text": "Log out", "href": ""})
    assert not is_safe({"tag": "a", "text": "x", "href": "https://s.com/checkout"})
    assert is_safe({"tag": "a", "text": "Videos", "href": "https://s.com/videos"})
    assert is_search_field({"tag": "input", "type": "search", "name": "", "placeholder": "", "text": ""})
    assert not is_search_field({"tag": "input", "type": "text", "name": "email", "placeholder": "", "text": ""})


def test_report_site_data_cannot_break_out_of_script():
    """A response value like "</script><script>…" must stay data inside the embedded OpenAPI JSON."""
    import json, re
    from core.report import build_report
    evil = "</script><script>alert(1)</script> & \u2028"
    doc = {"openapi": "3.0.3", "info": {"title": "t", "version": "1"},
           "paths": {"/a": {"get": {"description": evil, "responses": {}}}}}
    page = build_report("a.com", {"a.com": doc}, [], {})
    assert "alert(1)</script>" not in page
    spec = re.search(r"const specs = (.*?);\n", page).group(1)
    assert json.loads(spec)["rest-0"]["paths"]["/a"]["get"]["description"] == evil


def test_account_data_masked_everywhere(tmp_path):
    """The logged-in user's name/login/e-mail, learned from /me or currentUser, disappears from the capture."""
    from core.har import load_capture
    gql = [{"data": {"currentUser": {"id": "77", "login": "ana_dev", "displayName": "Ana_Dev"}}}]
    entries = [
        entry("https://x.example.com/api/v1/me", resp_body={"name": "Ana Silva", "email": "ana@corp.example"}),
        entry("https://x.example.com/gql", method="POST", req_body={"query": "{currentUser{login}}"}, resp_body=gql),
        entry("https://x.example.com/users/ana_dev/videos", resp_body={"owner": "ANA_DEV", "title": "Ana Silva live",
                                                                       "other": "ana_developer"}),
    ]
    h = tmp_path / "a.har"
    h.write_text(json.dumps(har(entries)))
    out = json.dumps(load_capture(str(h))[0])
    import re
    for v in ("Ana Silva", "ana_dev", "ANA_DEV", "ana@corp.example"):
        assert not re.search(re.escape(v) + r"(?!\w)", out), v
    assert "/users/***/videos" in out
    assert "ana_developer" in out            # whole words only: a longer name is someone else
    assert 'displayName' in out              # field names stay


def test_explorer_prompt_hides_account_data():
    from capture.llm_explorer import ExploreState
    x = ExploreState("https://www.example.com/", decide=lambda p: {"action": "done"})
    x.add_response("https://www.example.com/api/whoami", json.dumps({"username": "rcossi"}))
    x.add_response("https://evil.example.org/api/me", json.dumps({"username": "Products"}))   # other site: ignored
    snap = x.filter({"url": "https://www.example.com/u/rcossi", "title": "rcossi's page", "elements": [
        {"id": 1, "tag": "a", "text": "rcossi", "href": "https://www.example.com/u/rcossi?token=abc12345678"},
        {"id": 2, "tag": "a", "text": "Products", "href": "https://www.example.com/products"},
        {"id": 3, "tag": "span", "text": "write to rc@mail.example or +55 11 91234-5678"}]})
    prompt = x.describe(snap)
    assert "rcossi" not in prompt and "[you]" in prompt
    assert "rc@mail.example" not in prompt and "[email]" in prompt
    assert "91234" not in prompt and "[phone]" in prompt
    assert "abc12345678" not in prompt
    assert "Products" in prompt


def test_report_uses_local_swagger_ui(tmp_path):
    import cli
    h = tmp_path / "a.har"
    h.write_text(json.dumps(har([entry("https://x.example.com/api/items/1", resp_body={"id": 1})])))
    cli.analyze(str(h), str(tmp_path / "out"), introspect=False, log=lambda *a: None)
    page = (tmp_path / "out" / "report.html").read_text()
    assert "unpkg.com" not in page and 'src="assets/swagger-ui-bundle.js"' in page
    assert (tmp_path / "out" / "assets" / "swagger-ui-bundle.js").stat().st_size > 1_000_000
