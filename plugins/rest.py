"""REST plugin: groups by host+method+path, builds path templates, infers schemas → OpenAPI 3.0."""
from __future__ import annotations

import os
import re
from collections import defaultdict
from dataclasses import dataclass, field

import yaml

from core import schema as js
from core.har import (
    MASK,
    header_map,
    is_sensitive_name,
    query_params,
    request_form,
    request_json,
    response_json,
    url_parts,
)
from core.openapi import extract_components
from core.plugin import Plugin, register

# ---------------------------------------------------------------- path templates

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
INT_RE = re.compile(r"^\d+$")
HEX_RE = re.compile(r"^[0-9a-f]{16,}$", re.I)
# Base64url/opaque ids: long, with digits and letters, no word hyphens.
OPAQUE_RE = re.compile(r"^(?=.*\d)(?=.*[A-Za-z])[A-Za-z0-9_=]{20,}$")
SLUG_MIN_LEN = 30
SLUG_MIN_HYPHENS = 3
# How many distinct values at one position are enough to make it a parameter.
MERGE_MIN_VARIANTS = 3


def classify_segment(seg: str) -> str | None:
    """Parameter name if the segment looks variable; None if it looks fixed."""
    if not seg:
        return None
    base, dot, ext = seg.rpartition(".")
    core = base if dot and ext.isalpha() and len(ext) <= 5 else seg
    if INT_RE.match(core):
        return "id"
    if UUID_RE.match(core):
        return "uuid"
    if HEX_RE.match(core):
        return "hash"
    if OPAQUE_RE.match(core):
        return "token"
    if len(core) >= SLUG_MIN_LEN and core.count("-") >= SLUG_MIN_HYPHENS:
        return "slug"
    return None


def _unique(name: str, used: set[str]) -> str:
    cand, n = name, 2
    while cand in used:
        cand = f"{name}{n}"
        n += 1
    used.add(cand)
    return cand


def _singular(word: str) -> str:
    word = re.sub(r"[^A-Za-z0-9]", "", word)
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _param_name(kind: str, prev: str | None) -> str:
    """`/articles/123` → articleId; no useful context → id."""
    if kind == "id" and prev and not prev.startswith("{") and not INT_RE.match(prev):
        s = _singular(prev)
        if s:
            return s[0].lower() + s[1:] + "Id"
    return kind


def template_path(path: str) -> str:
    """First pass: segment-by-segment heuristic."""
    segs = path.split("/")
    used: set[str] = set()
    out = []
    prev = None
    for seg in segs:
        kind = classify_segment(seg)
        if kind:
            out.append("{" + _unique(_param_name(kind, prev), used) + "}")
        else:
            out.append(seg)
        prev = seg if seg else prev
    return "/".join(out)


# How much of their response fields two paths must share to count as the same endpoint.
SHAPE_MIN_OVERLAP = 0.6
SHAPE_DEPTH = 4


def response_shape(value, path: str = "") -> frozenset[str]:
    """Leaf fields of a JSON value (`data[].name`). Keys that repeat the path's last segment become `*`
    (`/price/bitcoin` → `{"bitcoin": {"usd": 1}}`)."""
    own = path.rstrip("/").rpartition("/")[2].lower()
    out: set[str] = set()

    def walk(v, at, depth):
        if isinstance(v, dict) and v and depth < SHAPE_DEPTH:
            for k, x in v.items():
                walk(x, f"{at}.{'*' if str(k).lower() == own else k}", depth + 1)
        elif isinstance(v, list) and v and depth < SHAPE_DEPTH:
            for x in v[:5]:
                walk(x, at + "[]", depth)
        else:
            out.add(at + ("[]" if isinstance(v, list) else ""))
    walk(value, "", 0)
    return frozenset(out)


def _alike(a: frozenset, b: frozenset) -> bool:
    def found(f, others):   # an empty list or a null in one sample stands for whatever the other has there
        return f in others or bool(f) and any(
            g and (g.startswith((f + ".", f + "[")) or (f.endswith("[]") and g.startswith(f))
                   or f.startswith((g + ".", g + "[")) or (g.endswith("[]") and f.startswith(g))) for g in others)
    shared = sum(found(f, b) for f in a) + sum(found(f, a) for f in b)
    return shared >= SHAPE_MIN_OVERLAP * (len(a) + len(b))


