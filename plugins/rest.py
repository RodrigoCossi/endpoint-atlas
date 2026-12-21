"""Plugin REST: agrupa por host+método+caminho, gera templates de caminho, infere schemas → OpenAPI 3.0."""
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

# ---------------------------------------------------------------- templates de caminho

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
INT_RE = re.compile(r"^\d+$")
HEX_RE = re.compile(r"^[0-9a-f]{16,}$", re.I)
# Base64url/ids opacos: longos, com dígitos e letras, sem hífen de palavra.
OPAQUE_RE = re.compile(r"^(?=.*\d)(?=.*[A-Za-z])[A-Za-z0-9_=]{20,}$")
SLUG_MIN_LEN = 30
SLUG_MIN_HYPHENS = 3
# Quantos valores diferentes numa mesma posição bastam para virar parâmetro.
MERGE_MIN_VARIANTS = 3


def classify_segment(seg: str) -> str | None:
    """Nome do parâmetro se o segmento parece variável; None se parece fixo."""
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
    """`/articles/123` → articleId; sem contexto útil → id."""
    if kind == "id" and prev and not prev.startswith("{") and not INT_RE.match(prev):
        s = _singular(prev)
        if s:
            return s[0].lower() + s[1:] + "Id"
    return kind


def template_path(path: str) -> str:
    """Primeira passada: heurística segmento a segmento."""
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


def merge_templates(paths: list[str], min_variants: int = MERGE_MIN_VARIANTS) -> dict[str, str]:
    """Segunda passada: caminhos que só diferem num segmento viram um template.

    Devolve {caminho original → template}. Só funde quando a posição tem pelo menos
    `min_variants` valores distintos (evita fundir /users/me com /users/settings).
    """
    mapping = {p: p for p in paths}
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
                    if len(values) < min_variants:
                        continue
                    prev = key[pos - 1] if pos > 0 else None
                    used = {s[1:-1] for s in key if s.startswith("{")}
                    base = _singular(prev) if prev and not prev.startswith("{") else ""
                    name = _unique(base[:1].lower() + base[1:] + "Key" if base else "param", used)
                    tmpl = "/".join(key[:pos] + ("{" + name + "}",) + key[pos + 1 :])
                    for orig, cur in mapping.items():
                        cs = cur.split("/")
                        if len(cs) == n and tuple(cs[:pos] + ["*"] + cs[pos + 1 :]) == key:
                            mapping[orig] = tmpl
                            changed = True
                if changed:
                    break
            if changed:
                break
    return mapping


# ---------------------------------------------------------------- params e headers

# Headers que todo navegador manda; não documentam nada da API.
BROWSER_HEADERS = {
    "accept-encoding", "accept-language", "connection", "host", "user-agent", "referer",
    "origin", "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform", "sec-fetch-dest",
    "sec-fetch-mode", "sec-fetch-site", "sec-fetch-user", "upgrade-insecure-requests",
    "cache-control", "pragma", "priority", "content-length", "dnt", "te", "if-none-match",
    "if-modified-since", "range",
    # Cookies são gerenciados pelo navegador, não são parâmetro da API (e travariam o "Try it out").
    "cookie",
}


def _value_schema(values: list[str]) -> dict:
    if all(INT_RE.match(v) for v in values if v) and any(values):
        return {"type": "integer"}
    if all(v.lower() in ("true", "false") for v in values if v) and any(values):
        return {"type": "boolean"}
    return {"type": "string"}


def describe_params(samples: list[dict[str, str]], total: int) -> list[dict]:
    """Classifica cada parâmetro como fixo (um valor só) ou variável.

    `samples`: um dict nome→valor por requisição. `total`: número de requisições.
    """
    names: dict[str, list[str]] = defaultdict(list)
    for s in samples:
        for k, v in s.items():
            names[k].append(v)
    out = []
    for name in sorted(names):
        values = names[name]
        distinct = sorted(set(values))
        secret = is_sensitive_name(name) or MASK in distinct
        fixed = len(distinct) == 1 and len(values) >= 2
        single = len(values) == 1
        p = {
            "name": name,
            "required": len(values) == total,
            "schema": _value_schema([v for v in distinct if v != MASK]),
        }
        if secret:
            p["description"] = "Valor sensível (mascarado na captura)."
            p["example"] = MASK
        elif single:
            p["description"] = "Visto em uma só captura (não dá para dizer se é fixo)."
            p["example"] = distinct[0][:80]
        elif fixed:
            p["description"] = f"Fixo em todas as {len(values)} capturas."
            p["schema"]["enum"] = [distinct[0]]
            p["example"] = distinct[0]
        else:
            p["description"] = f"Varia: {len(distinct)} valores distintos em {len(values)} capturas."
            p["example"] = distinct[0][:80]
        if p.get("example") not in (None, MASK) and p["schema"]["type"] == "integer":
            p["example"] = int(p["example"])
            if "enum" in p["schema"]:
                p["schema"]["enum"] = [int(v) for v in p["schema"]["enum"]]
        out.append(p)
    return out


# ---------------------------------------------------------------- autenticação e discriminadores

# Headers de chave de API que viram securitySchemes (apiKey) em vez de parâmetro.
API_KEY_HEADERS = {"x-api-key", "api-key", "apikey", "x-auth-token", "x-access-token", "x-csrf-token",
                   "csrf-token", "x-xsrf-token"}

