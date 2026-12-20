import json
import os
from types import SimpleNamespace

import yaml

import cli
from llm.refine import OUTPUT_SCHEMA, apply_review, build_payload, review
from plugins.rest import RestPlugin
from tests.fixtures.builders import entry, har


def _har(tmp_path):
    entries = [
        entry(f"https://api.x.com/v1/items/{i}", req_headers={"Cookie": "SECRETCOOKIE"},
              resp_body={"id": i, "name": f"n{i}"}) for i in (1, 2, 3)
    ] + [
        entry("https://api.x.com/graphql", "POST",
              req_body={"query": "{ viewer { name } }"}, resp_body={"data": {"viewer": {"name": "v"}}},
              req_headers={"Authorization": "Bearer SECRETTOKEN"}),
        entry("https://www.x.com/", resp_body="<html>", resp_mime="text/html"),
    ]
    p = tmp_path / "t.har"
    p.write_text(json.dumps(har(entries)))
    return str(p)


def test_analyze_end_to_end(tmp_path):
    out = tmp_path / "out"
    res = cli.analyze(_har(tmp_path), str(out), introspect=False, log=lambda *a: None)
    files = {os.path.relpath(w, out) for w in res["written"]}
    assert "openapi-api.x.com.yaml" in files
    assert any(f.endswith("schema.partial.graphql") for f in files)
    doc = yaml.safe_load(open(out / "openapi-api.x.com.yaml"))
    assert "/v1/items/{itemId}" in doc["paths"]
    # nenhum segredo vaza para nada gerado
    for root, _, names in os.walk(out):
        for n in names:
            text = open(os.path.join(root, n)).read()
            assert "SECRETCOOKIE" not in text and "SECRETTOKEN" not in text


def test_llm_payload_has_no_secrets():
    summaries = {"rest": {"endpoints": [{"host": "h", "method": "GET", "path": "/a",
                                         "headers": {"cookie": "c"}, "csrf-token": "t",
                                         "query_params": ["page", "***"]}]}}
    payload = json.dumps(build_payload(summaries))
    assert "cookie" not in payload.lower() and "csrf" not in payload and "***" not in payload
    assert "page" in payload


class _FakeClient:
    def __init__(self, result):
        self.sent = None
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))
        self.result = result

    def _create(self, **kw):
        self.sent = kw
        return SimpleNamespace(stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=json.dumps(self.result))])


def test_review_request_shape_and_apply():
    result = {"rest": [{"host": "api.x.com", "method": "GET", "path": "/v1/items/{itemId}",
                        "summary": "Item", "description": "Provavelmente um item.",
                        "param_renames": [{"from": "itemId", "to": "itemNumber"},
                                          {"from": "x", "to": "bad name!"}]}],
               "graphql": [], "grouping_issues": []}
    client = _FakeClient(result)
    got = review({"rest": {"endpoints": []}}, client=client)
    assert got == result
    assert client.sent["model"] == "claude-sonnet-5-5"
    assert client.sent["output_config"]["format"]["schema"] is OUTPUT_SCHEMA
    assert client.sent["fallbacks"] == "default"

    p = RestPlugin()
    p.ingest([entry(f"https://api.x.com/v1/items/{i}", resp_body={"id": i}) for i in (1, 2)])
    apply_review(p, got)
    assert p.overrides[("api.x.com", "GET", "/v1/items/{itemId}")]["param_renames"] == {"itemId": "itemNumber"}
    assert "/v1/items/{itemNumber}" in p.openapi_by_host()["api.x.com"]["paths"]


def test_base_domain_and_filter(tmp_path):
    assert cli.base_domain("https://www.nytimes.com/x") == "nytimes.com"
    assert cli.base_domain("anilist.co") == "anilist.co"
    assert cli.in_domain(entry("https://graphql.anilist.co/", resp_body={}), "anilist.co")
    assert not cli.in_domain(entry("https://evilanilist.co/", resp_body={}), "anilist.co")
    out = tmp_path / "o"
    res = cli.analyze(_har(tmp_path), str(out), introspect=False, log=lambda *a: None, domain="nothing.com")
    assert res["summaries"]["rest"]["endpoints"] == []