def _largest_alike(templates: dict[str, str], shapes: dict[str, frozenset | None]) -> set[str]:
    """{segment value → its template} → the largest set of values whose responses look the same.

    Values with no JSON response recorded say nothing against it, so they go along.
    """
    unknown = {v for v, t in templates.items() if shapes.get(t) is None}
    clusters: list[list[str]] = []
    for value in sorted(set(templates) - unknown):
        shape = shapes[templates[value]]
        home = next((c for c in clusters if any(_alike(shape, shapes[templates[v]]) for v in c)), None)
        if home is None:
            clusters.append([value])
        else:
            home.append(value)
    return unknown | set(max(clusters, key=len, default=[]))


def merge_templates(paths: list[str], min_variants: int = MERGE_MIN_VARIANTS,
                    shapes: dict[str, frozenset | None] | None = None) -> dict[str, str]:
    """Second pass: paths that differ in only one segment become one template.

    Returns {original path → template}. Only merges when the position has at least
    `min_variants` distinct values (avoids merging /users/me with /users/settings).
    With `shapes` ({path → response_shape}), those values must also answer with similar fields:
    /section/us and /section/world are one endpoint, /events and /cities are two.
    """
    mapping = {p: p for p in paths}
    shapes = dict(shapes) if shapes is not None else None
    changed = True
    while changed:
        changed = False
        current = sorted(set(mapping.values()))
        by_len: dict[int, list[list[str]]] = defaultdict(list)
        for t in current:
            by_len[len(t.split("/"))].append(t.split("/"))
        for segs_list in by_len.values():
            if len(segs_list) < min_variants:
                continue
            n = len(segs_list[0])
            for pos in range(n):
                groups: dict[tuple, set[str]] = defaultdict(set)
                for segs in segs_list:
                    if segs[pos].startswith("{"):
                        continue
                    key = tuple(segs[:pos] + ["*"] + segs[pos + 1 :])
                    groups[key].add(segs[pos])
                for key, values in groups.items():
                    if shapes is not None and len(values) >= min_variants:
                        values = _largest_alike(
                            {v: "/".join(key[:pos] + (v,) + key[pos + 1 :]) for v in values}, shapes)
                    if len(values) < min_variants:
                        continue
                    prev = key[pos - 1] if pos > 0 else None
                    used = {s[1:-1] for s in key if s.startswith("{")}
                    base = _singular(prev) if prev and not prev.startswith("{") else ""
                    name = _unique(base[:1].lower() + base[1:] + "Key" if base else "param", used)
                    tmpl = "/".join(key[:pos] + ("{" + name + "}",) + key[pos + 1 :])
                    if shapes is not None:
                        if tmpl in current:   # another family of siblings already has this name
                            continue
                        known = [s for v in values
                                 if (s := shapes.get("/".join(key[:pos] + (v,) + key[pos + 1 :]))) is not None]
                        shapes[tmpl] = frozenset().union(*known) if known else None
                    for orig, cur in mapping.items():
                        cs = cur.split("/")
                        if len(cs) == n and cs[pos] in values and tuple(cs[:pos] + ["*"] + cs[pos + 1 :]) == key:
                            mapping[orig] = tmpl
                            changed = True
                if changed:
                    break
            if changed:
                break
    return mapping


# ---------------------------------------------------------------- params and headers

# Headers every browser sends; they document nothing about the API.
BROWSER_HEADERS = {
    "accept-encoding", "accept-language", "connection", "host", "user-agent", "referer",
    "origin", "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform", "sec-fetch-dest",
    "sec-fetch-mode", "sec-fetch-site", "sec-fetch-user", "upgrade-insecure-requests",
    "cache-control", "pragma", "priority", "content-length", "dnt", "te", "if-none-match",
    "if-modified-since", "range",
    # Cookies are managed by the browser, not an API parameter (and would break "Try it out").
    "cookie",
}


