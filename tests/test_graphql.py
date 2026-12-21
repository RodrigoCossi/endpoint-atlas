import json
import os

import pytest

from plugins.gql_lang import Field, FragmentSpread, InlineFragment, Var, parse
from plugins.graphql import (
    NO_QUERY_TEXT,
    GraphQLPlugin,
    SchemaBuilder,
    extract_ops,
    introspection_to_sdl,
    is_graphql,
    try_introspection,
)
from tests.fixtures.builders import entry

# ---------------------------------------------------------------- detection


def test_detect_by_url():
    assert is_graphql(entry("https://samizdat-graphql.nytimes.com/graphql/v2", "POST",
                            req_body="not json", resp_body={}))


def test_detect_by_body_query_and_operation_name():
    assert is_graphql(entry("https://a.com/api", "POST", req_body={"query": "{ a }"}, resp_body={}))
    assert is_graphql(entry("https://a.com/api", "POST", req_body={"operationName": "X", "variables": {}},
                            resp_body={}))


def test_detect_persisted_query_get():
    ext = json.dumps({"persistedQuery": {"version": 1, "sha256Hash": "abc"}})
    from urllib.parse import quote
    url = f"https://a.com/q?operationName=Home&variables=%7B%7D&extensions={quote(ext)}"
    e = entry(url, resp_body={"data": {}})
    assert is_graphql(e)
    (op,) = extract_ops(e)
    assert op.sha256 == "abc" and op.query is None and op.name == "Home"


def test_rest_json_is_not_graphql():
    assert not is_graphql(entry("https://a.com/api/items", "POST", req_body={"q": "x"}, resp_body={}))
    assert not is_graphql(entry("https://a.com/api/items", resp_body={"query": "x"}))


def test_batched_operations():
    e = entry("https://a.com/gql", "POST",
              req_body=[{"query": "{ a }"}, {"query": "{ b }"}],
              resp_body=[{"data": {"a": 1}}, {"data": {"b": "x"}}])
    ops = extract_ops(e)
    assert [o.response for o in ops] == [{"data": {"a": 1}}, {"data": {"b": "x"}}]


# ---------------------------------------------------------------- parser


def test_parser_full_features():
    doc = parse('''
      # comment
      query Search($q: String!, $first: Int = 10, $ids: [ID!]) @cached {
        search(query: $q, first: $first, filter: {kind: ARTICLE, tags: ["a", "b"]}) {
          total: totalCount
          edges { node { ...Card ... on Video { duration } } }
        }
      }
      fragment Card on Article { headline @include(if: true) { default } url }
    ''')
    op = doc.operation("Search")
    assert op.kind == "query" and op.variables == {"q": "String!", "first": "Int", "ids": "[ID!]"}
    search = op.selections[0]
    assert isinstance(search, Field) and isinstance(search.args["query"], Var)
    assert search.selections[0].alias == "total" and search.selections[0].name == "totalCount"
    node = search.selections[1].selections[0]
    assert isinstance(node.selections[0], FragmentSpread)
    assert isinstance(node.selections[1], InlineFragment) and node.selections[1].type_condition == "Video"
    assert doc.fragments["Card"].type_condition == "Article"


def test_parser_shorthand_and_block_string():
    doc = parse('{ a(text: """multi\nline""") }')
    assert doc.operations[0].selections[0].name == "a"


# ---------------------------------------------------------------- reconstruction


def _op(query, data, name=None, variables=None):
    body = {"query": query}
    if name:
        body["operationName"] = name
    if variables is not None:
        body["variables"] = variables
    (op,) = extract_ops(entry("https://a.com/graphql", "POST", req_body=body, resp_body={"data": data}))
    return op


def test_reconstruct_with_typename_and_args():
    b = SchemaBuilder()
    b.add(_op(
        "query A($id: ID!) { article(id: $id) { __typename headline wordCount score tags authors { name } } }",
        {"article": {"__typename": "Article", "headline": "H", "wordCount": 900, "score": 0.5,
                     "tags": ["x"], "authors": [{"name": "N"}]}},
    ))
    sdl = b.to_sdl()
    assert "type Query {\n  article(id: ID!): Article\n}" in sdl
    assert "  headline: String" in sdl and "  wordCount: Int" in sdl and "  score: Float" in sdl
    assert "  tags: [String]" in sdl and "  authors: [Author]" in sdl
    assert "type Author {\n  name: String\n}" in sdl


