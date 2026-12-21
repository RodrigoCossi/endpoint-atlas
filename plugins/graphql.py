"""GraphQL plugin: introspection when the endpoint allows it; otherwise a reconstructed partial schema.

Per endpoint (host+path):
1. Tries introspection (`__schema`). If it answers, saves the full schema (SDL + JSON).
2. If not, rebuilds a partial schema by combining the selections of the captured queries with the
   shapes of the responses (`__typename` gives the real type name when the client asks for it).
3. Hash-only persisted queries: records hash, variables and response shape, marked as
   "no query text".
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import parse_qsl

from core import schema as js
from core.har import (
    MASK,
    header_map,
    is_sensitive_name,
    mask_json,
    query_params,
    request_json,
    response_json,
    url_parts,
)
from core.plugin import Plugin, register

from .gql_lang import (
    Field,
    FragmentSpread,
    GraphQLSyntaxError,
    InlineFragment,
    Var,
    _Enum,
    parse,
    tokenize_spans,
)

NO_QUERY_TEXT = "no query text"

# ---------------------------------------------------------------- detection and extraction


def _payloads(entry: dict) -> list[dict]:
    """GraphQL payloads of the request (JSON POST, batched POST or GET with query string)."""
    body = request_json(entry)
    if isinstance(body, dict):
        return [body]
    if isinstance(body, list) and body and all(isinstance(b, dict) for b in body):
        return body
    if entry["request"]["method"].upper() == "GET":
        qp = dict(query_params(entry))
        if "query" in qp or "extensions" in qp or "operationName" in qp:
            p: dict[str, Any] = {}
            for k in ("query", "operationName"):
                if k in qp:
                    p[k] = qp[k]
            for k in ("variables", "extensions"):
                if k in qp:
                    try:
                        p[k] = json.loads(qp[k])
                    except ValueError:
                        p[k] = qp[k]
            return [p]
    return []


def _parses(text: Any) -> bool:
    """True when `text` is a GraphQL document with at least one operation."""
    if not isinstance(text, str) or not text.strip():
        return False
    try:
        return bool(parse(text).operations)
    except (GraphQLSyntaxError, RecursionError, IndexError):
        return False


def _is_persisted(p: dict, json_body: bool) -> bool:
    ext = p.get("extensions")
    pq = ext.get("persistedQuery") if isinstance(ext, dict) else None
    if isinstance(pq, dict) and isinstance(pq.get("sha256Hash"), str):
        return True
    if isinstance(p.get("operationName"), str) and p["operationName"]:
        if json_body:
            return "variables" in p or "extensions" in p
        # GET: the encoded variables/extensions must at least decode to JSON objects.
        return isinstance(p.get("variables"), dict) or isinstance(ext, dict)
    return False


def _is_gql_payload(p: dict, json_body: bool = True) -> bool:
    """Proof of GraphQL: a parseable document or a known persisted-query shape (R04).

    A string-valued `query` or a lone `operationName` is not enough: REST APIs use both.
    """
    return _parses(p.get("query")) or _is_persisted(p, json_body)


_GQL_PATH_RE = re.compile(r"graphql|gql", re.I)
_GQL_SEGMENT_RE = re.compile(r"(^|/)(graphql|gql)(/|$)", re.I)


def _gql_envelope(entry: dict) -> bool:
    resp = response_json(entry)
    items = resp if isinstance(resp, list) and resp else [resp]
    return all(isinstance(r, dict) and r and set(r) <= {"data", "errors", "extensions"}
               and ("data" in r or "errors" in r) for r in items)


def is_graphql(entry: dict) -> bool:
    """Classifies conservatively; a false positive costs a REST endpoint and an introspection request.

    GraphQL when: the payload is a parseable document or a persisted-query shape; or the path has a
    `graphql`/`gql` hint and the response is a GraphQL envelope (`data`/`errors`); or a path segment
    is exactly `graphql`/`gql` (e.g. `/graphql`, `/api/gql`) — a dedicated endpoint.
    """
    json_body = isinstance(request_json(entry), (dict, list))
    if any(_is_gql_payload(p, json_body) for p in _payloads(entry)):
        return True
    path = url_parts(entry).path
    if _GQL_PATH_RE.search(path) and _gql_envelope(entry):
        return True
    return bool(_GQL_SEGMENT_RE.search(path))


# ---------------------------------------------------------------- redaction (R01)


def _mask_tokens(src: str) -> str:
    """Replaces literals given to sensitive argument/field names with `"***"`, keeping everything else.

    Handles `password: "x"`, input objects `{token: "x"}`, lists `tokens: ["a", "b"]`, block strings
    and variable defaults `$apiKey: String = "x"`. Anything nested under a sensitive name is masked.
    """
    spans = list(tokenize_spans(src))
    out, last = [], 0
    stack: list[bool] = []  # per open ( [ {: is everything inside sensitive?
    pending: bool | None = None  # sensitivity of the name just before `:` / `=`
    prev_names: list[str] = []
    var_name: str | None = None  # last `$name` in a variable definition
    for idx, (kind, text, start, end) in enumerate(spans):
        inside = any(stack)
        if kind == "punct" and text in "([{":
            stack.append(bool(pending) or inside)
            pending = None
            continue
        if kind == "punct" and text in ")]}":
            if stack:
                stack.pop()
            pending = None
            continue
        if kind == "punct" and text == ":":
            name = prev_names[-1] if prev_names else ""
            pending = is_sensitive_name(name)
            continue
        if kind == "punct" and text == "$":
            nxt = spans[idx + 1] if idx + 1 < len(spans) else None
            if nxt and nxt[0] == "name" and idx + 2 < len(spans) and spans[idx + 2][1] == ":":
                var_name = nxt[1]
            continue
        if kind == "punct" and text == "=":
            pending = bool(var_name and is_sensitive_name(var_name))
            continue
        if kind == "name":
            prev_names.append(text)
            pending = None  # an alias target, a variable's type or an enum value: nothing to mask
            continue
        if kind in ("string", "block", "number") and (pending or inside):
            out.append(src[last:start])
            out.append('"' + MASK + '"')
            last = end
        if not inside:
            pending = None
    out.append(src[last:])
    return "".join(out)


_LITERAL_RE = re.compile(
    r'(?P<key>\$?[_A-Za-z][_0-9A-Za-z]*)(?P<sep>\s*(?::\s*[_A-Za-z!\[\]]*\s*=|:)\s*)'
    r'(?P<val>"""(?:\\"""|[^"]|"(?!""))*"""|"(?:\\.|[^"\\\n])*"|-?\d[\d.eE+-]*)'
)


