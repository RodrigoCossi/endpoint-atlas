"""Inferência de JSON Schema (dialeto OpenAPI 3.0) a partir de exemplos.

`infer` gera o schema de um valor; `merge` junta dois schemas do mesmo lugar:
- campo presente em só parte das amostras → sai de `required` (opcional);
- campo visto como null e como outro tipo → `nullable: true`;
- integer + number → number; tipos realmente diferentes → `oneOf`.
"""
from __future__ import annotations

from typing import Any

MAX_EXAMPLE_LEN = 80


def _example(value: Any) -> Any:
    if isinstance(value, str) and len(value) > MAX_EXAMPLE_LEN:
        return value[:MAX_EXAMPLE_LEN] + "…"
    return value


def infer(value: Any) -> dict:
    if value is None:
        return {"nullable": True}
    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, int):
        return {"type": "integer"}
    if isinstance(value, float):
        return {"type": "number"}
    if isinstance(value, str):
        return {"type": "string", "example": _example(value)}
    if isinstance(value, list):
        items: dict | None = None
        for v in value:
            s = infer(v)
            items = s if items is None else merge(items, s)
        return {"type": "array", "items": items or {}}
    if isinstance(value, dict):
        props = {k: infer(v) for k, v in value.items()}
        out: dict = {"type": "object", "properties": props}
        if props:
            out["required"] = sorted(props)
        return out
    return {}


def _is_null_only(s: dict) -> bool:
    return s.get("nullable") and "type" not in s and "oneOf" not in s


def merge(a: dict, b: dict) -> dict:
    if not a:
        return b
    if not b:
        return a
    if _is_null_only(a):
        return {**b, "nullable": True}
    if _is_null_only(b):
        return {**a, "nullable": True}

    nullable = a.get("nullable") or b.get("nullable")
    ta, tb = a.get("type"), b.get("type")

    if ta == tb == "object":
        pa, pb = a.get("properties", {}), b.get("properties", {})
        props = {}
        for k in list(pa) + [k for k in pb if k not in pa]:
            if k in pa and k in pb:
                props[k] = merge(pa[k], pb[k])
            else:
                props[k] = pa.get(k) or pb.get(k)
        required = sorted(set(a.get("required", [])) & set(b.get("required", [])))
        out = {"type": "object", "properties": props}
        if required:
            out["required"] = required
    elif ta == tb == "array":
        out = {"type": "array", "items": merge(a.get("items", {}), b.get("items", {}))}
    elif ta == tb and ta is not None:
        out = {"type": ta}
        if "example" in a:
            out["example"] = a["example"]
    elif {ta, tb} == {"integer", "number"}:
        out = {"type": "number"}
    else:
        variants = [s for s in (a.get("oneOf") or [a]) + (b.get("oneOf") or [b])]
        uniq: list[dict] = []
        for v in variants:
            v = {k: val for k, val in v.items() if k != "nullable"}
            if v not in uniq:
                uniq.append(v)
        out = {"oneOf": uniq}
    if nullable:
        out["nullable"] = True
    return out


def infer_many(values: list[Any]) -> dict:
    schema: dict = {}
    for v in values:
        schema = merge(schema, infer(v))
    return schema


def shape(value: Any, depth: int = 0, max_depth: int = 6) -> Any:
    """Forma compacta de um JSON (tipos no lugar dos valores), para logs e para o LLM."""
    if depth >= max_depth:
        return "…"
    if isinstance(value, dict):
        return {k: shape(v, depth + 1, max_depth) for k, v in value.items()}
    if isinstance(value, list):
        return [shape(value[0], depth + 1, max_depth)] if value else []
    if value is None:
        return "null"
    return type(value).__name__