def test_reconstruct_merges_multiple_operations():
    b = SchemaBuilder()
    b.add(_op("{ article(id: 1) { headline } }", {"article": {"headline": "x"}}))
    b.add(_op("{ article(id: 2) { url byline } }", {"article": {"url": "u", "byline": None}}))
    sdl = b.to_sdl()
    assert "  headline: String" in sdl and "  url: String" in sdl
    assert "  byline: Unknown" in sdl and "scalar Unknown" in sdl
    assert "article(id: Int): Article" in sdl


def test_reconstruct_union_from_mixed_typenames():
    b = SchemaBuilder()
    b.add(_op("{ feed { __typename ... on Article { headline } ... on Video { duration } } }",
              {"feed": [{"__typename": "Article", "headline": "h"}, {"__typename": "Video", "duration": 30}]}))
    sdl = b.to_sdl()
    assert "feed: [FeedUnion]" in sdl
    assert "union FeedUnion = Article | Video" in sdl
    assert "type Article {\n  headline: String\n}" in sdl
    assert "type Video {\n  duration: Int\n}" in sdl


def test_reconstruct_named_fragment_and_mutation():
    b = SchemaBuilder()
    b.add(_op("mutation Save($id: ID!) { save(id: $id) { ...R } } fragment R on SaveResult { ok }",
              {"save": {"ok": True}}, name="Save"))
    sdl = b.to_sdl()
    assert "type Mutation {\n  save(id: ID!): Save\n}" in sdl
    assert "type Save {\n  ok: Boolean\n}" in sdl


def test_reconstruct_without_response_data_keeps_selection():
    b = SchemaBuilder()
    b.add(_op("{ me { name } }", None))
    sdl = b.to_sdl()
    assert "me: Me" in sdl and "type Me {\n  name: Unknown\n}" in sdl


# ---------------------------------------------------------------- introspection

INTRO = {"data": {"__schema": {
    "queryType": {"name": "Query"}, "mutationType": None, "subscriptionType": None,
    "types": [
        {"kind": "OBJECT", "name": "Query", "description": None, "interfaces": [],
         "fields": [{"name": "article", "description": "An article",
                     "args": [{"name": "id", "type": {"kind": "NON_NULL", "name": None,
                                                      "ofType": {"kind": "SCALAR", "name": "ID", "ofType": None}},
                               "defaultValue": None, "description": None}],
                     "type": {"kind": "OBJECT", "name": "Article", "ofType": None},
                     "isDeprecated": False, "deprecationReason": None}],
         "inputFields": None, "enumValues": None, "possibleTypes": None},
        {"kind": "OBJECT", "name": "Article", "description": None, "interfaces": [{"kind": "INTERFACE", "name": "Node"}],
         "fields": [{"name": "id", "args": [], "type": {"kind": "NON_NULL", "name": None,
                                                         "ofType": {"kind": "SCALAR", "name": "ID", "ofType": None}},
                     "isDeprecated": False},
                    {"name": "tags", "args": [], "type": {"kind": "LIST", "name": None,
                                                           "ofType": {"kind": "SCALAR", "name": "String", "ofType": None}},
                     "isDeprecated": True, "deprecationReason": "use topics"}],
         "inputFields": None, "enumValues": None, "possibleTypes": None},
        {"kind": "INTERFACE", "name": "Node", "fields": [{"name": "id", "args": [], "type": {
            "kind": "NON_NULL", "name": None, "ofType": {"kind": "SCALAR", "name": "ID", "ofType": None}}}]},
        {"kind": "ENUM", "name": "Kind", "enumValues": [{"name": "ARTICLE"}, {"name": "VIDEO"}]},
        {"kind": "UNION", "name": "Asset", "possibleTypes": [{"kind": "OBJECT", "name": "Article"}]},
        {"kind": "INPUT_OBJECT", "name": "Filter", "inputFields": [
            {"name": "kind", "type": {"kind": "ENUM", "name": "Kind", "ofType": None}, "defaultValue": "ARTICLE"}]},
        {"kind": "SCALAR", "name": "DateTime"},
        {"kind": "SCALAR", "name": "String"},
        {"kind": "OBJECT", "name": "__Type", "fields": []},
    ]}}}


