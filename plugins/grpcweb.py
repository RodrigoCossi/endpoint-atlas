"""gRPC-web → .proto reconstruído, sem o schema original.

O corpo é protobuf binário dentro de frames gRPC-web (1 byte de flag + 4 bytes de tamanho + mensagem;
flag 0x80 = trailers). Sem o .proto, o fio só revela número do campo e tipo de fio (varint, 64 bits,
32 bits, bloco com tamanho). O decodificador tenta, para cada bloco, nesta ordem: mensagem aninhada
(se o bloco inteiro decodifica como protobuf válido), texto UTF-8 legível, bytes. As amostras de cada
método são somadas, e o resultado vira um .proto com campos `field_<n>` e comentários de exemplo.

O caminho da requisição dá serviço e método: POST /pacote.Servico/Metodo.
"""
from __future__ import annotations

import base64
import os
import re
import struct
from collections import defaultdict
from dataclasses import dataclass, field

from core.har import header_map, mime, url_parts
from core.plugin import Plugin, register

GRPC_MIME_RE = re.compile(r"application/grpc-web(-text)?(\+proto)?", re.I)
PATH_RE = re.compile(r"^(?:.*/)?(?P<service>[A-Za-z_][\w.]*\.[A-Za-z_]\w*|[A-Za-z_]\w*)/(?P<method>[A-Za-z_]\w*)$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-.+/=]{20,}$")
MAX_DEPTH = 12


# ---------------------------------------------------------------- fio protobuf


class WireError(ValueError):
    pass


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        if i >= len(buf) or shift > 63:
            raise WireError("varint truncado")
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7


def parse_message(buf: bytes) -> list[tuple[int, int, object]]:
    """[(número, tipo_de_fio, valor_bruto)]; levanta WireError se não for protobuf válido."""
    out = []
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        num, wt = key >> 3, key & 7
        if num == 0 or num > 536_870_911:
            raise WireError("número de campo inválido")
        if wt == 0:
            v, i = _varint(buf, i)
        elif wt == 1:
            if i + 8 > len(buf):
                raise WireError("fixed64 truncado")
            v, i = buf[i:i + 8], i + 8
        elif wt == 2:
            n, i = _varint(buf, i)
            if i + n > len(buf):
                raise WireError("bloco truncado")
            v, i = buf[i:i + n], i + n
        elif wt == 5:
            if i + 4 > len(buf):
                raise WireError("fixed32 truncado")
            v, i = buf[i:i + 4], i + 4
        else:
            raise WireError(f"tipo de fio {wt} não suportado")  # 3/4 = grupos (proto2, obsoletos)
        out.append((num, wt, v))
    return out


def _printable(b: bytes) -> str | None:
    try:
        s = b.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not s:
        return s
    ok = sum(c.isprintable() or c in "\n\r\t" for c in s)
    return s if ok / len(s) > 0.95 else None


# ---------------------------------------------------------------- schema somado das amostras


@dataclass
class Field:
    number: int
    kinds: set = field(default_factory=set)          # varint, fixed64, fixed32, string, bytes, message
    repeated: bool = False
    examples: list = field(default_factory=list)
    message: "Shape | None" = None
    seen: int = 0

    def proto_type(self, name_for) -> tuple[str, str]:
        """(tipo .proto, comentário)."""
        k = self.kinds
        if "message" in k and self.message is not None and k <= {"message", "bytes"}:
            return name_for(self.message), ""
        if "string" in k and k <= {"string", "bytes"}:
            return "string", ""
        if k == {"string", "message"} or k == {"string", "message", "bytes"}:
            return "bytes", "às vezes texto, às vezes mensagem"
        if k == {"varint"}:
            vals = [v for v in self.examples if isinstance(v, int)]
            if vals and set(vals) <= {0, 1}:
                return "bool", "só 0/1 vistos; pode ser int ou enum"
            if any(v >= 1 << 63 for v in vals):
                return "uint64", ""
            return "int64", "varint: int32/int64/uint/enum não se distinguem no fio"
        if k == {"fixed64"}:
            return "double", "64 bits: pode ser fixed64/sfixed64"
        if k == {"fixed32"}:
            return "float", "32 bits: pode ser fixed32/sfixed32"
        if k == {"bytes"}:
            return "bytes", ""
        return "bytes", "tipos de fio misturados: " + ", ".join(sorted(k))


@dataclass
class Shape:
    fields: dict = field(default_factory=dict)       # número → Field
    samples: int = 0
    hint: str = ""                                   # nome sugerido (contexto)