def _value_schema(values: list[str]) -> dict:
    """Type of a query/form parameter from its non-blank values (blank-only → string)."""
    values = [v for v in values if v]
    if values and all(INT_RE.match(v) for v in values):
        return {"type": "integer"}
    if values and all(v.lower() in ("true", "false") for v in values):
        return {"type": "boolean"}
    return {"type": "string"}


def describe_params(samples: list[dict[str, str]], total: int) -> list[dict]:
    """Classifies each parameter as fixed (a single value) or variable.

    `samples`: one name→value dict per request. `total`: number of requests.
    Blank values (`?page=`) do not count for the type or the example; they set `allowEmptyValue`.
    """
    names: dict[str, list[str]] = defaultdict(list)
    for s in samples:
        for k, v in s.items():
            names[k].append(v)
    out = []
    for name in sorted(names):
        values = names[name]
        distinct = sorted(set(values))
        real = [v for v in distinct if v and v != MASK]   # neither blank nor masked
        secret = is_sensitive_name(name) or MASK in distinct
        fixed = len(distinct) == 1 and len(values) >= 2
        single = len(values) == 1
        p = {
            "name": name,
            "required": len(values) == total,
            "schema": _value_schema(real),
        }
        if "" in distinct:
            p["allowEmptyValue"] = True
        example = (real or distinct)[0][:80]
        if secret:
            p["description"] = "Sensitive value (masked in the capture)."
            example = MASK
        elif single:
            p["description"] = "Seen in a single capture (cannot tell whether it is fixed)."
        elif fixed:
            p["description"] = f"Fixed across all {len(values)} captures."
            p["schema"]["enum"] = [distinct[0]]
        else:
            p["description"] = f"Varies: {len(distinct)} distinct values in {len(values)} captures."
        if "" in distinct and not secret:
            p["description"] += " Sometimes sent empty."
        if example not in ("", MASK) and p["schema"]["type"] == "integer":
            example = int(example)
            if "enum" in p["schema"]:
                p["schema"]["enum"] = [int(v) for v in p["schema"]["enum"]]
        elif example not in ("", MASK) and p["schema"]["type"] == "boolean":
            example = example.lower() == "true"
            if "enum" in p["schema"]:
                p["schema"]["enum"] = [v.lower() == "true" for v in p["schema"]["enum"]]
        p["example"] = example
        out.append(p)
    return out


# ---------------------------------------------------------------- authentication and discriminators

# API key headers that become securitySchemes (apiKey) instead of parameters.
API_KEY_HEADERS = {"x-api-key", "api-key", "apikey", "x-auth-token", "x-access-token", "x-csrf-token",
                   "csrf-token", "x-xsrf-token"}

# Names that usually pick "which operation" on a single endpoint (api.php?action=…, JSON-RPC "method").
DISCRIMINATOR_NAMES = {"action", "op", "operation", "method", "cmd", "command", "fn", "func", "function",
                       "do", "task", "endpoint", "query_type", "request_type", "rpc"}


def auth_scheme(header: str, value: str) -> tuple[str, dict] | None:
    """(name, securityScheme) for an observed authentication header (value already masked)."""
    h = header.lower()
    if h == "authorization":
        word = value.split(" ", 1)[0].lower() if " " in value else ""
        if word == "bearer":
            return "bearerAuth", {"type": "http", "scheme": "bearer"}
        if word == "basic":
            return "basicAuth", {"type": "http", "scheme": "basic"}
        label = word.capitalize() if word else "Authorization"
        return f"authorization{label}", {
            "type": "apiKey", "in": "header", "name": "Authorization",
            "description": f"Authorization header with scheme '{word or '?'}' (value masked in the capture).",
        }
    if h in API_KEY_HEADERS:
        name = re.sub(r"[^A-Za-z0-9]+", " ", header).title().replace(" ", "")
        return name[0].lower() + name[1:], {"type": "apiKey", "in": "header", "name": header}
    return None


def find_discriminator(samples: list[dict]) -> str | None:
    """Parameter (query or body field) that picks the operation, if any."""
    seen: dict[str, set] = defaultdict(set)
    count: dict[str, int] = defaultdict(int)
    for s in samples:
        for k, v in s.items():
            if k.lower() in DISCRIMINATOR_NAMES and isinstance(v, str) and v and v != MASK:
                seen[k].add(v)
                count[k] += 1
    # Must be present in every sample; the one with the most distinct values wins.
    cands = [k for k in seen if count[k] == len(samples)]
    return max(cands, key=lambda k: len(seen[k])) if cands else None


