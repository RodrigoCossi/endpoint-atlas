"""Pós-processamento de documentos OpenAPI: tipos repetidos viram `components/schemas` + `$ref`.

Um objeto (≥ MIN_PROPS propriedades) que aparece igual em ≥ 2 lugares é extraído uma vez, com nome
tirado do contexto (`author` → `Author`, `items[]` → `Item`, corpo de resposta → `<operationId>Response`).
Processa de dentro para fora, então pais que só diferem por filhos já extraídos também se fundem.
OpenAPI 3.0 ignora irmãos de `$ref`; um uso anulável vira `allOf: [$ref]` + `nullable: true`.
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
    """Devolve uma cópia do documento com objetos repetidos em components/schemas."""
    doc = copy.deepcopy(doc)
    components = doc.setdefault("components", {}).setdefault("schemas", {})

    # Coleta todos os pontos onde há schema: (container, chave, nome de contexto).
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

    # Passes repetidos de dentro para fora até não haver mais duplicatas.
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
            for v in schema.get("oneOf", []) + schema.get("allOf", []):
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
            # Mesmo tipo sob nomes diferentes (desktop/mobile): usa o pai em comum (content_urls → ContentUrl).
            parents = {p for _, p in ctxs if p}
            if len(parents) == 1:
                return _pascal(_singular(parents.pop()))
            return _pascal(sorted(own)[0])

        for media, key, ctx in sites():
            visit(media[key], ctx, root=True)
        dup = {k for k, n in counts.items() if n >= 2}
        if not dup:
            break

        ref_for: dict[str, str] = {}
        for key in dup:
            base = name_for(key)
            name, i = base, 2
            while name in components and _canon(components[name]) != key:
                name = f"{base}{i}"
                i += 1
            ref_for[key] = name

        def replace(schema):
            if not isinstance(schema, dict):
                return schema
            for k in list((schema.get("properties") or {})):
                schema["properties"][k] = replace(schema["properties"][k])
            if "items" in schema:
                schema["items"] = replace(schema["items"])
            for kw in ("oneOf", "allOf"):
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