def test_introspection_to_sdl():
    sdl = introspection_to_sdl(INTRO)
    assert '"""An article"""' in sdl
    assert "article(id: ID!): Article" in sdl
    assert "type Article implements Node {" in sdl
    assert '  tags: [String] @deprecated(reason: "use topics")' in sdl
    assert "interface Node {" in sdl and "enum Kind {" in sdl
    assert "union Asset = Article" in sdl
    assert "input Filter {\n  kind: Kind = ARTICLE\n}" in sdl
    assert "scalar DateTime" in sdl and "scalar String" not in sdl and "__Type" not in sdl


def test_try_introspection_filters_headers_and_validates():
    seen = {}

    def post(url, body, headers):
        seen.update(headers)
        assert "__schema" in body["query"]
        return INTRO

    hdrs = {"nyt-app-type": "web", "x-trace": "1", "authorization": "***", "cookie": "***",
            "x-api-key": "k", "user-agent": "UA"}
    assert try_introspection("https://a.com/graphql", hdrs, post) is INTRO
    assert seen == {"nyt-app-type": "web", "x-trace": "1"}


@pytest.mark.parametrize("result", [
    {"errors": [{"message": "introspection disabled"}]},
    {"data": None},
    "nope",
])
def test_try_introspection_refused(result):
    assert try_introspection("https://a.com/graphql", {}, lambda *a: result) is None


def test_try_introspection_network_error():
    def boom(*a):
        raise OSError("down")
    assert try_introspection("https://a.com/graphql", {}, boom) is None


# ---------------------------------------------------------------- plugin end to end


def test_plugin_partial_schema_and_persisted(tmp_path):
    ents = [
        entry("https://a.com/graphql", "POST",
              req_body={"operationName": "A", "query": "query A { home { title } }", "variables": {}},
              resp_body={"data": {"home": {"title": "t"}}}),
        entry("https://a.com/graphql", "POST",
              req_body={"operationName": "B", "variables": {"id": 7},
                        "extensions": {"persistedQuery": {"version": 1, "sha256Hash": "h1"}}},
              resp_body={"data": {"thing": {"n": 1}}}),
        # APQ: the same hash later arrives with the query text
        entry("https://a.com/graphql", "POST",
              req_body={"operationName": "C", "query": "query C { c }",
                        "extensions": {"persistedQuery": {"version": 1, "sha256Hash": "h2"}}},
              resp_body={"data": {"c": 1}}),
        entry("https://a.com/graphql", "POST",
              req_body={"operationName": "C", "extensions": {"persistedQuery": {"version": 1, "sha256Hash": "h2"}}},
              resp_body={"data": {"c": 2}}),
    ]
    p = GraphQLPlugin(introspect=True, post=lambda *a: {"errors": [{"message": "no"}]})
    p.ingest(ents)
    written = p.emit(str(tmp_path))
    names = {os.path.basename(w) for w in written}
    assert names == {"schema.partial.graphql", "operations.json", "persisted_queries.json"}
    sdl = open(next(w for w in written if w.endswith(".graphql"))).read()
    assert "introspection refused" in sdl and "home: Home" in sdl and "c: Int" in sdl
    # scalar Unknown, when present, comes right after the header, never inside a type
    body = SchemaBuilder()
    body.add(_op("{ a { b } }", {"a": {"b": None}}))
    out = body.to_sdl("# h1\n# h2")
    assert out.index("scalar Unknown") < out.index("type Query")
    persisted = json.load(open(next(w for w in written if w.endswith("persisted_queries.json"))))
    assert [x["sha256Hash"] for x in persisted] == ["h1"]
    assert persisted[0]["note"] == NO_QUERY_TEXT
    assert persisted[0]["variables_examples"] == [{"id": 7}]
    assert persisted[0]["response_shape"]["properties"]["data"]["type"] == "object"
    ops = json.load(open(next(w for w in written if w.endswith("operations.json"))))
    c = next(o for o in ops if o["operationName"] == "C")
    assert c["count"] == 2


def test_plugin_uses_introspection_when_available(tmp_path):
    p = GraphQLPlugin(post=lambda *a: INTRO)
    p.ingest([entry("https://a.com/graphql", "POST", req_body={"query": "{ a }"}, resp_body={"data": {"a": 1}})])
    names = {os.path.basename(w) for w in p.emit(str(tmp_path))}
    assert {"schema.graphql", "introspection.json"} <= names


def test_plugin_no_introspect_flag_makes_no_request():
    def fail(*a):
        raise AssertionError("should not be called")
    p = GraphQLPlugin(introspect=False, post=fail)
    p.ingest([entry("https://a.com/graphql", "POST", req_body={"query": "{ a }"}, resp_body={"data": {"a": 1}})])
