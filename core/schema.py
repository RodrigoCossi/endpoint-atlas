"""JSON Schema inference (OpenAPI 3.0 dialect) from examples.

`infer` builds the schema of a value; `merge` combines two schemas from the same location:
- field present in only some samples → dropped from `required` (optional);
- field seen as null and as another type → `nullable: true`;
- integer + number → number; truly different types → `oneOf` with one branch per type (disjoint);
  a nullable union becomes `anyOf` with `nullable` on each branch (null matches all of them);
- strings get a `format` (date-time, date, uri, email, uuid, ipv4) when every sample matches.

During inference the schema carries internal keys `x-n` (number of samples) and `x-values`
(string values seen, up to ENUM_TRACK). `finalize` strips those keys and decides:
- `enum` for strings with few repeated values (e.g. "type": "article" | "video");
- `additionalProperties` for objects that are maps keyed by ID ({"123": {...}, "456": {...}}).
Always call `finalize` before writing the schema into a document.
"""
from __future__ import annotations

import re
from typing import Any

MAX_EXAMPLE_LEN = 80
ENUM_TRACK = 12          # how many distinct values to keep per field
ENUM_MAX = 6             # at most this many distinct values to become an enum…
ENUM_MIN_SAMPLES = 4     # …with at least this many samples
ENUM_MAX_LEN = 40        # and short values (free text never becomes an enum)
MAP_MIN_KEYS = 8         # an object with this many "ID-like" keys becomes a map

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
    return bool(s.get("nullable")) and "type" not in s and "oneOf" not in s and "anyOf" not in s


def _strip(s: dict) -> dict:
    return {k: v for k, v in s.items() if not k.startswith("x-")}


def _type_key(s: dict):
    t = s.get("type")
    return "number" if t == "integer" else t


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
        # Union: at most one branch per type (integer + number → number), each merged recursively,
        # so the branches are disjoint (no sample can match two of them).
        uniq: list[dict] = []
        for v in (a.get("oneOf") or [a]) + (b.get("oneOf") or [b]):
            v = {k: val for k, val in v.items() if k != "nullable"}
            for i, u in enumerate(uniq):
                if _type_key(u) == _type_key(v):
                    m = merge(u, v)
                    m.pop("nullable", None)
                    uniq[i] = m
                    break
            else:
                uniq.append(v)
        out = uniq[0] if len(uniq) == 1 else {"oneOf": uniq}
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
    """Removes the internal keys and applies enum / map-by-ID. Returns a new schema."""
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
            s["description"] = (f"Map keyed by ID ({len(props)} keys seen, "
                                f"e.g. {', '.join(list(props)[:3])}).")
        else:
            s["properties"] = {k: finalize(v) for k, v in props.items()}
    if s.get("type") == "array":
        s["items"] = finalize(s.get("items", {}))
    if "oneOf" in s:
        branches = [finalize(v) for v in s.pop("oneOf")]
        if s.pop("nullable", False):
            # OpenAPI 3.0 ignores `nullable` without `type`: put it on each branch; null then matches
            # every branch, so the union must be anyOf.
            s["anyOf"] = [{**v, "nullable": True} for v in branches]
        else:
            s["oneOf"] = branches  # one branch per JSON type: mutually exclusive
    if _is_null_only(s):
        s["description"] = "Always null in the captures (real type unknown)."
    return s


def trim_example(value: Any, max_items: int = 3, max_str: int = 200, depth: int = 0) -> Any:
    """Real example, shortened to fit in a document: lists with up to 3 items, truncated strings.

    E-mails become user@example.com: with a logged-in session, responses carry the account's data.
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
    """Compact shape of a JSON value (types instead of values), for logs and for the LLM."""
    if depth >= max_depth:
        return "…"
    if isinstance(value, dict):
        return {k: shape(v, depth + 1, max_depth) for k, v in value.items()}
    if isinstance(value, list):
        return [shape(value[0], depth + 1, max_depth)] if value else []
    if value is None:
        return "null"
    return type(value).__name__
