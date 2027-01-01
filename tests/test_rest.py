import os

import pytest
import yaml

from core import schema as js
from plugins.rest import (
    RestPlugin,
    classify_segment,
    describe_params,
    merge_templates,
    template_path,
)
from tests.fixtures.builders import entry


# ---------------------------------------------------------------- segment heuristics

@pytest.mark.parametrize("seg,kind", [
    ("123", "id"),
    ("2024", "id"),
    ("123.json", "id"),
    ("550e8400-e29b-41d4-a716-446655440000", "uuid"),
    ("d41d8cd98f00b204e9800998ecf8427e", "hash"),
    ("a1B2c3D4e5F6g7H8i9J0kLmN", "token"),
    ("how-the-new-climate-bill-changes-everything", "slug"),
    ("articles", None),
    ("v2", None),
    ("search", None),
    ("short-slug", None),
    ("", None),
])
def test_classify_segment(seg, kind):
    assert classify_segment(seg) == kind


def test_template_path_names_from_context():
    assert template_path("/articles/123") == "/articles/{articleId}"
    assert template_path("/users/42/posts/7") == "/users/{userId}/posts/{postId}"
    assert template_path("/2024/05/12/world/x") == "/{id}/{id2}/{id3}/world/x"
    assert template_path("/categories/9") == "/categories/{categoryId}"


def test_merge_templates_one_segment_difference():
    paths = ["/api/section/world", "/api/section/us", "/api/section/politics", "/api/other"]
    m = merge_templates(paths)
    assert m["/api/section/world"] == m["/api/section/us"] == "/api/section/{sectionKey}"
    assert m["/api/other"] == "/api/other"


def test_merge_templates_needs_enough_variants():
    m = merge_templates(["/users/me", "/users/settings"])
    assert m["/users/me"] == "/users/me"
    assert m["/users/settings"] == "/users/settings"


def test_merge_templates_keeps_existing_params():
    paths = ["/a/{id}/x", "/a/{id}/y", "/a/{id}/z"]
    m = merge_templates(paths)
    assert set(m.values()) == {"/a/{id}/{param}"} or set(m.values()) == {"/a/{id}/{aKey}"}


# ---------------------------------------------------------------- schemas

def test_schema_optional_and_nullable_fields():
    s = js.infer_many([
        {"id": 1, "title": "a", "byline": None},
        {"id": 2, "title": "b", "byline": "X", "kicker": "k"},
    ])
    assert s["type"] == "object"
    assert set(s["required"]) == {"id", "title", "byline"}
    assert s["properties"]["byline"]["type"] == "string" and s["properties"]["byline"]["nullable"]
    assert s["properties"]["kicker"]["type"] == "string"


def test_schema_int_and_float_become_number():
    assert js.infer_many([1, 2.5])["type"] == "number"


def test_schema_mixed_types_become_oneof():
    s = js.infer_many(["a", {"x": 1}])
    assert {v.get("type") for v in s["oneOf"]} == {"string", "object"}


def test_schema_array_items_merged():
    s = js.infer([{"a": 1}, {"a": 2, "b": True}])
    assert s["items"]["required"] == ["a"]
    assert s["items"]["properties"]["b"]["type"] == "boolean"


def test_schema_null_then_value():
    s = js.infer_many([None, 3])
    assert s == {"type": "integer", "nullable": True}


# ---------------------------------------------------------------- params

def test_describe_params_fixed_vs_varying():
    samples = [{"page": "1", "lang": "en"}, {"page": "2", "lang": "en"}, {"page": "3", "lang": "en", "q": "x"}]
    ps = {p["name"]: p for p in describe_params(samples, 3)}
    assert ps["lang"]["schema"]["enum"] == ["en"] and ps["lang"]["required"]
    assert ps["page"]["schema"]["type"] == "integer" and "Varies" in ps["page"]["description"]
    assert ps["q"]["required"] is False


def test_describe_params_masked_values():
    ps = describe_params([{"api_key": "***"}, {"api_key": "***"}], 2)
    assert ps[0]["example"] == "***" and "enum" not in ps[0]["schema"]


# ---------------------------------------------------------------- plugin end to end

def _entries():
    out = []
    for i, (aid, title) in enumerate([(101, "A"), (202, "B"), (303, "C")]):
        body = {"id": aid, "title": title, "tags": ["x"]}
        if i == 1:
            body["byline"] = None
        out.append(entry(f"https://api.site.com/v1/articles/{aid}?fields=all&ts={i}",
                         req_headers={"x-app-version": "5.1", "user-agent": "UA", "Authorization": "***", "Cookie": "***"},
                         resp_body=body))
    out.append(entry("https://api.site.com/v1/search", "POST",
                     req_body={"q": "ai", "page": 1}, resp_body={"hits": []}))
    out.append(entry("https://cdn.other.com/cfg.json", resp_body={"flag": True}))
    return out


