"""Inferência de JSON Schema (dialeto OpenAPI 3.0) a partir de exemplos.

`infer` gera o schema de um valor; `merge` junta dois schemas do mesmo lugar:
- campo presente em só parte das amostras → sai de `required` (opcional);
- campo visto como null e como outro tipo → `nullable: true`;
- integer + number → number; tipos realmente diferentes → `oneOf`;
- strings ganham `format` (date-time, date, uri, email, uuid, ipv4) quando todas as amostras batem.

Durante a inferência o schema carrega chaves internas `x-n` (quantas amostras) e `x-values`
(valores de string vistos, até ENUM_TRACK). `finalize` tira essas chaves e decide:
- `enum` para strings com poucos valores repetidos (ex.: "type": "article" | "video");
- `additionalProperties` para objetos que são mapas por ID ({"123": {...}, "456": {...}}).
Sempre chame `finalize` antes de escrever o schema num documento.
"""
from __future__ import annotations

import re
from typing import Any

MAX_EXAMPLE_LEN = 80
ENUM_TRACK = 12          # quantos valores distintos guardar por campo
ENUM_MAX = 6             # no máximo isto de valores distintos para virar enum…
ENUM_MIN_SAMPLES = 4     # …com pelo menos isto de amostras
ENUM_MAX_LEN = 40        # e valores curtos (texto livre não vira enum)
MAP_MIN_KEYS = 8         # objeto com tantas chaves "de ID" vira mapa

_FORMATS = [
    ("date-time", re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")),
    ("date", re.compile(r"^\d{4}-\d{2}-\d{2}$")),
    ("uuid", re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)),
    ("email", re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")),
    ("uri", re.compile(r"^https?://\S+$")),
    ("ipv4", re.compile(r"^(\d{1,3}\.){3}\d{1,3}$")),
]
_ID_KEY = re.compile(r"^(\d+|[0-9a-f]{8,}|[0-9a-f-]{36}|[A-Za-z0-9_-]{16,})$", re.I)


def string_format(value: str) -> str | None:
    for name, rx in _FORMATS:
        if rx.match(value):
            return name
    return None


EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")


def _example(value: Any) -> Any:
    if isinstance(value, str):
        value = EMAIL_RE.sub("user@example.com", value)
    if isinstance(value, str) and len(value) > MAX_EXAMPLE_LEN:
        return value[:MAX_EXAMPLE_LEN] + "…"
    return value


def infer(value: Any) -> dict:
    if value is None:
        return {"nullable": True, "x-n": 1}
    if isinstance(value, bool):
        return {"type": "boolean", "x-n": 1}
    if isinstance(value, int):
        return {"type": "integer", "x-n": 1}
    if isinstance(value, float):
        return {"type": "number", "x-n": 1}
    if isinstance(value, str):
        out = {"type": "string", "example": _example(value), "x-n": 1, "x-values": [_example(value)]}
        fmt = string_format(value)
        if fmt:
            out["format"] = fmt
        return out
    if isinstance(value, list):
        items: dict | None = None
        for v in value:
            s = infer(v)
            items = s if items is None else merge(items, s)
        return {"type": "array", "items": items or {}, "x-n": 1}
    if isinstance(value, dict):
        props = {k: infer(v) for k, v in value.items()}
        out = {"type": "object", "properties": props, "x-n": 1}
        if props:
            out["required"] = sorted(props)
        return out
    return {}


def _is_null_only(s: dict) -> bool:
    return bool(s.get("nullable")) and "type" not in s and "oneOf" not in s


def _strip(s: dict) -> dict:
    return {k: v for k, v in s.items() if not k.startswith("x-")}


def merge(a: dict, b: dict) -> dict:
    if not a:
        return b
    if not b:
        return a
    n = a.get("x-n", 1) + b.get("x-n", 1)
    if _is_null_only(a):
        return {**b, "nullable": True, "x-n": n}
    if _is_null_only(b):
        return {**a, "nullable": True, "x-n": n}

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
    elif ta == tb == "string":
        out = {"type": "string"}
        if "example" in a:
            out["example"] = a["example"]
        if a.get("format") and a.get("format") == b.get("format"):
            out["format"] = a["format"]
        va, vb = a.get("x-values"), b.get("x-values")
        if va is not None and vb is not None:
            vals = list(dict.fromkeys(va + vb))
            out["x-values"] = vals if len(vals) <= ENUM_TRACK else None
        else:
            out["x-values"] = None
    elif ta == tb and ta is not None:
        out = {"type": ta}
    elif {ta, tb} == {"integer", "number"}:
        out = {"type": "number"}
    else:
        variants = (a.get("oneOf") or [a]) + (b.get("oneOf") or [b])
        uniq: list[dict] = []
        for v in variants:
            v = {k: val for k, val in _strip(v).items() if k != "nullable"}
            if v not in uniq:
                uniq.append(v)
        out = {"oneOf": uniq}
    if nullable:
        out["nullable"] = True
    out["x-n"] = n
    return out


def infer_many(values: list[Any]) -> dict:
    schema: dict = {}
    for v in values:
        schema = merge(schema, infer(v))
    return finalize(schema)


def finalize(schema: dict) -> dict:
    """Remove as chaves internas e aplica enum / mapa-por-ID. Devolve um schema novo."""
    if not isinstance(schema, dict):
        return schema
    s = dict(schema)
    n = s.pop("x-n", 1)
    values = s.pop("x-values", None)

    if s.get("type") == "string" and values and "format" not in s:
        if (len(values) <= ENUM_MAX and n >= ENUM_MIN_SAMPLES and n >= 2 * len(values)
                and all(len(v) <= ENUM_MAX_LEN for v in values)):
            s["enum"] = sorted(values)
            s.pop("example", None)

    if s.get("type") == "object":
        props = s.get("properties", {})
        if len(props) >= MAP_MIN_KEYS and all(_ID_KEY.match(k) for k in props):
            merged: dict = {}
            for v in props.values():
                merged = merge(merged, v)
            s.pop("properties")
            s.pop("required", None)
            s["additionalProperties"] = finalize(merged)
            s["description"] = (f"Mapa indexado por ID ({len(props)} chaves vistas, "
                                f"ex.: {', '.join(list(props)[:3])}).")
        else:
            s["properties"] = {k: finalize(v) for k, v in props.items()}
    if s.get("type") == "array":
        s["items"] = finalize(s.get("items", {}))
    if "oneOf" in s:
        s["oneOf"] = [finalize(v) for v in s["oneOf"]]
    if _is_null_only(s):
        s["description"] = "Sempre null nas capturas (tipo real desconhecido)."
    return s


def trim_example(value: Any, max_items: int = 3, max_str: int = 200, depth: int = 0) -> Any:
    """Exemplo real, encurtado para caber num documento: listas com até 3 itens, strings cortadas.

    E-mails viram user@example.com: com sessão logada, as respostas trazem os dados da conta.
    """
    if depth > 8:
        return "…"
    if isinstance(value, dict):
        return {k: trim_example(v, max_items, max_str, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [trim_example(v, max_items, max_str, depth + 1) for v in value[:max_items]]
    if isinstance(value, str):
        value = EMAIL_RE.sub("user@example.com", value)
        if len(value) > max_str:
            return value[:max_str] + "…"
    return value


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
