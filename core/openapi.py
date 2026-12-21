"""OpenAPI document post-processing: repeated types become `components/schemas` + `$ref`.

An object (≥ MIN_PROPS properties) that appears identically in ≥ 2 places is extracted once, named
after its context (`author` → `Author`, `items[]` → `Item`, response body → `<operationId>Response`).
Works inside-out, so parents that differ only by already-extracted children are merged too.
OpenAPI 3.0 ignores siblings of `$ref`; a nullable use becomes `allOf: [$ref]` + `nullable: true`.
"""
from __future__ import annotations

import copy
import json
import re
from collections import defaultdict

MIN_PROPS = 3
_SKIP_KEYS = ("example", "description")


def _pascal(word: str) -> str:
    parts = re.split(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])", word)
    s = "".join(p[:1].upper() + p[1:] for p in parts if p)
    if not s or not s[0].isalpha():
        s = "Obj" + s
    return s


def _singular(w: str) -> str:
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        return w[:-1]
    return w


def _canon(schema: dict) -> str:
    def clean(x):
        if isinstance(x, dict):
            return {k: clean(v) for k, v in x.items() if k not in _SKIP_KEYS and k != "nullable"}
        if isinstance(x, list):
            return [clean(v) for v in x]
        return x
    return json.dumps(clean(schema), sort_keys=True)


def _is_candidate(s) -> bool:
    return (isinstance(s, dict) and s.get("type") == "object"
            and len(s.get("properties", {})) >= MIN_PROPS)


def extract_components(doc: dict) -> dict:
    """Returns a copy of the document with repeated objects moved to components/schemas."""
    doc = copy.deepcopy(doc)
    components = doc.setdefault("components", {}).setdefault("schemas", {})

    # Collect every place that holds a schema: (container, key, context name).
    def sites():
        for path, ops in doc.get("paths", {}).items():
            for method, op in ops.items():
                if not isinstance(op, dict):
                    continue
                oid = op.get("operationId", f"{method}{path}")
                for status, resp in (op.get("responses") or {}).items():
                    for media in (resp.get("content") or {}).values():
                        if "schema" in media:
                            yield media, "schema", f"{oid}Response" if status.startswith("2") else f"{oid}Error"
                for media in ((op.get("requestBody") or {}).get("content") or {}).values():
                    if "schema" in media:
                        yield media, "schema", f"{oid}Request"

    # Repeated inside-out passes until no duplicates remain.
    for _ in range(8):
        counts: dict[str, int] = defaultdict(int)
        contexts: dict[str, list[tuple[str, str | None]]] = defaultdict(list)

        def visit(schema, ctx, parent=None, root=False):
            if not isinstance(schema, dict):
                return
            for k, v in (schema.get("properties") or {}).items():
                visit(v, k, None if root else ctx)
            if "items" in schema:
                visit(schema["items"], _singular(ctx), parent)
            for v in schema.get("oneOf", []) + schema.get("anyOf", []) + schema.get("allOf", []):
                visit(v, ctx, parent)
            if isinstance(schema.get("additionalProperties"), dict):
                visit(schema["additionalProperties"], _singular(ctx), parent)
            if _is_candidate(schema):
                key = _canon(schema)
                counts[key] += 1
                contexts[key].append((ctx, parent))

        def name_for(key):
            ctxs = contexts[key]
            own = {c for c, _ in ctxs}
            if len(own) == 1:
                return _pascal(ctxs[0][0])
            # Same type under different names (desktop/mobile): use the common parent (content_urls → ContentUrl).
            parents = {p for _, p in ctxs if p}
            if len(parents) == 1:
                return _pascal(_singular(parents.pop()))
            return _pascal(sorted(own)[0])

        for media, key, ctx in sites():
            visit(media[key], ctx, root=True)
        # Sorted, not a set: names are handed out in a fixed order, so output is reproducible.
        dup = sorted(k for k, n in counts.items() if n >= 2)
        if not dup:
            break

        # Names are reserved as soon as they are assigned (components are only filled in later by
        # replace()), so two different shapes never share one name.
        taken = {name: _canon(s) for name, s in components.items()}
        ref_for: dict[str, str] = {}
        wanted = sorted(dup, key=lambda k: (name_for(k), -counts[k], k))
        for key in wanted:
            base = name_for(key)
            cands = [base]
            parents = sorted({p for _, p in contexts[key] if p})
            if len(parents) == 1:  # distinct shape, same name: qualify by its parent (book.item → BookItem)
                cands.append(_pascal(_singular(parents[0])) + base)
            name = next((c for c in cands if taken.get(c, key) == key), None)
            i = 2
            while name is None:
                if taken.get(f"{base}{i}", key) == key:
                    name = f"{base}{i}"
                i += 1
            taken[name] = key
            ref_for[key] = name

        def replace(schema):
            if not isinstance(schema, dict):
                return schema
            for k in list((schema.get("properties") or {})):
                schema["properties"][k] = replace(schema["properties"][k])
            if "items" in schema:
                schema["items"] = replace(schema["items"])
            for kw in ("oneOf", "anyOf", "allOf"):
                if kw in schema:
                    schema[kw] = [replace(v) for v in schema[kw]]
            if isinstance(schema.get("additionalProperties"), dict):
                schema["additionalProperties"] = replace(schema["additionalProperties"])
            if _is_candidate(schema):
                key = _canon(schema)
                if key in ref_for:
                    name = ref_for[key]
                    if name not in components:
                        components[name] = {k: v for k, v in schema.items() if k != "nullable"}
                    ref = {"$ref": f"#/components/schemas/{name}"}
                    if schema.get("nullable"):
                        return {"allOf": [ref], "nullable": True}
                    return ref
            return schema

        for media, key, _ctx in sites():
            media[key] = replace(media[key])

    if not components:
        doc["components"].pop("schemas")
        if not doc["components"]:
            doc.pop("components")
    return doc