def _example_or_none(value):
    """Shortened real example; None if it is still too large for a document."""
    import json as _json
    ex = js.trim_example(value)
    return ex if len(_json.dumps(ex, ensure_ascii=False)) <= 20000 else None


# ---------------------------------------------------------------- plugin


@dataclass
class Sample:
    query: dict
    body: object
    form: dict | None
    status: str
    response: object


@dataclass
class Endpoint:
    host: str
    method: str
    template: str
    scheme: str = "https"
    raw_paths: set[str] = field(default_factory=set)
    count: int = 0
    query_samples: list[dict] = field(default_factory=list)
    header_samples: list[dict] = field(default_factory=list)
    samples: list[Sample] = field(default_factory=list)
    security: dict[str, dict] = field(default_factory=dict)  # name → securityScheme


@register
class RestPlugin(Plugin):
    name = "rest"
    priority = 100

    def __init__(self, **options):
        super().__init__(**options)
        self.endpoints: dict[tuple, Endpoint] = {}
        # Filled in by the LLM step: (host, method, template) → summary/description/param_renames.
        self.overrides: dict[tuple, dict] = {}

    def detect(self, entry: dict) -> bool:
        # Everything that reaches here already passed the JSON filter and was not claimed by GraphQL.
        return True

    def ingest(self, entries: list[dict]) -> None:
        by_host_method: dict[tuple, list[dict]] = defaultdict(list)
        for e in entries:
            u = url_parts(e)
            by_host_method[(u.netloc, e["request"]["method"].upper())].append(e)

        for (host, method), group in by_host_method.items():
            first = {}
            shapes: dict[str, frozenset | None] = {}
            for e in group:
                path = url_parts(e).path or "/"
                tmpl = first[id(e)] = template_path(path)
                shapes.setdefault(tmpl, None)
                body = response_json(e)
                if body is not None and 200 <= int(e["response"].get("status") or 0) < 300:
                    shapes[tmpl] = (shapes[tmpl] or frozenset()) | response_shape(body, path)
            mapping = merge_templates(sorted(shapes), shapes=shapes)
            for e in group:
                tmpl = mapping[first[id(e)]]
                key = (host, method, tmpl)
                ep = self.endpoints.get(key)
                if ep is None:
                    ep = self.endpoints[key] = Endpoint(host, method, tmpl, url_parts(e).scheme or "https")
                self._add(ep, e)

    def _add(self, ep: Endpoint, e: dict) -> None:
        ep.count += 1
        ep.raw_paths.add(url_parts(e).path)
        query = dict(query_params(e))
        ep.query_samples.append(query)
        hdrs = header_map(e["request"].get("headers"))
        keep = {}
        for k, v in hdrs.items():
            if k in BROWSER_HEADERS:
                continue
            sec = auth_scheme(k, v)
            if sec:
                ep.security[sec[0]] = sec[1]
                continue
            keep[k] = v
        ep.header_samples.append(keep)
        ep.samples.append(Sample(query, request_json(e), request_form(e),
                                 str(e["response"].get("status", 0)), response_json(e)))

    def retemplate(self, host: str, method: str, old: str, new: str) -> bool:
        """Replaces an endpoint's template (LLM suggestion), only if it matches every path seen."""
        ep = self.endpoints.get((host, method, old))
        if ep is None or old == new or not new.startswith("/"):
            return False
        rx = re.compile("^" + re.sub(r"\\{\w+\\}", r"[^/]+", re.escape(new)) + "$")
        if not all(rx.match(p) for p in ep.raw_paths):
            return False
        del self.endpoints[(host, method, old)]
        target = self.endpoints.get((host, method, new))
        if target is None:
            ep.template = new
            self.endpoints[(host, method, new)] = ep
        else:  # merge with an endpoint that already had this template
            target.raw_paths |= ep.raw_paths
            target.count += ep.count
            target.query_samples += ep.query_samples
            target.header_samples += ep.header_samples
            target.samples += ep.samples
            target.security.update(ep.security)
        return True

    # ------------------------------------------------------------ OpenAPI

    def _body_schemas(self, samples: list[Sample]) -> tuple[dict, dict]:
        """(requestBody, responses) from a set of samples."""
        req_json, req_form, req_ex, form_ex = {}, [], None, None
        responses: dict[str, dict] = {}
        examples: dict[str, object] = {}
        for s in samples:
            if s.body is not None:
                req_json = js.merge(req_json, js.infer(s.body))
                req_ex = req_ex if req_ex is not None else s.body
            if s.form is not None:
                req_form.append(s.form)
                form_ex = form_ex or s.form
            if s.response is not None:
                responses[s.status] = js.merge(responses.get(s.status, {}), js.infer(s.response))
                examples.setdefault(s.status, s.response)
            else:
                responses.setdefault(s.status, {})
        body: dict = {}
        if req_json:
            media = {"schema": js.finalize(req_json)}
            ex = _example_or_none(req_ex)
            if ex is not None:
                media["example"] = ex
            body["application/json"] = media
        if req_form:
            props = {p["name"]: {k: v for k, v in p.items() if k in ("schema", "description", "example")}
                     for p in describe_params(req_form, len(req_form))}
            schema = {"type": "object",
                      "properties": {k: {**v.get("schema", {}), **({"description": v["description"]}
                                                                   if "description" in v else {})}
                                     for k, v in props.items()}}
            body["application/x-www-form-urlencoded"] = {"schema": schema, "example": form_ex}
        out_responses = {}
        for status, sch in sorted(responses.items()):
            r: dict = {"description": f"Status {status} observed."}
            if sch:
                media = {"schema": js.finalize(sch)}
                ex = _example_or_none(examples.get(status))
                if ex is not None:
                    media["example"] = ex
                r["content"] = {"application/json": media}
            out_responses[status if status != "0" else "default"] = r
        return ({"content": body} if body else {}), out_responses

    def _operation(self, ep: Endpoint) -> dict:
        params = []
        for seg in ep.template.split("/"):
            if seg.startswith("{") and seg.endswith("}"):
                params.append({"name": seg[1:-1], "in": "path", "required": True,
                               "schema": {"type": "string"}})
        for p in describe_params(ep.query_samples, ep.count):
            params.append({"in": "query", **p})
        hdr = [h for h in describe_params(ep.header_samples, ep.count)
               if h["name"] not in ("accept", "content-type")]
        for p in hdr:  # allowEmptyValue is only defined for query parameters
            params.append({"in": "header", **{k: v for k, v in p.items() if k != "allowEmptyValue"}})

        examples = sorted(ep.raw_paths)[:3]
        op: dict = {
            "operationId": _operation_id(ep),
            "summary": f"{ep.method} {ep.template}",
            "description": f"Seen {ep.count}x. Examples: " + ", ".join(examples),
        }
        if params:
            op["parameters"] = params
        if ep.security:
            op["security"] = [{name: []} for name in sorted(ep.security)]

        # Discriminator: the same path performs different operations depending on a parameter.
        disc_src = [{**s.query, **(s.body if isinstance(s.body, dict) else {})} for s in ep.samples]
        disc = find_discriminator(disc_src)
        variants = defaultdict(list)
        if disc:
            for src, s in zip(disc_src, ep.samples):
                variants[src[disc]].append(s)
        if disc and len(variants) >= 2:
            names = sorted(variants)
            op["description"] += (f"\n\nMulti-purpose endpoint: `{disc}` picks the operation "
                                  f"({len(names)} seen: {', '.join(names)}). "
                                  "Each variant's response is described in x-endpoint-atlas-variants.")
            op["x-endpoint-atlas-discriminator"] = disc
            op["x-endpoint-atlas-variants"] = []
            merged_req, merged_resp = {}, {}
            for value in names:
                req, resp = self._body_schemas(variants[value])
                op["x-endpoint-atlas-variants"].append({
                    "value": value, "count": len(variants[value]),
                    "params": sorted({k for s in variants[value] for k in s.query}),
                    "responses": resp,
                })
                for status, r in resp.items():
                    sch = (r.get("content") or {}).get("application/json", {}).get("schema")
                    if sch:
                        merged_resp.setdefault(status, []).append({**sch, "title": f"{disc}={value}"})
                if req and not merged_req:
                    merged_req = req
            req_body = merged_req
            responses = {}
            for status in sorted({st for v in op["x-endpoint-atlas-variants"] for st in v["responses"]}):
                schemas = merged_resp.get(status, [])
                r = {"description": f"Status {status} observed; shape depends on `{disc}`."}
                if schemas:
                    r["content"] = {"application/json": {
                        "schema": schemas[0] if len(schemas) == 1 else {"oneOf": schemas}}}
                responses[status] = r
        else:
            req_body, responses = self._body_schemas(ep.samples)

        if req_body:
            op["requestBody"] = req_body
        op["responses"] = responses or {"default": {"description": "No response captured."}}

        ov = self.overrides.get((ep.host, ep.method, ep.template))
        if ov:
            if ov.get("summary"):
                op["summary"] = ov["summary"]
            if ov.get("description"):
                op["description"] = ov["description"] + "\n\n" + op["description"]
            for p in op.get("parameters", []):
                if p["in"] == "path" and p["name"] in ov.get("param_renames", {}):
                    p["name"] = ov["param_renames"][p["name"]]
        return op

    def _path_key(self, ep: Endpoint) -> str:
        renames = (self.overrides.get((ep.host, ep.method, ep.template)) or {}).get("param_renames", {})
        return re.sub(r"\{(\w+)\}", lambda m: "{" + renames.get(m.group(1), m.group(1)) + "}", ep.template)

    def openapi_by_host(self) -> dict[str, dict]:
        docs: dict[str, dict] = {}
        for (host, method, tmpl), ep in sorted(self.endpoints.items()):
            doc = docs.setdefault(host, {
                "openapi": "3.0.3",
                "info": {
                    "title": f"{host} (reverse-engineered)",
                    "version": "0.0.0-captured",
                    "description": "Generated by Endpoint Atlas from captured traffic. "
                                   "Sensitive values masked as ***.",
                },
                "servers": [{"url": f"{ep.scheme}://{host}"}],
                "paths": {},
            })
            doc["paths"].setdefault(self._path_key(ep), {})[method.lower()] = self._operation(ep)
            if ep.security:
                doc.setdefault("components", {}).setdefault("securitySchemes", {}).update(ep.security)
        return {host: extract_components(doc) for host, doc in docs.items()}

    def emit(self, out_dir: str) -> list[str]:
        os.makedirs(out_dir, exist_ok=True)
        written = []
        for host, doc in self.openapi_by_host().items():
            path = os.path.join(out_dir, f"openapi-{_safe(host)}.yaml")
            with open(path, "w", encoding="utf-8") as f:
                yaml.safe_dump(doc, f, sort_keys=False, allow_unicode=True, width=100)
            written.append(path)
        return written

    def summary(self) -> dict:
        out = []
        for ep in sorted(self.endpoints.values(), key=lambda x: (x.host, x.template, x.method)):
            disc = find_discriminator([{**s.query, **(s.body if isinstance(s.body, dict) else {})}
                                       for s in ep.samples])
            out.append({
                "host": ep.host,
                "method": ep.method,
                "path": ep.template,
                "count": ep.count,
                "example_paths": sorted(ep.raw_paths)[:5],
                "query_params": sorted({k for s in ep.query_samples for k in s}),
                "statuses": sorted({s.status for s in ep.samples}),
                "discriminator": disc,
                "auth": sorted(ep.security),
                "response_shape": js.shape(next((s.response for s in ep.samples if s.response is not None), None),
                                           max_depth=3),
            })
        return {"endpoints": out}


def _safe(host: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]", "_", host)


def _operation_id(ep: Endpoint) -> str:
    words = [ep.method.lower()]
    for seg in ep.template.split("/"):
        if not seg:
            continue
        if seg.startswith("{"):
            words.append("by" + seg[1:-1][:1].upper() + seg[1:-1][1:])
        else:
            w = re.sub(r"[^A-Za-z0-9]+", " ", seg).title().replace(" ", "")
            if w:
                words.append(w)
    return words[0] + "".join(w[:1].upper() + w[1:] for w in words[1:])