def _mask_regex(src: str) -> str:
    def repl(m):
        if is_sensitive_name(m.group("key").lstrip("$")):
            return m.group("key") + m.group("sep") + '"' + MASK + '"'
        return m.group(0)
    return _LITERAL_RE.sub(repl, src)


def mask_query_literals(query: Any) -> Any:
    """Masks credentials written inline in GraphQL text (tokenizer; regex fallback if it fails)."""
    if not isinstance(query, str) or not query:
        return query
    try:
        return _mask_tokens(query)
    except GraphQLSyntaxError:
        return _mask_regex(query)


def _mask_vars(v: Any) -> Any:
    if isinstance(v, str):
        try:
            decoded = json.loads(v)
        except ValueError:
            return v
        return json.dumps(mask_json(decoded), ensure_ascii=False) if isinstance(decoded, (dict, list)) else v
    return mask_json(v)


# ---------------------------------------------------------------- captured operations


@dataclass
class CapturedOp:
    endpoint: str
    name: str | None
    query: str | None
    sha256: str | None
    variables: Any
    response: Any
    status: int


def extract_ops(entry: dict) -> list[CapturedOp]:
    u = url_parts(entry)
    endpoint = f"{u.scheme}://{u.netloc}{u.path}"
    resp = response_json(entry)
    payloads = _payloads(entry)
    responses = resp if isinstance(resp, list) and len(payloads) > 1 else [resp] * max(len(payloads), 1)
    ops = []
    for p, r in zip(payloads, responses):
        ext = p.get("extensions") if isinstance(p.get("extensions"), dict) else {}
        pq = ext.get("persistedQuery") or {}
        ops.append(CapturedOp(
            endpoint=endpoint,
            name=p.get("operationName"),
            query=mask_query_literals(p.get("query"))
            if isinstance(p.get("query"), str) and p.get("query").strip() else None,
            sha256=pq.get("sha256Hash"),
            variables=_mask_vars(p.get("variables")),
            response=r,
            status=entry["response"].get("status", 0),
        ))
    return ops