def _example(kind: str, raw) -> object:
    if kind == "varint":
        return raw
    if kind == "fixed64":
        d = struct.unpack("<d", raw)[0]
        return round(d, 6) if abs(d) < 1e15 and d == d else struct.unpack("<q", raw)[0]
    if kind == "fixed32":
        f = struct.unpack("<f", raw)[0]
        return round(f, 4) if abs(f) < 1e9 and f == f else struct.unpack("<i", raw)[0]
    if kind == "string":
        s = raw.decode("utf-8")
        return "***" if TOKEN_RE.match(s) and any(c.isdigit() for c in s) else s[:60]
    if kind == "bytes":
        return f"<{len(raw)} bytes>"
    return None


def merge_into(shape: Shape, buf: bytes, depth: int = 0) -> None:
    shape.samples += 1
    counts = defaultdict(int)
    for num, wt, raw in parse_message(buf):
        f = shape.fields.setdefault(num, Field(num))
        counts[num] += 1
        f.seen += 1
        if wt == 0:
            kind = "varint"
        elif wt == 1:
            kind = "fixed64"
        elif wt == 5:
            kind = "fixed32"
        else:
            kind = classify_block(raw, depth)
        f.kinds.add(kind)
        if kind == "message":
            if f.message is None:
                f.message = Shape()
            merge_into(f.message, raw, depth + 1)
        elif len(f.examples) < 3:
            ex = _example(kind, raw)
            if ex not in f.examples:
                f.examples.append(ex)
    for num, c in counts.items():
        if c > 1:
            shape.fields[num].repeated = True


def classify_block(raw: bytes, depth: int) -> str:
    if not raw:
        return "string"
    text = _printable(raw)
    if depth < MAX_DEPTH:
        try:
            fields = parse_message(raw)
            # Texto curto às vezes também é protobuf válido por acaso ("hi" = campo 13, varint 105).
            # Desempate: texto legível com pelo menos 2 letras seguidas ganha de mensagem pequena...
            # Bloco que começa com byte de controle (tag protobuf, ex.: 0x0A) é mensagem: texto real
            # quase nunca começa assim.
            looks_text = text is not None and re.search(r"[A-Za-z]{2}", text) and len(fields) <= len(text) // 2
            if fields and (raw[0] < 0x20 or not looks_text):
                return "message"
        except WireError:
            pass
    return "string" if text is not None else "bytes"


# ---------------------------------------------------------------- frames gRPC-web


def body_bytes(entry: dict, side: str) -> bytes | None:
    if side == "response":
        c = entry["response"].get("content") or {}
        text = c.get("text")
        if text is None:
            return None
        raw = base64.b64decode(text) if c.get("encoding") == "base64" else text.encode("latin-1", "replace")
        ctype = c.get("mimeType") or ""
    else:
        pd = entry["request"].get("postData") or {}
        text = pd.get("text")
        if text is None:
            return None
        if pd.get("_encoding") == "base64" or pd.get("encoding") == "base64":
            raw = base64.b64decode(text)
        elif "\ufffd" in text:
            return None  # HAR estragou os bytes e não há .bodies.json: melhor não decodificar lixo
        else:
            raw = text.encode("latin-1", "replace")
        ctype = pd.get("mimeType") or ""
    if "grpc-web-text" in ctype.lower():
        try:
            raw = base64.b64decode(raw)
        except Exception:
            return None
    return raw


def frames(raw: bytes) -> list[tuple[int, bytes]]:
    out, i = [], 0
    while i + 5 <= len(raw):
        flag = raw[i]
        n = struct.unpack(">I", raw[i + 1:i + 5])[0]
        out.append((flag, raw[i + 5:i + 5 + n]))
        i += 5 + n
    return out


def trailers(payload: bytes) -> dict:
    out = {}
    for line in payload.decode("latin-1").split("\r\n"):
        k, _, v = line.partition(":")
        if k.strip():
            out[k.strip().lower()] = v.strip()
    return out


# ---------------------------------------------------------------- plugin


@dataclass
class Method:
    host: str
    service: str
    method: str
    count: int = 0
    request: Shape = field(default_factory=Shape)
    response: Shape = field(default_factory=Shape)
    statuses: dict = field(default_factory=lambda: defaultdict(int))
    undecoded: int = 0
    streaming: bool = False


def is_grpc_web(entry: dict) -> bool:
    ctype = (header_map(entry["request"].get("headers")).get("content-type")
             or mime(entry, "request") or mime(entry) or "")
    return bool(GRPC_MIME_RE.search(ctype))