# Nomes que costumam escolher "qual operação" num endpoint único (api.php?action=…, JSON-RPC "method").
DISCRIMINATOR_NAMES = {"action", "op", "operation", "method", "cmd", "command", "fn", "func", "function",
                       "do", "task", "endpoint", "query_type", "request_type", "rpc"}


def auth_scheme(header: str, value: str) -> tuple[str, dict] | None:
    """(nome, securityScheme) para um header de autenticação observado (valor já mascarado)."""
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
            "description": f"Header Authorization com esquema '{word or '?'}' (valor mascarado na captura).",
        }
    if h in API_KEY_HEADERS:
        name = re.sub(r"[^A-Za-z0-9]+", " ", header).title().replace(" ", "")
        return name[0].lower() + name[1:], {"type": "apiKey", "in": "header", "name": header}
    return None


def find_discriminator(samples: list[dict]) -> str | None:
    """Parâmetro (query ou campo do corpo) que escolhe a operação, se houver."""
    seen: dict[str, set] = defaultdict(set)
    count: dict[str, int] = defaultdict(int)
    for s in samples:
        for k, v in s.items():
            if k.lower() in DISCRIMINATOR_NAMES and isinstance(v, str) and v and v != MASK:
                seen[k].add(v)
                count[k] += 1
    # Precisa estar em todas as amostras; o com mais valores distintos ganha.
    cands = [k for k in seen if count[k] == len(samples)]
    return max(cands, key=lambda k: len(seen[k])) if cands else None


def _example_or_none(value):
    """Exemplo real encurtado; None se ainda ficar grande demais para um documento."""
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
    security: dict[str, dict] = field(default_factory=dict)  # nome → securityScheme


@register
class RestPlugin(Plugin):
    name = "rest"
    priority = 100

    def __init__(self, **options):
        super().__init__(**options)
        self.endpoints: dict[tuple, Endpoint] = {}
        # Preenchido pelo passo com LLM: (host, método, template) → summary/description/param_renames.
        self.overrides: dict[tuple, dict] = {}

    def detect(self, entry: dict) -> bool:
        # Tudo o que chega aqui já passou pelo filtro de JSON e não foi reivindicado pelo GraphQL.
        return True

    def ingest(self, entries: list[dict]) -> None:
        by_host_method: dict[tuple, list[dict]] = defaultdict(list)
        for e in entries:
            u = url_parts(e)
            by_host_method[(u.netloc, e["request"]["method"].upper())].append(e)

        for (host, method), group in by_host_method.items():
            first = {}
            for e in group:
                first[id(e)] = template_path(url_parts(e).path or "/")
            mapping = merge_templates(sorted(set(first.values())))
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
        """Troca o template de um endpoint (sugestão do LLM), só se casar com todos os caminhos vistos."""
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
        else:  # funde com um endpoint que já tinha esse template
            target.raw_paths |= ep.raw_paths
            target.count += ep.count
            target.query_samples += ep.query_samples
            target.header_samples += ep.header_samples
            target.samples += ep.samples
            target.security.update(ep.security)
        return True

    # ------------------------------------------------------------ OpenAPI

    def _body_schemas(self, samples: list[Sample]) -> tuple[dict, dict]:
        """(requestBody, responses) a partir de um conjunto de amostras."""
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
            r: dict = {"description": f"Status {status} observado."}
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
        for p in hdr:
            params.append({"in": "header", **p})

        examples = sorted(ep.raw_paths)[:3]
        op: dict = {
            "operationId": _operation_id(ep),
            "summary": f"{ep.method} {ep.template}",
            "description": f"Visto {ep.count}x. Exemplos: " + ", ".join(examples),
        }
        if params:
            op["parameters"] = params
        if ep.security:
            op["security"] = [{name: []} for name in sorted(ep.security)]

        # Discriminador: o mesmo caminho faz operações diferentes conforme um parâmetro.
        disc_src = [{**s.query, **(s.body if isinstance(s.body, dict) else {})} for s in ep.samples]
        disc = find_discriminator(disc_src)
        variants = defaultdict(list)
        if disc:
            for src, s in zip(disc_src, ep.samples):
                variants[src[disc]].append(s)
        if disc and len(variants) >= 2:
            names = sorted(variants)
            op["description"] += (f"\n\nEndpoint multiuso: `{disc}` escolhe a operação "
                                  f"({len(names)} vistas: {', '.join(names)}). "
                                  "Cada variante tem a resposta descrita em x-apirev-variants.")
            op["x-apirev-discriminator"] = disc
            op["x-apirev-variants"] = []
            merged_req, merged_resp = {}, {}
            for value in names:
                req, resp = self._body_schemas(variants[value])
                op["x-apirev-variants"].append({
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
            for status in sorted({st for v in op["x-apirev-variants"] for st in v["responses"]}):
                schemas = merged_resp.get(status, [])
                r = {"description": f"Status {status} observado; formato depende de `{disc}`."}
                if schemas:
                    r["content"] = {"application/json": {
                        "schema": schemas[0] if len(schemas) == 1 else {"oneOf": schemas}}}
                responses[status] = r
        else:
            req_body, responses = self._body_schemas(ep.samples)

        if req_body:
            op["requestBody"] = req_body
        op["responses"] = responses or {"default": {"description": "Sem resposta capturada."}}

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
                    "title": f"{host} (engenharia reversa)",
                    "version": "0.0.0-captured",
                    "description": "Gerado pelo apirev a partir de tráfego capturado. "
                                   "Valores sensíveis mascarados como ***.",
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