# ---------------------------------------------------------------- reconstruction


def _pascal(name: str) -> str:
    parts = re.split(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])", name)
    s = "".join(p[:1].upper() + p[1:] for p in parts if p)
    return s or "Unnamed"


def _singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def _scalar_of(values: list) -> str:
    kinds = set()
    for v in values:
        if v is None:
            continue
        if isinstance(v, bool):
            kinds.add("Boolean")
        elif isinstance(v, int):
            kinds.add("Int")
        elif isinstance(v, float):
            kinds.add("Float")
        elif isinstance(v, str):
            kinds.add("String")
        else:
            kinds.add("Unknown")
    if not kinds:
        return "Unknown"
    if kinds == {"Int", "Float"}:
        return "Float"
    return kinds.pop() if len(kinds) == 1 else "Unknown"


def _literal_type(v: Any) -> str:
    if isinstance(v, list):
        return f"[{_literal_type(v[0]) if v else 'Unknown'}]"
    if isinstance(v, _Enum) or isinstance(v, dict) or v is None:
        return "Unknown"
    return _scalar_of([v])


def _better(old: str | None, new: str) -> str:
    """Combines two observations of the same field: the known type beats `Unknown`."""
    if not old:
        return new
    if "Unknown" in new and "Unknown" not in old:
        return old
    if "Unknown" in old and "Unknown" not in new:
        return new
    if {old.strip("[]"), new.strip("[]")} == {"Int", "Float"}:
        return old.replace("Int", "Float")
    return old


@dataclass
class FieldInfo:
    type: str | None = None
    args: dict[str, str] = field(default_factory=dict)
    # "query": seen in a selection with text; "response": only inferred from a response (hash-only query).
    sources: set[str] = field(default_factory=set)


