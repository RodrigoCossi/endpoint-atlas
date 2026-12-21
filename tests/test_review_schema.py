"""Regression tests for review findings R05, R06, R09 (schema integrity) and R10 (recorder start).

R05/R09 validate real samples against the generated schemas with `jsonschema` (installed with
openapi-spec-validator); OpenAPI 3.0 `nullable` is translated to JSON Schema and `$ref` resolves
against the document's components.
"""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from core import schema as js
from core.openapi import extract_components
from plugins.rest import describe_params

jsonschema = pytest.importorskip("jsonschema")

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- helpers

def _to_jsonschema(s):
    """OpenAPI 3.0 schema → JSON Schema (draft 7): `nullable` becomes a null type/branch."""
    if isinstance(s, list):
        return [_to_jsonschema(v) for v in s]
    if not isinstance(s, dict):
        return s
    out = {k: _to_jsonschema(v) if k in ("items", "additionalProperties", "not") else v
           for k, v in s.items() if k not in ("nullable", "properties", "oneOf", "anyOf", "allOf")}
    if "properties" in s:
        out["properties"] = {k: _to_jsonschema(v) for k, v in s["properties"].items()}
    for kw in ("oneOf", "anyOf", "allOf"):
        if kw in s:
            out[kw] = [_to_jsonschema(v) for v in s[kw]]
    if s.get("nullable"):
        if "type" in out:
            out["type"] = [out["type"], "null"]
            if "enum" in out:
                out["enum"] = out["enum"] + [None]
        elif any(k in out for k in ("oneOf", "anyOf", "allOf", "$ref")):
            return {"anyOf": [{"type": "null"}, out]}
    return out


def _validate(schema, value, components=None):
    root = _to_jsonschema(schema)
    if components:
        root = {**root, "components": {"schemas": {k: _to_jsonschema(v) for k, v in components.items()}}}
    jsonschema.Draft7Validator(root).validate(value)


# ---------------------------------------------------------------- R09: unions

R09_CASES = [
    [1, "x", 2.5],
    ["a", 1, "b"],
    [1, 2.5, None, "x", True],
    [[1, "a"], [2.5], ["b", None]],                       # heterogeneous arrays
    [{"v": 1}, {"v": "x"}, {"v": 2.5}, {"v": None}],      # nested unions
    [{"a": [1, {"k": "x"}]}, {"a": ["s", {"k": 2}]}, {"a": []}],
    [{"x": 1}, "s", {"x": "t"}, 3, 4.5, [1, "z"]],
    ["a", {"x": 1}],
]


@pytest.mark.parametrize("samples", R09_CASES, ids=range(len(R09_CASES)))
def test_r09_every_sample_validates(samples):
    s = js.infer_many(samples)
    for v in samples:
        _validate(s, v)


def _branches(s):
    return s.get("oneOf") or s.get("anyOf") or []


def test_r09_no_duplicate_types_and_numbers_merge():
    s = js.infer_many([1, "x", 2.5])
    types = [b.get("type") for b in _branches(s)]
    assert sorted(types) == ["number", "string"]
    s = js.infer_many(["a", 1, "b"])
    types = [b.get("type") for b in _branches(s)]
    assert sorted(types) == ["integer", "string"]


def test_r09_nullable_union_uses_anyof():
    s = js.infer_many([1, "x", None])
    assert "anyOf" in s and "oneOf" not in s
    assert all(b.get("nullable") for b in s["anyOf"])


# ---------------------------------------------------------------- R05: component names

def _op(oid, item):
    return {"get": {"operationId": oid, "responses": {"200": {"content": {"application/json": {
        "schema": {"type": "object", "properties": {"item": copy.deepcopy(item)}, "required": ["item"]}}}}}}}


def _r05_doc():
    s1 = js.infer_many([{"a": "x", "b": "y", "c": True}])
    s2 = js.infer_many([{"a": 1, "b": "y", "c": False}])
    paths = {"/p1": _op("p1", s1), "/p2": _op("p2", s1), "/q1": _op("q1", s2), "/q2": _op("q2", s2)}
    samples = {"/p1": {"item": {"a": "x", "b": "y", "c": True}}, "/p2": {"item": {"a": "z", "b": "w", "c": False}},
               "/q1": {"item": {"a": 1, "b": "y", "c": False}}, "/q2": {"item": {"a": 7, "b": "", "c": True}}}
    return {"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": paths}, samples