def test_rest_plugin_openapi(tmp_path):
    p = RestPlugin()
    p.ingest(_entries())
    docs = p.openapi_by_host()
    assert set(docs) == {"api.site.com", "cdn.other.com"}
    doc = docs["api.site.com"]
    assert doc["openapi"].startswith("3.0")
    op = doc["paths"]["/v1/articles/{articleId}"]["get"]
    names = {(x["in"], x["name"]) for x in op["parameters"]}
    assert ("path", "articleId") in names and ("query", "fields") in names and ("query", "ts") in names
    assert ("header", "x-app-version") in names
    assert ("header", "user-agent") not in names
    assert ("header", "cookie") not in names
    assert not any(x["name"] == "authorization" for x in op["parameters"])
    assert op["security"] == [{"authorization": []}] or "security" in op
    sch = op["responses"]["200"]["content"]["application/json"]["schema"]
    assert "byline" not in sch["required"] and sch["properties"]["byline"]["nullable"]
    post = doc["paths"]["/v1/search"]["post"]
    assert post["requestBody"]["content"]["application/json"]["schema"]["properties"]["q"]["type"] == "string"

    written = p.emit(str(tmp_path))
    assert len(written) == 2
    loaded = yaml.safe_load(open(os.path.join(tmp_path, "openapi-api.site.com.yaml")))
    assert "/v1/articles/{articleId}" in loaded["paths"]


def test_rest_operation_ids_unique():
    p = RestPlugin()
    p.ingest(_entries())
    ids = [op["operationId"] for d in p.openapi_by_host().values()
           for path in d["paths"].values() for op in path.values()]
    assert len(ids) == len(set(ids))


def test_llm_overrides_rename_params():
    p = RestPlugin()
    p.ingest(_entries())
    p.overrides = {("api.site.com", "GET", "/v1/articles/{articleId}"):
                   {"summary": "Fetch article", "description": "Probably…",
                    "param_renames": {"articleId": "articleNumber"}}}
    doc = p.openapi_by_host()["api.site.com"]
    op = doc["paths"]["/v1/articles/{articleNumber}"]["get"]
    assert op["summary"] == "Fetch article"
    assert any(x["in"] == "path" and x["name"] == "articleNumber" for x in op["parameters"])


def test_describe_params_single_sample_and_int_enum():
    (p,) = describe_params([{"page": "2"}], 1)
    assert "a single capture" in p["description"] and p["example"] == 2
    (q,) = describe_params([{"v": "5"}, {"v": "5"}], 2)
    assert q["schema"] == {"type": "integer", "enum": [5]}


# ---------------------------------------------------------------- siblings: one endpoint or several?

def _templates(pairs):
    p = RestPlugin()
    p.ingest([entry("https://x.com" + path, resp_body=body) for path, body in pairs])
    return {t for _, _, t in p.endpoints}


def test_different_sibling_endpoints_stay_apart():
    meta = {"page": 1, "total": 9}   # a shared envelope is not enough to call them the same
    assert _templates([
        ("/v1/events", {"data": [{"title": "A", "starts_at": "x", "price": 3}], "meta": meta}),
        ("/v1/cities", {"data": [{"name": "Lyon", "country": "FR", "lat": 1.5}], "meta": meta}),
        ("/v1/search", {"hits": [{"id": 1}], "took_ms": 4}),
    ]) == {"/v1/events", "/v1/cities", "/v1/search"}


def test_same_shape_siblings_become_a_parameter_and_leave_the_odd_one_out():
    article = {"articles": [{"title": "A", "url": "u"}], "name": "n"}
    assert _templates([
        ("/section/us", article), ("/section/world", {**article, "promo": 1}), ("/section/tech", {**article, "articles": []}),
        ("/section/config", {"theme": "dark", "flags": [1]}),
    ]) == {"/section/{sectionKey}", "/section/config"}


def test_siblings_keyed_by_their_own_name_become_a_parameter():
    assert _templates([(f"/price/{c}", {c: {"usd": 1}}) for c in ("bitcoin", "ethereum", "solana")]) == {"/price/{priceKey}"}


def test_sub_resources_of_an_id_stay_apart():
    assert _templates([
        ("/users/1/posts", [{"title": "a", "body": "b"}]), ("/users/1/albums", [{"cover": "a", "year": 1}]),
        ("/users/1/todos", [{"done": True, "due": "x"}]),
    ]) == {"/users/{userId}/posts", "/users/{userId}/albums", "/users/{userId}/todos"}


def test_two_families_of_siblings_do_not_collapse_into_one():
    a, b = {"title": "x", "url": "u"}, {"lat": 1, "lon": 2}
    got = _templates([(f"/v1/{n}", a) for n in ("a1x", "a2x", "a3x", "a4x")] + [(f"/v1/{n}", b) for n in ("bx", "cx", "dx")])
    assert got == {"/v1/{v1Key}", "/v1/bx", "/v1/cx", "/v1/dx"}


def test_a_sibling_without_a_recorded_body_still_joins_its_family():
    page = {"title": "A", "extract": "x", "pageid": 1}
    assert _templates([("/summary/Rest", page), ("/summary/Web", page), ("/summary/Style", page),
                       ("/summary/English_language", None)]) == {"/summary/{summaryKey}"}
