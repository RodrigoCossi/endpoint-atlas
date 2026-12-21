"""WebSocket → AsyncAPI 2.6.

Entrada: as conexões gravadas pelo explorador (`<har>.ws.json`, já mascaradas por core.har.load_capture).
Cada URL (host + caminho) vira um canal. As mensagens de cada direção são agrupadas pelo campo que
diz o tipo da mensagem (`type`, `op`, `event`, `method` do JSON-RPC...), achado pela frequência; cada
grupo vira uma mensagem com schema inferido e um exemplo real.

AsyncAPI, do ponto de vista do servidor: `publish` = o que o cliente manda; `subscribe` = o que o
cliente recebe.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from urllib.parse import parse_qsl, urlparse

import yaml

from core import schema as js

# Campos que costumam dizer o tipo da mensagem, em ordem de preferência.
TYPE_KEYS = ("type", "op", "event", "action", "method", "cmd", "command", "kind", "msg", "topic", "t", "e")
MAX_TYPES = 40          # mais valores do que isso: o campo é dado, não tipo
MIN_COVERAGE = 0.8      # o campo precisa estar em 80% das mensagens JSON da direção


def _json(text):
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def find_type_key(messages: list) -> str | None:
    """Campo de topo que melhor separa as mensagens em tipos (strings, poucos valores, quase sempre presente)."""
    dicts = [m for m in messages if isinstance(m, dict)]
    if len(dicts) < 1:
        return None
    if all("jsonrpc" in d for d in dicts):
        return "method" if any("method" in d for d in dicts) else None
    for key in TYPE_KEYS:
        vals = [d[key] for d in dicts if isinstance(d.get(key), (str, int)) and not isinstance(d.get(key), bool)]
        if not vals or len(vals) < MIN_COVERAGE * len(dicts):
            continue
        distinct = set(map(str, vals))
        if len(distinct) <= MAX_TYPES and (len(distinct) < len(vals) or len(vals) <= 3):
            return key
    return None


_CMD_RE = re.compile(r"^(?:@\S+\s+)?(?::\S+\s+)?([A-Z][A-Z0-9_]*|\d{3})(?:\s|$)")


def text_command(text: str) -> str | None:
    """Comando de um protocolo de texto: IRC (`PASS x`, `:srv 001 nick`), STOMP (`CONNECT\\n...`)."""
    m = _CMD_RE.match(text.lstrip())
    return m.group(1) if m else None


def _name(text: str) -> str:
    parts = re.split(r"[^A-Za-z0-9]+", text)
    out = "".join(p[:1].upper() + p[1:].lower() if p.isupper() else p[:1].upper() + p[1:] for p in parts if p)
    return out or "Message"


def to_json_schema(s):
    """O inferidor gera dialeto OpenAPI (`nullable`, `example`); AsyncAPI usa JSON Schema draft-07."""
    if isinstance(s, list):
        return [to_json_schema(x) for x in s]
    if not isinstance(s, dict):
        return s
    out = {}
    for k, v in s.items():
        if k == "nullable":
            continue
        if k == "example":
            out["examples"] = [v]
        elif k in ("properties",):
            out[k] = {pk: to_json_schema(pv) for pk, pv in v.items()}
        elif k in ("items", "additionalProperties", "allOf", "oneOf", "anyOf"):
            out[k] = to_json_schema(v)
        else:
            out[k] = v
    if s.get("nullable"):
        t = out.get("type")
        if t is None and not out.get("properties"):
            out["type"] = "null"
        elif isinstance(t, str):
            out["type"] = [t, "null"]
    return out


class Channel:
    def __init__(self, host: str, path: str, scheme: str):
        self.host, self.path, self.scheme = host, path, scheme
        self.connections = 0
        self.query: dict[str, set] = defaultdict(set)
        self.frames = {"sent": [], "received": []}
        self.dropped = 0

    def add(self, sock: dict):
        self.connections += 1
        self.dropped += sock.get("dropped", 0)
        for k, v in parse_qsl(urlparse(sock["url"]).query, keep_blank_values=True):
            self.query[k].add(v)
        for fr in sock.get("frames") or []:
            self.frames.setdefault(fr["dir"], []).append(fr)

    def groups(self, direction: str) -> list[dict]:
        """[{name, type_key, type_value, count, schema, example, kind}] para uma direção."""
        frames = self.frames.get(direction) or []
        parsed = [(fr, _json(fr.get("text"))) for fr in frames]
        jsons = [d for fr, d in parsed if d is not None and "text" in fr]
        key = find_type_key(jsons)
        buckets: dict[str, list] = defaultdict(list)
        other_text, binary = [], []
        for fr, d in parsed:
            if "binary" in fr:
                binary.append(fr)
            elif d is None:
                other_text.append(fr["text"])
            elif key and isinstance(d, dict) and key in d:
                buckets[str(d[key])].append(d)
            else:
                buckets[""].append(d)
        out = []
        for value, items in sorted(buckets.items(), key=lambda kv: -len(kv[1])):
            sch = js.infer_many(items)
            if key and value:
                props = sch.get("properties", {})
                if key in props:
                    props[key] = {"type": "string", "const": value} if not isinstance(items[0][key], int) \
                        else {"type": "integer", "const": items[0][key]}
            out.append({"name": _name(value) if value else ("Message" if not key else "Other"),
                        "type_key": key, "type_value": value or None, "count": len(items), "kind": "json",
                        "schema": sch, "example": js.trim_example(items[0])})
        cmds = [text_command(t) for t in other_text]
        if other_text and sum(c is not None for c in cmds) >= MIN_COVERAGE * len(other_text):
            by_cmd: dict[str, list] = defaultdict(list)
            for t, c in zip(other_text, cmds):
                by_cmd[c or ""].append(t)
            for c, items in sorted(by_cmd.items(), key=lambda kv: -len(kv[1])):
                name = ("Reply" + c if c.isdigit() else _name(c)) if c else "OtherText"
                out.append({"name": name, "type_key": "comando" if c else None, "type_value": c or None,
                            "count": len(items), "kind": "text",
                            "schema": {"type": "string", "pattern": f"^(@\\S+ )?(:\\S+ )?{c}\\b"} if c
                            else {"type": "string"},
                            "example": js.trim_example(items[0])})
        elif other_text:
            out.append({"name": "Text", "type_key": None, "type_value": None, "count": len(other_text),
                        "kind": "text", "schema": {"type": "string"},
                        "example": js.trim_example(other_text[0])})
        if binary:
            sizes = [fr.get("size", 0) for fr in binary]
            out.append({"name": "Binary", "type_key": None, "type_value": None, "count": len(binary),
                        "kind": "binary", "schema": {"type": "string", "format": "binary",
                                                     "description": f"{min(sizes)}–{max(sizes)} bytes"},
                        "example": None})
        return out


class WebSocketAnalyzer:
    name = "websocket"

    def __init__(self):
        self.channels: dict[tuple, Channel] = {}

    def ingest(self, sockets: list[dict]):
        for sock in sockets:
            u = urlparse(sock["url"])
            k = (u.hostname or "", u.path or "/")
            if k not in self.channels:
                self.channels[k] = Channel(k[0], k[1], u.scheme or "wss")
            self.channels[k].add(sock)

    def asyncapi_by_host(self) -> dict[str, dict]:
        docs = {}
        for (host, path), ch in sorted(self.channels.items()):
            doc = docs.setdefault(host, {
                "asyncapi": "2.6.0",
                "info": {"title": f"{host} (WebSocket, reconstruída)", "version": "0.1.0-apirev",
                         "description": "Gerado pelo apirev a partir dos frames de WebSocket vistos numa "
                                        "navegação automática. Segredos mascarados com ***."},
                "servers": {"main": {"url": host, "protocol": ch.scheme}},
                "channels": {},
                "components": {"messages": {}},
            })
            msgs = doc["components"]["messages"]
            entry = {"description": f"{ch.connections} conexão(ões) vista(s)."}
            if ch.query:
                entry["bindings"] = {"ws": {"bindingVersion": "0.1.0", "query": {
                    "type": "object",
                    "properties": {k: {"type": "string", "examples": sorted(v)[:3]} for k, v in ch.query.items()},
                }}}
            for direction, op in (("sent", "publish"), ("received", "subscribe")):
                groups = ch.groups(direction)
                if not groups:
                    continue
                refs = []
                for g in groups:
                    name = g["name"] + ("Sent" if direction == "sent" else "")
                    base, i = name, 2
                    while name in msgs:
                        name, i = f"{base}{i}", i + 1
                    m = {"name": g["type_value"] or g["name"], "title": g["name"],
                         "summary": f"vista {g['count']}×" + (f"; {g['type_key']} = {g['type_value']}"
                                                              if g["type_value"] else ""),
                         "contentType": "application/json" if g["kind"] == "json" else
                         ("text/plain" if g["kind"] == "text" else "application/octet-stream"),
                         "payload": to_json_schema(g["schema"])}
                    if g["example"] is not None:
                        m["examples"] = [{"payload": g["example"]}]
                    msgs[name] = m
                    refs.append({"$ref": f"#/components/messages/{name}"})
                entry[op] = {"operationId": f"{'send' if op == 'publish' else 'receive'}{_name(path) if path.strip('/') else 'Root'}",
                             "summary": "o cliente envia" if op == "publish" else "o cliente recebe",
                             "message": refs[0] if len(refs) == 1 else {"oneOf": refs}}
            doc["channels"][path] = entry
        return docs

    def summary(self) -> dict:
        chans = []
        for (host, path), ch in sorted(self.channels.items()):
            chans.append({
                "host": host, "path": path, "connections": ch.connections, "dropped": ch.dropped,
                "query": sorted(ch.query),
                "sent": [{k: g[k] for k in ("name", "type_key", "type_value", "count", "kind")} | {
                    "shape": js.shape(g["example"]) if g["example"] is not None else None}
                    for g in ch.groups("sent")],
                "received": [{k: g[k] for k in ("name", "type_key", "type_value", "count", "kind")} | {
                    "shape": js.shape(g["example"]) if g["example"] is not None else None}
                    for g in ch.groups("received")],
            })
        return {"channels": chans}

    def emit(self, out_dir: str) -> list[str]:
        written = []
        os.makedirs(out_dir, exist_ok=True)
        for host, doc in self.asyncapi_by_host().items():
            path = os.path.join(out_dir, f"asyncapi-{host}.yaml")
            with open(path, "w", encoding="utf-8") as f:
                yaml.safe_dump(doc, f, sort_keys=False, allow_unicode=True, width=110)
            written.append(path)
        return written

    def report(self) -> list[dict]:
        """Dados para a aba WebSocket do report.html."""
        out = []
        for (host, path), ch in sorted(self.channels.items()):
            out.append({"url": f"{ch.scheme}://{host}{path}", "connections": ch.connections,
                        "query": sorted(ch.query),
                        "sent": ch.groups("sent"), "received": ch.groups("received")})
        return out