def _resp_schema(doc, path):
    return doc["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]


def test_r05_distinct_shapes_get_distinct_components():
    doc, samples = _r05_doc()
    out = extract_components(doc)
    comps = out["components"]["schemas"]
    assert len(comps) == 2
    ref_p = _resp_schema(out, "/p1")["properties"]["item"]["$ref"]
    ref_q = _resp_schema(out, "/q1")["properties"]["item"]["$ref"]
    assert ref_p != ref_q
    assert _resp_schema(out, "/p2")["properties"]["item"]["$ref"] == ref_p
    assert _resp_schema(out, "/q2")["properties"]["item"]["$ref"] == ref_q
    assert comps[ref_p.rsplit("/", 1)[1]]["properties"]["a"]["type"] == "string"
    assert comps[ref_q.rsplit("/", 1)[1]]["properties"]["a"]["type"] == "integer"
    # Real responses validate against their own operation's schema (with $ref resolved).
    for path, body in samples.items():
        _validate(_resp_schema(out, path), body, comps)
    # …and a body of the other shape does not (the refs are not interchangeable).
    with pytest.raises(jsonschema.ValidationError):
        _validate(_resp_schema(out, "/p1"), samples["/q1"], comps)


def test_r05_identical_shapes_deduplicate():
    doc, _ = _r05_doc()
    for p in ("/q1", "/q2"):
        doc["paths"][p] = _op(p[1:], _resp_schema(doc, "/p1")["properties"]["item"])
    out = extract_components(doc)
    assert list(out["components"]["schemas"]) == ["Item"]


def test_r05_output_is_deterministic():
    doc, _ = _r05_doc()
    a = json.dumps(extract_components(doc), sort_keys=False)
    b = json.dumps(extract_components(doc), sort_keys=False)
    assert a == b
    # Also stable across processes (set iteration order depends on PYTHONHASHSEED).
    code = ("import json,sys; sys.path.insert(0,'.'); from tests.test_review_schema import _r05_doc;"
            "from core.openapi import extract_components; print(json.dumps(extract_components(_r05_doc()[0])))")
    runs = {subprocess.run([str(ROOT / ".venv/bin/python"), "-c", code], cwd=ROOT, capture_output=True,
                           text=True, check=True, env={"PYTHONHASHSEED": str(seed)}).stdout
            for seed in (1, 2, 3, 4)}
    assert len(runs) == 1


def test_r05_real_responses_validate_end_to_end():
    """Responses fed through RestPlugin validate against the generated (component-extracted) schemas."""
    from plugins.rest import RestPlugin
    from tests.fixtures.builders import entry
    A1, A2 = {"a": "x", "b": "y", "c": True}, {"a": "z", "b": "w", "c": False}
    B1, B2 = {"a": 1, "b": "y", "c": False}, {"a": 7, "b": "q", "c": None}
    bodies = {
        "https://h.example/books": [{"item": A1, "related": [A2, A1], "n": 1},
                                    {"item": A2, "related": [], "n": 2.5}],
        "https://h.example/films": [{"item": B1, "related": [B2], "n": "x"},
                                    {"item": B2, "related": [B1, "gone", 3], "n": None}],
        "https://m.example/mixed": [[1, "a", A1], ["b", 2.5, None, [B1]]],
    }
    p = RestPlugin()
    p.ingest([entry(url, resp_body=b) for url, bs in bodies.items() for b in bs])
    docs = p.openapi_by_host()
    comps = docs["h.example"]["components"]["schemas"]
    assert sorted(comps) == ["Item", "Item2"]
    checked = 0
    for url, bs in bodies.items():
        host, path = url.split("/")[2], "/" + url.split("/", 3)[3]
        doc = docs[host]
        sch = doc["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        for body in bs:
            _validate(sch, body, (doc.get("components") or {}).get("schemas"))
            checked += 1
    assert checked == 6


# ---------------------------------------------------------------- R06: blank query values

@pytest.mark.parametrize("values", [
    ["", "2"], ["", ""], [""], ["***", ""], ["***"], ["1", "2"], ["3", "3"], ["", "x", "y"], ["true", ""],
])
def test_r06_describe_params_never_crashes(values):
    params = describe_params([{"page": v} for v in values], len(values))
    (p,) = params
    t = p["schema"]["type"]
    ex = p.get("example")
    if ex not in (None, "***"):
        _validate(p["schema"], ex)
    if "" in values:
        assert p.get("allowEmptyValue") is True
    if t == "integer" and ex != "***":
        assert isinstance(ex, int)


def test_r06_mixed_blank_numeric():
    (p,) = describe_params([{"page": ""}, {"page": "2"}], 2)
    assert p["schema"]["type"] == "integer" and p["example"] == 2


def test_r06_numeric_fixed_enum():
    (p,) = describe_params([{"page": "3"}, {"page": "3"}], 2)
    assert p["schema"] == {"type": "integer", "enum": [3]} and p["example"] == 3


# ---------------------------------------------------------------- R10: recorder start rollback

NODE = shutil.which("node")

HARNESS = r"""
const calls = [];
let attachFails = 0, enableFails = 0;
const ev = () => ({ addListener() {} });
globalThis.chrome = {
  runtime: { getManifest: () => ({ version: "t" }), onMessage: ev() },
  action: { setBadgeText: async (o) => { calls.push(["badge", o.text]); },
            setBadgeBackgroundColor: async () => {} },
  tabs: { get: async (id) => ({ id, url: "https://example.com/" }), reload: async () => {},
          onCreated: ev(), create: async () => {}, remove: async () => {} },
  debugger: {
    attach: async (t) => { await new Promise((r) => setTimeout(r, 20));
                           if (attachFails > 0) { attachFails--; throw new Error("Another debugger is already attached"); }
                           calls.push(["attach", t.tabId]); },
    detach: async (t) => { calls.push(["detach", t.tabId]); },
    sendCommand: async (t, m) => { if (m === "Network.enable" && enableFails > 0) { enableFails--; throw new Error("enable failed"); } },
    onEvent: ev(), onDetach: ev(),
  },
};
const bg = await import(process.argv[2]);
const out = {};
const lastBadge = () => (calls.filter((c) => c[0] === "badge").pop() || [])[1] ?? "";

attachFails = 1;
try { await bg.start(7); out.attachThrew = false; } catch (e) { out.attachThrew = true; out.attachErr = String(e.message); }
out.afterAttachFail = bg.status();
out.badgeAfterAttachFail = lastBadge();

enableFails = 1;
calls.length = 0;
try { await bg.start(7); out.enableThrew = false; } catch (e) { out.enableThrew = true; }
out.afterEnableFail = bg.status();
out.enableDetached = calls.some((c) => c[0] === "detach" && c[1] === 7);
out.badgeAfterEnableFail = lastBadge();

try {
out.retry = (await bg.start(7)).state;
out.retryTabs = bg.status().tabs;
await bg.stop();

// Overlap: start and stop issued together must not interleave; the end state is consistent.
await bg.discard();
calls.length = 0;
const [s1, s2, s3] = await Promise.all([bg.start(7), bg.start(7), bg.stop()]);
out.overlap = [s1.state, s2.state, s3.state, bg.status().state];
out.overlapAttaches = calls.filter((c) => c[0] === "attach").length;
out.overlapDetaches = calls.filter((c) => c[0] === "detach").length;
} catch (e) { out.laterError = String(e.message || e); }
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_r10_failed_attach_rolls_back(tmp_path):
    h = tmp_path / "harness.mjs"
    h.write_text(HARNESS)
    r = subprocess.run([NODE, str(h), (ROOT / "extension" / "background.js").as_uri()],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["attachThrew"] and "already attached" in out["attachErr"]
    assert out["afterAttachFail"]["state"] == "idle"
    assert "already attached" in out["afterAttachFail"].get("error", "")
    assert out["badgeAfterAttachFail"] == ""
    assert out["enableThrew"] and out["afterEnableFail"]["state"] == "idle"
    assert out["enableDetached"], "partially attached debugger must be detached"
    assert out["badgeAfterEnableFail"] == ""
    assert out["retry"] == "recording" and out["retryTabs"] == 1
    assert out["overlap"] == ["recording", "recording", "stopped", "stopped"]
    assert out["overlapAttaches"] == 1 and out["overlapDetaches"] == 1