class SchemaBuilder:
    def __init__(self):
        self.types: dict[str, dict[str, FieldInfo]] = defaultdict(dict)
        self.unions: dict[str, set[str]] = defaultdict(set)
        self.abstract: dict[str, set[str]] = defaultdict(set)  # fragment condition → concrete types
        self.op_count = 0
        self.response_only_ops: list[str] = []

    def add(self, op: CapturedOp) -> bool:
        if not op.query:
            return False
        try:
            doc = parse(op.query)
        except GraphQLSyntaxError:
            return False
        operation = doc.operation(op.name)
        if operation is None:
            return False
        root = {"query": "Query", "mutation": "Mutation", "subscription": "Subscription"}[operation.kind]
        data = op.response.get("data") if isinstance(op.response, dict) else None
        items = [data] if isinstance(data, dict) else []
        self._walk(operation.selections, items, root, doc.fragments, operation.variables)
        self.op_count += 1
        return True

    def _walk(self, sels, items, type_name, fragments, var_defs):
        fields = self.types[type_name]
        for sel in sels:
            if isinstance(sel, Field):
                if sel.name.startswith("__"):
                    continue
                self._field(sel, items, type_name, fields, fragments, var_defs)
            elif isinstance(sel, (InlineFragment, FragmentSpread)):
                if isinstance(sel, FragmentSpread):
                    frag = fragments.get(sel.name)
                    if frag is None:
                        continue
                    cond, sub = frag.type_condition, frag.selections
                else:
                    cond, sub = sel.type_condition, sel.selections
                if not cond or cond == type_name:
                    self._walk(sub, items, type_name, fragments, var_defs)
                    continue
                # Fragment on another type (interface/union or another concrete type): only applies
                # to the objects that returned its fields.
                keys = {s.key for s in sub if isinstance(s, Field)}
                applicable = [d for d in items if not keys or any(k in d for k in keys)]
                if applicable:
                    self.abstract[cond].add(type_name)
                    self._walk(sub, applicable, type_name, fragments, var_defs)
                elif not items:
                    # No data: document the fields on the condition type.
                    self._walk(sub, [], cond, fragments, var_defs)

    def _merge_object_type(self, fi: FieldInfo, fname: str, child: str, is_list: bool) -> None:
        """Records that field `fname` returned object type `child` (a concrete type or a union).

        Shared by query-based and response-only inference: a field seen with different concrete
        types across captures becomes `<Field>Union`; list shape is kept.
        """
        list_wrap = is_list or bool(fi.type and fi.type.startswith("["))
        old = fi.type.strip("[]") if fi.type else None
        if old in (None, "Unknown", child):
            fi.type = f"[{child}]" if list_wrap else child
        elif old in BUILTIN_SCALARS:
            return  # seen as a scalar before: an object type here is ambiguous, keep the scalar
        elif old in self.unions:
            if child in self.unions:
                self.unions[old].update(self.unions[child])
            else:
                self.unions[old].add(child)
        elif child in self.unions:
            self.unions[child].add(old)
            fi.type = f"[{child}]" if list_wrap else child
        else:
            # Two different object types on the same field, in different captures → union.
            u = f"{_pascal(fname)}Union"
            self.unions[u].update({old, child})
            fi.type = f"[{u}]" if list_wrap else u

    def _field(self, sel: Field, items, type_name, fields, fragments, var_defs):
        fi = fields.setdefault(sel.name, FieldInfo())
        fi.sources.add("query")
        for arg, val in sel.args.items():
            t = var_defs.get(val.name, "Unknown") if isinstance(val, Var) else _literal_type(val)
            fi.args[arg] = _better(fi.args.get(arg), t)

        values = [d[sel.key] for d in items if isinstance(d, dict) and sel.key in d]
        is_list = any(isinstance(v, list) for v in values)
        flat = []
        for v in values:
            flat.extend(v if isinstance(v, list) else [v])

        if sel.selections is None:
            t = _scalar_of(flat)
            fi.type = _better(fi.type, f"[{t}]" if is_list else t)
            return

        objs = [o for o in flat if isinstance(o, dict)]
        typenames = sorted({o["__typename"] for o in objs if o.get("__typename")})
        default = _pascal(_singular(sel.name) if is_list else sel.name)
        if len(typenames) > 1:
            child = f"{_pascal(sel.name)}Union"
            self.unions[child].update(typenames)
        elif typenames:
            child = typenames[0]
        elif fi.type:
            child = fi.type.strip("[]")
        else:
            child = default
        self._merge_object_type(fi, sel.name, child, is_list)

        groups: dict[str, list] = defaultdict(list)
        for o in objs:
            groups[o.get("__typename") or child].append(o)
        if not groups:
            groups[child] = []
        for tname, group in groups.items():
            if tname in self.unions:
                continue
            self._walk(sel.selections, group, tname, fragments, var_defs)

    def add_response_only(self, op: CapturedOp) -> bool:
        """Persisted query without text: infers types and fields from the response alone.

        Without the text, arguments and aliases are unknown (a response key may be an
        alias); fields inferred this way are marked in the SDL.
        """
        data = op.response.get("data") if isinstance(op.response, dict) else None
        if not isinstance(data, dict) or not data:
            return False
        name = op.name or ""
        root = "Mutation" if re.search(r"mutation$|^(update|create|delete|set|add|remove|send|connect)",
                                        name, re.I) else "Query"
        self._walk_data(data, root)
        self.response_only_ops.append(name or "(unnamed)")
        return True

    def _walk_data(self, obj: dict, type_name: str):
        fields = self.types[type_name]
        for key, value in obj.items():
            if key.startswith("__"):
                continue
            fi = fields.setdefault(key, FieldInfo())
            fi.sources.add("response")
            is_list = isinstance(value, list)
            items = value if is_list else [value]
            objs = [o for o in items if isinstance(o, dict)]
            if objs:
                typenames = sorted({o["__typename"] for o in objs if o.get("__typename")})
                if len(typenames) > 1:
                    child = f"{_pascal(key)}Union"
                    self.unions[child].update(typenames)
                elif typenames:
                    child = typenames[0]
                elif fi.type and fi.type.strip("[]") not in ("Unknown",) and fi.type.strip("[]")[:1].isupper() \
                        and fi.type.strip("[]") not in ("String", "Int", "Float", "Boolean", "ID"):
                    child = fi.type.strip("[]")
                else:
                    child = _pascal(_singular(key) if is_list else key)
                self._merge_object_type(fi, key, child, is_list)
                for o in objs:
                    tname = o.get("__typename") or child
                    if tname not in self.unions:
                        self._walk_data(o, tname)
            else:
                t = _scalar_of(items)
                fi.type = _better(fi.type, f"[{t}]" if is_list else t)

    def to_sdl(self, header: str = "") -> str:
        lines = [header.rstrip(), ""] if header else []
        uses_unknown = False
        roots = [t for t in ("Query", "Mutation", "Subscription") if t in self.types]
        others = sorted(t for t in self.types if t not in roots and t not in self.unions)
        for tname in roots + others:
            fields = self.types[tname]
            members = sorted(self.abstract.get(tname, ()))
            if not fields:
                continue
            note = f"  # seen as a fragment on: {', '.join(members)}" if members else ""
            lines.append(f"type {tname} {{{note}")
            for fname, fi in sorted(fields.items()):
                ftype = fi.type or "Unknown"
                args = ""
                if fi.args:
                    args = "(" + ", ".join(f"{a}: {t}" for a, t in sorted(fi.args.items())) + ")"
                uses_unknown |= "Unknown" in ftype or "Unknown" in args
                note = "  # ← from response" if fi.sources == {"response"} else ""
                lines.append(f"  {fname}{args}: {ftype}{note}")
            lines.append("}")
            lines.append("")
        for uname, members in sorted(self.unions.items()):
            lines.append(f"union {uname} = {' | '.join(sorted(members))}")
            lines.append("")
        if uses_unknown:
            # `lines` starts with [header, ""] when there is a header.
            lines.insert(2 if header else 0,
                         "scalar Unknown  # type not observed (only null, enum or input object)\n")
        return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------- introspection