@register
class GrpcWebPlugin(Plugin):
    name = "grpc-web"
    priority = 5
    json_only = False     # protobuf binário: passa por fora do filtro de JSON

    def __init__(self, **options):
        super().__init__(**options)
        self.methods: dict[tuple, Method] = {}

    def detect(self, entry: dict) -> bool:
        return is_grpc_web(entry)

    def ingest(self, entries: list[dict]) -> None:
        for e in entries:
            u = url_parts(e)
            m = PATH_RE.match(u.path)
            service, method = (m["service"], m["method"]) if m else ("Unknown", "Call")
            key = (u.hostname or "", service, method)
            meth = self.methods.setdefault(key, Method(*key))
            meth.count += 1
            for side, shape in (("request", meth.request), ("response", meth.response)):
                raw = body_bytes(e, side)
                if raw is None:
                    if side == "request" and (e["request"].get("postData") or {}).get("text"):
                        meth.undecoded += 1
                    continue
                data = [p for flag, p in frames(raw) if not flag & 0x80]
                if side == "response":
                    for flag, p in frames(raw):
                        if flag & 0x80:
                            meth.statuses[trailers(p).get("grpc-status", "?")] += 1
                    if len(data) > 1:
                        meth.streaming = True
                for payload in data:
                    try:
                        merge_into(shape, payload)
                    except WireError:
                        meth.undecoded += 1

    # .proto ---------------------------------------------------------------

    def to_proto(self, host: str) -> str:
        methods = [m for k, m in sorted(self.methods.items()) if k[0] == host]
        packages = {m.service.rsplit(".", 1)[0] for m in methods if "." in m.service}
        pkg = packages.pop() if len(packages) == 1 else None
        names: dict[int, str] = {}
        used: set[str] = set()
        blocks: list[str] = []

        def unique(base: str) -> str:
            n, i = base, 2
            while n in used:
                n, i = f"{base}{i}", i + 1
            used.add(n)
            return n

        def emit(shape: Shape, name: str) -> str:
            names[id(shape)] = name
            lines = [f"message {name} {{"]
            if not shape.fields:
                lines.append("  // vazia em todas as amostras")
            for num in sorted(shape.fields):
                f = shape.fields[num]
                if f.message is not None and id(f.message) not in names:
                    emit(f.message, unique(f"{name}Field{num}"))
                ptype, note = f.proto_type(lambda s: names[id(s)])
                rep = "repeated " if f.repeated else ""
                ex = ", ".join(repr(x) if isinstance(x, str) else str(x) for x in f.examples)
                comment = "; ".join(x for x in (f"ex: {ex}" if ex else "", note,
                                                f"em {f.seen}/{shape.samples} amostras"
                                                if not f.repeated and f.seen < shape.samples else "") if x)
                lines.append(f"  {rep}{ptype} field_{num} = {num};" + (f"  // {comment}" if comment else ""))
            lines.append("}")
            blocks.append("\n".join(lines))
            return name

        services: dict[str, list[str]] = defaultdict(list)
        for m in methods:
            req = emit(m.request, unique(f"{m.method}Request"))
            resp = emit(m.response, unique(f"{m.method}Response"))
            stream = "stream " if m.streaming else ""
            status = ", ".join(f"grpc-status {k}×{v}" for k, v in sorted(m.statuses.items()))
            note = f"  // visto {m.count}×" + (f"; {status}" if status else "") + \
                (f"; {m.undecoded} corpo(s) não decodificado(s)" if m.undecoded else "")
            services[m.service.rsplit(".", 1)[-1]].append(f"  rpc {m.method} ({req}) returns ({stream}{resp});{note}")

        head = [
            "// Reconstruído pelo apirev a partir de tráfego gRPC-web, sem o .proto original.",
            "// Nomes de campos e mensagens são inventados (field_<n>); números e tipos de fio são os vistos.",
            'syntax = "proto3";',
        ]
        if pkg:
            head.append(f"package {pkg};")
        svc = [f"service {s} {{\n" + "\n".join(rpcs) + "\n}" for s, rpcs in services.items()]
        return "\n".join(head) + "\n\n" + "\n\n".join(svc + blocks) + "\n"

    def emit(self, out_dir: str) -> list[str]:
        written = []
        hosts = sorted({k[0] for k in self.methods})
        if hosts:
            os.makedirs(out_dir, exist_ok=True)
        for host in hosts:
            path = os.path.join(out_dir, f"grpc-{host}.proto")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.to_proto(host))
            written.append(path)
        return written

    def summary(self) -> dict:
        return {"methods": [
            {"host": h, "service": s, "method": m.method, "count": m.count, "streaming": m.streaming,
             "request_fields": sorted(m.request.fields), "response_fields": sorted(m.response.fields),
             "statuses": dict(m.statuses)}
            for (h, s, _), m in sorted(self.methods.items())]}

    def report(self) -> list[dict]:
        return [{"host": h, "proto": self.to_proto(h),
                 "methods": [m for k, m in sorted(self.methods.items()) if k[0] == h]}
                for h in sorted({k[0] for k in self.methods})]