INTROSPECTION_QUERY = """
query IntrospectionQuery {
  __schema {
    queryType { name } mutationType { name } subscriptionType { name }
    types { ...FullType }
  }
}
fragment FullType on __Type {
  kind name description
  fields(includeDeprecated: true) {
    name description args { ...InputValue } type { ...TypeRef } isDeprecated deprecationReason
  }
  inputFields { ...InputValue }
  interfaces { ...TypeRef }
  enumValues(includeDeprecated: true) { name description isDeprecated deprecationReason }
  possibleTypes { ...TypeRef }
}
fragment InputValue on __InputValue { name description type { ...TypeRef } defaultValue }
fragment TypeRef on __Type {
  kind name ofType { kind name ofType { kind name ofType { kind name ofType { kind name
  ofType { kind name ofType { kind name ofType { kind name } } } } } } }
}
"""

BUILTIN_SCALARS = {"String", "Int", "Float", "Boolean", "ID"}


def _type_ref(t: dict) -> str:
    if t["kind"] == "NON_NULL":
        return _type_ref(t["ofType"]) + "!"
    if t["kind"] == "LIST":
        return "[" + _type_ref(t["ofType"]) + "]"
    return t["name"]


def _desc(d: str | None, indent: str) -> list[str]:
    if not d:
        return []
    d = d.replace('"""', '\\"""')
    return [f'{indent}"""{d}"""'] if "\n" not in d else [f'{indent}"""', *[indent + l for l in d.splitlines()], f'{indent}"""']


def _args(args: list[dict]) -> str:
    if not args:
        return ""
    parts = []
    for a in args:
        s = f"{a['name']}: {_type_ref(a['type'])}"
        if a.get("defaultValue") is not None:
            s += f" = {a['defaultValue']}"
        parts.append(s)
    return "(" + ", ".join(parts) + ")"


def _deprecated(item: dict) -> str:
    if not item.get("isDeprecated"):
        return ""
    reason = item.get("deprecationReason")
    return f" @deprecated(reason: {json.dumps(reason)})" if reason else " @deprecated"


def introspection_to_sdl(result: dict) -> str:
    sch = result["data"]["__schema"] if "data" in result else result["__schema"]
    out: list[str] = []
    roots = {k: (sch.get(k) or {}).get("name") for k in ("queryType", "mutationType", "subscriptionType")}
    std = roots["queryType"] in (None, "Query") and roots["mutationType"] in (None, "Mutation") \
        and roots["subscriptionType"] in (None, "Subscription")
    if not std:
        out.append("schema {")
        for k, op in (("queryType", "query"), ("mutationType", "mutation"), ("subscriptionType", "subscription")):
            if roots[k]:
                out.append(f"  {op}: {roots[k]}")
        out += ["}", ""]
    for t in sorted(sch["types"], key=lambda x: x["name"]):
        name, kind = t["name"], t["kind"]
        if name.startswith("__") or (kind == "SCALAR" and name in BUILTIN_SCALARS):
            continue
        out += _desc(t.get("description"), "")
        if kind == "SCALAR":
            out.append(f"scalar {name}")
        elif kind == "UNION":
            out.append(f"union {name} = " + " | ".join(p["name"] for p in t.get("possibleTypes") or []))
        elif kind == "ENUM":
            out.append(f"enum {name} {{")
            for v in t.get("enumValues") or []:
                out += _desc(v.get("description"), "  ")
                out.append(f"  {v['name']}{_deprecated(v)}")
            out.append("}")
        elif kind == "INPUT_OBJECT":
            out.append(f"input {name} {{")
            for f in t.get("inputFields") or []:
                out += _desc(f.get("description"), "  ")
                dv = f" = {f['defaultValue']}" if f.get("defaultValue") is not None else ""
                out.append(f"  {f['name']}: {_type_ref(f['type'])}{dv}")
            out.append("}")
        else:
            word = "interface" if kind == "INTERFACE" else "type"
            impl = t.get("interfaces") or []
            impl_s = " implements " + " & ".join(i["name"] for i in impl) if impl else ""
            out.append(f"{word} {name}{impl_s} {{")
            for f in t.get("fields") or []:
                out += _desc(f.get("description"), "  ")
                out.append(f"  {f['name']}{_args(f.get('args'))}: {_type_ref(f['type'])}{_deprecated(f)}")
            out.append("}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


Poster = Callable[[str, dict, dict], Any]


def http_post_json(url: str, body: dict, headers: dict) -> Any:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json", **headers},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


# Client headers that gateways often require and that are not secrets.
_CLIENT_HEADER_RE = re.compile(r"^(x-|apollo|apollographql-|nyt-|client-|graphql-)", re.I)


def try_introspection(endpoint: str, sample_headers: dict, post: Poster = http_post_json) -> dict | None:
    headers = {k: v for k, v in sample_headers.items()
               if _CLIENT_HEADER_RE.match(k) and not is_sensitive_name(k) and v != MASK}
    try:
        result = post(endpoint, {"query": INTROSPECTION_QUERY, "operationName": "IntrospectionQuery"}, headers)
    except Exception:
        return None
    if isinstance(result, dict) and isinstance(result.get("data"), dict) \
            and isinstance(result["data"].get("__schema"), dict):
        return result
    return None


# ---------------------------------------------------------------- plugin


@dataclass
class EndpointState:
    url: str
    ops: list[CapturedOp] = field(default_factory=list)
    headers: dict = field(default_factory=dict)
    introspection: dict | None = None
    introspection_tried: bool = False


@register
class GraphQLPlugin(Plugin):
    name = "graphql"
    priority = 10

    def __init__(self, introspect: bool = True, post: Poster = http_post_json, **options):
        super().__init__(**options)
        self.introspect = introspect
        self.post = post
        self.endpoints: dict[str, EndpointState] = {}
        # Filled in by the LLM step: (endpoint, operationName) → description.
        self.descriptions: dict[tuple, str] = {}

    def detect(self, entry: dict) -> bool:
        return is_graphql(entry)

    def ingest(self, entries: list[dict]) -> None:
        for e in entries:
            for op in extract_ops(e):
                st = self.endpoints.setdefault(op.endpoint, EndpointState(op.endpoint))
                st.ops.append(op)
                if not st.headers:
                    st.headers = header_map(e["request"].get("headers"))
        for st in self.endpoints.values():
            if self.introspect and not st.introspection_tried:
                st.introspection_tried = True
                st.introspection = try_introspection(st.url, st.headers, self.post)

    # ------------------------------------------------------------ per-endpoint analysis

    @staticmethod
    def resolve_hashes(ops: list[CapturedOp]) -> dict[str, str]:
        """Automatic persisted queries (APQ): the client sometimes sends hash + text once."""
        known = {}
        for op in ops:
            if op.sha256 and op.query:
                known[op.sha256] = op.query
        return known

    def _operations_table(self, st: EndpointState) -> tuple[list[dict], list[dict]]:
        known = self.resolve_hashes(st.ops)
        named: dict[tuple, dict] = {}
        persisted: dict[str, dict] = {}
        for op in st.ops:
            text = op.query or (known.get(op.sha256) if op.sha256 else None)
            if text is None and op.sha256:
                p = persisted.setdefault(op.sha256, {
                    "sha256Hash": op.sha256,
                    "operationName": op.name,
                    "note": NO_QUERY_TEXT,
                    "count": 0,
                    "variables_examples": [],
                    "response_shape": {},
                })
                p["count"] += 1
                if op.variables is not None and len(p["variables_examples"]) < 3 \
                        and op.variables not in p["variables_examples"]:
                    p["variables_examples"].append(op.variables)
                if op.response is not None:
                    p["response_shape"] = js.merge(p["response_shape"], js.infer(op.response))
                continue
            key = (op.name, text)
            row = named.setdefault(key, {
                "operationName": op.name, "sha256Hash": op.sha256, "query": text,
                "count": 0, "variables_examples": [],
            })
            row["count"] += 1
            if op.variables is not None and len(row["variables_examples"]) < 3 \
                    and op.variables not in row["variables_examples"]:
                row["variables_examples"].append(op.variables)
        return list(named.values()), list(persisted.values())

    def reconstruct(self, st: EndpointState) -> SchemaBuilder:
        known = self.resolve_hashes(st.ops)
        b = SchemaBuilder()
        for op in st.ops:
            text = op.query or (known.get(op.sha256) if op.sha256 else None)
            if text:
                b.add(CapturedOp(op.endpoint, op.name, text, op.sha256, op.variables, op.response, op.status))
            else:
                b.add_response_only(op)
        return b

    def emit(self, out_dir: str) -> list[str]:
        written = []
        self.report = []  # used by the HTML report
        for url, st in sorted(self.endpoints.items()):
            d = os.path.join(out_dir, "graphql-" + re.sub(r"[^A-Za-z0-9.-]+", "_", url.split("://", 1)[-1]).strip("_"))
            os.makedirs(d, exist_ok=True)
            ops, persisted = self._operations_table(st)
            for row in persisted:
                row["response_shape"] = js.finalize(row["response_shape"])
            for row in ops + persisted:
                desc = self.descriptions.get((url, row.get("operationName") or ""))
                if desc:
                    row["description"] = desc

            if st.introspection:
                p = os.path.join(d, "schema.graphql")
                with open(p, "w", encoding="utf-8") as f:
                    sdl = f"# FULL schema obtained by introspection at {url}\n\n" + introspection_to_sdl(st.introspection)
                    f.write(sdl)
                written.append(p)
                p = os.path.join(d, "introspection.json")
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(st.introspection, f, indent=1, ensure_ascii=False)
                written.append(p)
            else:
                b = self.reconstruct(st)
                why = "introspection refused" if st.introspection_tried else "introspection not attempted"
                header = (
                    f"# PARTIAL schema reconstructed by Endpoint Atlas for {url}\n"
                    f"# ({why}; {b.op_count} captures with query text, {len(persisted)} hash-only queries,\n"
                    f"#  {len(set(b.response_only_ops))} of them with types inferred from the response alone)\n"
                    "# Only contains what the client requested. Nullability unknown: all fields nullable.\n"
                    "# Fields marked `# ← from response` came only from responses (query without text):\n"
                    "# arguments and aliases unknown; the name may be an alias."
                )
                p = os.path.join(d, "schema.partial.graphql")
                sdl = b.to_sdl(header)
                with open(p, "w", encoding="utf-8") as f:
                    f.write(sdl)
                written.append(p)

            self.report.append({"endpoint": url, "sdl": sdl, "operations": ops, "persisted": persisted,
                                "mode": "introspection" if st.introspection
                                else ("refused" if st.introspection_tried else "not-tried")})
            p = os.path.join(d, "operations.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump(ops, f, indent=1, ensure_ascii=False)
            written.append(p)
            if persisted:
                p = os.path.join(d, "persisted_queries.json")
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(persisted, f, indent=1, ensure_ascii=False)
                written.append(p)
        return written

    def summary(self) -> dict:
        out = []
        for url, st in sorted(self.endpoints.items()):
            ops, persisted = self._operations_table(st)
            out.append({
                "endpoint": url,
                "introspection": bool(st.introspection),
                "operations": [{"name": o["operationName"], "count": o["count"],
                                "variables": sorted((o["variables_examples"] or [{}])[0] or {})
                                if isinstance((o["variables_examples"] or [{}])[0], dict) else []}
                               for o in ops],
                "persisted_hash_only": [{"sha256Hash": p["sha256Hash"], "name": p["operationName"],
                                         "count": p["count"]} for p in persisted],
            })
        return {"endpoints": out}
