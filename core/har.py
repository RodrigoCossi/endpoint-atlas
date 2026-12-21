"""Leitura de HAR, filtro de JSON e máscara de segredos.

Todo o resto do apirev lê o tráfego por aqui. Nada sai deste módulo com cookie ou token em claro
se passar por `mask_entry`.
"""
from __future__ import annotations

import base64
import copy
import json
import os
import re
from typing import Any
from urllib.parse import parse_qsl, urlparse

MASK = "***"

# Headers cujo valor nunca pode aparecer em nada gerado nem ir para o LLM.
SENSITIVE_HEADERS = {
    "cookie",
    "set-cookie",
    "authorization",
    "proxy-authorization",
    "csrf-token",
    "x-csrf-token",
    "x-xsrf-token",
    "xsrf-token",
    "x-api-key",
    "api-key",
    "x-auth-token",
    "x-access-token",
    "x-session-id",
    "x-amz-security-token",
}

# Nomes de campos/params/headers que parecem segredo (token, sessão, chave...).
SENSITIVE_NAME_RE = re.compile(
    r"(token|secret|pass(?:w|code|phrase)|session|sess_id|sid$|^sid|auth|api[-_]?key|apikey|csrf|xsrf|signature|"
    r"^sig$|bearer|cookie|credential|private[-_]?key|integrity|device[-_]?id|client[-_]?session)",
    re.I,
)


def is_sensitive_name(name: str) -> bool:
    n = name.lower()
    return n in SENSITIVE_HEADERS or bool(SENSITIVE_NAME_RE.search(n))


# ---------------------------------------------------------------- leitura


def load_entries(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)["log"]["entries"]


def _content_text(content: dict | None) -> str | None:
    if not content:
        return None
    text = content.get("text")
    if text is None:
        return None
    if content.get("encoding") == "base64":
        try:
            return base64.b64decode(text).decode("utf-8", errors="replace")
        except Exception:
            return None
    return text


def _try_json(text: str | None) -> Any:
    if not text:
        return None
    t = text.lstrip()
    if not t or t[0] not in "{[":
        return None
    try:
        return json.loads(t)
    except ValueError:
        return None


def mime(entry: dict, side: str = "response") -> str:
    if side == "response":
        return (entry["response"].get("content") or {}).get("mimeType", "") or ""
    return (entry["request"].get("postData") or {}).get("mimeType", "") or ""


def request_text(entry: dict) -> str | None:
    pd = entry["request"].get("postData") or {}
    return pd.get("text")


def request_json(entry: dict) -> Any:
    return _try_json(request_text(entry))


def response_json(entry: dict) -> Any:
    return _try_json(_content_text(entry["response"].get("content")))


def request_form(entry: dict) -> dict[str, str] | None:
    """Corpo application/x-www-form-urlencoded como dict (None se não for formulário)."""
    pd = entry["request"].get("postData") or {}
    if "x-www-form-urlencoded" not in (pd.get("mimeType") or "").lower():
        return None
    if pd.get("params"):
        return {p["name"]: p.get("value", "") for p in pd["params"]}
    return dict(parse_qsl(pd.get("text") or "", keep_blank_values=True))


def mask_header_value(name: str, value: str) -> str:
    """`Authorization: Bearer xyz` vira `Bearer ***`: o esquema documenta a autenticação, o token não."""
    if name.lower() in ("authorization", "proxy-authorization") and " " in value.strip():
        return value.strip().split(" ", 1)[0] + " " + MASK
    return MASK


def is_json_entry(entry: dict) -> bool:
    """Resposta JSON (pelo mimeType ou pelo conteúdo), ou requisição com corpo JSON."""
    m = mime(entry).lower()
    if "json" in m:
        return True
    if response_json(entry) is not None and "html" not in m and "javascript" not in m:
        return True
    return "json" in mime(entry, "request").lower()


def url_parts(entry: dict):
    return urlparse(entry["request"]["url"])


def query_params(entry: dict) -> list[tuple[str, str]]:
    qs = entry["request"].get("queryString")
    if qs is not None:
        return [(q["name"], q.get("value", "")) for q in qs]
    return parse_qsl(url_parts(entry).query, keep_blank_values=True)


def header_map(headers: list[dict]) -> dict[str, str]:
    """Headers como dict em minúsculas; HTTP/2 pseudo-headers (`:path`) ficam de fora."""
    out: dict[str, str] = {}
    for h in headers or []:
        name = h.get("name", "")
        if not name or name.startswith(":"):
            continue
        out[name.lower()] = h.get("value", "")
    return out


# ---------------------------------------------------------------- máscara


def mask_json(value: Any) -> Any:
    """Mascara recursivamente os valores cujas chaves parecem segredo."""
    if isinstance(value, dict):
        return {
            k: (MASK if is_sensitive_name(k) and not isinstance(v, (dict, list)) else mask_json(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [mask_json(v) for v in value]
    return value


def _mask_text_body(text: str | None) -> str | None:
    data = _try_json(text)
    if data is None:
        return text
    return json.dumps(mask_json(data), ensure_ascii=False)


def _mask_url(url: str) -> str:
    u = urlparse(url)
    if not u.query:
        return url
    pairs = parse_qsl(u.query, keep_blank_values=True)
    if not any(is_sensitive_name(k) for k, _ in pairs):
        return url
    from urllib.parse import urlencode

    q = urlencode([(k, MASK if is_sensitive_name(k) else v) for k, v in pairs])
    return u._replace(query=q).geturl()


def mask_entry(entry: dict) -> dict:
    """Cópia da entrada com cookies, tokens e similares trocados por `***`."""
    e = copy.deepcopy(entry)
    for side in ("request", "response"):
        part = e.get(side) or {}
        for h in part.get("headers") or []:
            if is_sensitive_name(h.get("name", "")):
                h["value"] = mask_header_value(h.get("name", ""), h.get("value", ""))
        for c in part.get("cookies") or []:
            c["value"] = MASK
    req = e["request"]
    req["url"] = _mask_url(req.get("url", ""))
    for q in req.get("queryString") or []:
        if is_sensitive_name(q.get("name", "")):
            q["value"] = MASK
    pd = req.get("postData")
    if pd:
        if "text" in pd:
            pd["text"] = _mask_text_body(pd["text"])
        for p in pd.get("params") or []:
            if is_sensitive_name(p.get("name", "")):
                p["value"] = MASK
        form = request_form(e)
        if form and "params" not in pd and any(is_sensitive_name(k) for k in form):
            from urllib.parse import urlencode
            pd["text"] = urlencode([(k, MASK if is_sensitive_name(k) else v) for k, v in form.items()])
    content = e["response"].get("content") or {}
    if content.get("text") is not None:
        text = _content_text(content)
        masked = _mask_text_body(text)
        if masked is not text:
            content["text"] = masked
            content.pop("encoding", None)
    return e


# Valores curtos demais dariam falsos positivos ("1", "true", "en") ao varrer o HAR inteiro.
MIN_SECRET_LEN = 8


def _json_secrets(value: Any, out: set[str]) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            if is_sensitive_name(k) and isinstance(v, (str, int)) and not isinstance(v, bool):
                out.add(str(v))
            else:
                _json_secrets(v, out)
    elif isinstance(value, list):
        for v in value:
            _json_secrets(v, out)


def collect_secrets(entries: list[dict]) -> set[str]:
    """Todo valor sensível visto em headers, cookies, query e campos JSON de qualquer entrada.

    Segunda camada da máscara: o mesmo valor costuma reaparecer onde o nome não denuncia
    (ex.: o X-Device-Id dentro de uma URL de anúncio numa resposta).
    """
    found: set[str] = set()
    for e in entries:
        for side in ("request", "response"):
            part = e.get(side) or {}
            for h in part.get("headers") or []:
                name, val = h.get("name", ""), h.get("value", "")
                if not is_sensitive_name(name):
                    continue
                found.add(val)
                if name.lower() == "cookie":
                    for piece in val.split(";"):
                        found.add(piece.partition("=")[2].strip())
                elif name.lower() == "set-cookie":
                    # Só o par nome=valor; Path/Domain/Expires são atributos, não segredo
                    # (varrer ".twitch.tv" quebraria todas as URLs).
                    for line in val.split("\n"):
                        found.add(line.split(";", 1)[0].partition("=")[2].strip())
                elif " " in val:  # "Bearer xyz", "OAuth xyz"
                    found.add(val.split(" ", 1)[1])
            for c in part.get("cookies") or []:
                found.add(c.get("value", ""))
        for k, v in query_params(e):
            if is_sensitive_name(k):
                found.add(v)
        _json_secrets(request_json(e), found)
        _json_secrets(response_json(e), found)
    return {s for s in found if _looks_secret(s)}


_HOST_RE = re.compile(r"^\.?[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")


def _looks_secret(s: str) -> bool:
    """Token/ID de verdade: comprido, com dígito, e não é domínio, URL nem caminho.

    Campos como `cookieDomain` ou `Authorization: OAuth undefined` dariam "segredos" como
    `assets.twitch.tv` e `undefined`, que apagariam metade do HAR.
    """
    if len(s) < MIN_SECRET_LEN or s == MASK:
        return False
    if not any(c.isdigit() for c in s):
        return False
    if _HOST_RE.match(s) or s.startswith(("http://", "https://", "/")):
        return False
    return True


def _secret_re(secrets: set[str]) -> re.Pattern:
    key = frozenset(secrets)
    if _SECRET_RE_CACHE.get("key") != key:
        alts = "|".join(re.escape(s) for s in sorted(secrets, key=len, reverse=True))
        _SECRET_RE_CACHE.update(key=key, re=re.compile(alts))
    return _SECRET_RE_CACHE["re"]


_SECRET_RE_CACHE: dict = {}


def scrub(entry: Any, secrets: set[str]) -> Any:
    """Troca cada ocorrência de um segredo conhecido por *** em qualquer texto da entrada.

    Percorre a estrutura e troca dentro das strings já decodificadas. (A versão antiga trocava no
    texto JSON serializado e quebrava o JSON quando o segredo vinha logo depois de uma barra
    invertida, como em `\\u0026<segredo>` — visto numa gravação real do Twitch.)
    """
    if not secrets:
        return entry
    rx = _secret_re(secrets)

    def walk(v):
        if isinstance(v, str):
            return rx.sub(MASK, v) if rx.search(v) else v
        if isinstance(v, dict):
            return {walk(k) if isinstance(k, str) else k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return v
    return walk(entry)


def load_masked(path: str | list[str]) -> list[dict]:
    """Um ou vários HARs, mascarados. Os segredos são juntados de todos os arquivos antes da varredura,
    então um token visto num HAR também é apagado onde reaparecer em outro."""
    return load_capture(path)[0]


# ---------------------------------------------------------------- WebSocket (arquivo <har>.ws.json)


def _nested_json(text: str) -> Any:
    """JSON dentro de string JSON (ex.: PubSub manda `"message": "{\"x\": 1}"`)."""
    if isinstance(text, str) and text[:1] in "{[":
        try:
            return json.loads(text)
        except ValueError:
            return None
    return None


def mask_json_deep(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: (MASK if is_sensitive_name(k) and not isinstance(v, (dict, list)) else mask_json_deep(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [mask_json_deep(v) for v in value]
    inner = _nested_json(value)
    if inner is not None:
        return json.dumps(mask_json_deep(inner), ensure_ascii=False)
    return value


def _json_secrets_deep(value: Any, out: set[str]) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            if is_sensitive_name(k) and isinstance(v, (str, int)) and not isinstance(v, bool):
                out.add(str(v))
            else:
                _json_secrets_deep(v, out)
    elif isinstance(value, list):
        for v in value:
            _json_secrets_deep(v, out)
    else:
        inner = _nested_json(value)
        if inner is not None:
            _json_secrets_deep(inner, out)


def load_sockets(har_path: str) -> list[dict]:
    path = har_path + ".ws.json"
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("sockets") or []


def sockets_from_entries(entries: list[dict]) -> list[dict]:
    """WebSocket no formato do Chrome (DevTools "Save all as HAR" e a extensão apirev recorder):
    entrada com `_webSocketMessages: [{type: send|receive, time, opcode, data}]`.

    Os frames saem da entrada (que fica sem eles) e viram conexões no mesmo formato do <har>.ws.json.
    """
    out = []
    for e in entries:
        msgs = e.pop("_webSocketMessages", None)
        if msgs is None:
            continue
        t0 = msgs[0]["time"] if msgs else 0
        frames = []
        for m in msgs:
            fr = {"dir": "sent" if m.get("type") == "send" else "received",
                  "t": round(float(m.get("time", t0)) - float(t0), 3)}
            data = m.get("data") or ""
            if m.get("opcode") == 2:
                fr["binary"], fr["size"] = data, len(data) * 3 // 4
            else:
                fr["text"], fr["size"] = data, len(data)
            frames.append(fr)
        out.append({"url": e["request"]["url"], "frames": frames, "dropped": 0})
    return out


def ws_secrets(sockets: list[dict]) -> set[str]:
    found: set[str] = set()
    for sock in sockets:
        for k, v in parse_qsl(urlparse(sock.get("url", "")).query, keep_blank_values=True):
            if is_sensitive_name(k):
                found.add(v)
        for fr in sock.get("frames") or []:
            data = _try_json(fr.get("text"))
            if data is not None:
                _json_secrets_deep(data, found)
    return {s for s in found if _looks_secret(s)}


def _scrub_text(text: str, secrets: set[str]) -> str:
    for s in sorted(secrets, key=len, reverse=True):
        if s in text:
            text = text.replace(s, MASK)
        enc = json.dumps(s, ensure_ascii=False)[1:-1]
        if enc != s and enc in text:
            text = text.replace(enc, MASK)
    return text


# Protocolos de texto (IRC, STOMP...): `PASS oauth:abc`, `AUTH x`, linhas `passcode:x`.
_TEXT_CRED_RES = [
    (re.compile(r"(?im)^((?:@\S+\s+)?(?::\S+\s+)?(?:PASS|AUTH|AUTHENTICATE|LOGIN)\s+)(\S.*?)(\r?)$"), r"\1***\3"),
    (re.compile(r"(?i)\b(oauth:)[A-Za-z0-9_\-]+"), r"\1***"),
]


def _mask_text_protocol(text: str) -> str:
    for rx, rep in _TEXT_CRED_RES:
        text = rx.sub(rep, text)

    def line(m):
        return f"{m.group(1)}:{MASK}" if is_sensitive_name(m.group(1)) else m.group(0)
    return re.sub(r"(?m)^([A-Za-z][\w-]*):(?!//)[^\r\n]*", line, text)


def mask_socket(sock: dict, secrets: set[str]) -> dict:
    out = {**sock, "url": _scrub_text(_mask_url(sock.get("url", "")), secrets), "frames": []}
    for fr in sock.get("frames") or []:
        fr = dict(fr)
        if "text" in fr:
            data = _try_json(fr["text"])
            text = _mask_text_protocol(fr["text"]) if data is None else \
                json.dumps(mask_json_deep(data), ensure_ascii=False)
            fr["text"] = _scrub_text(text, secrets)
        out["frames"].append(fr)
    return out


def restore_binary_bodies(entries: list[dict], har_path: str) -> list[dict]:
    """Recoloca os bytes reais dos corpos binários (arquivo <har>.bodies.json, gravado na captura).

    Casa por método + URL, na ordem em que apareceram. O corpo volta em base64 com `_encoding`.
    """
    path = har_path + ".bodies.json"
    if not os.path.exists(path):
        return entries
    with open(path, encoding="utf-8") as f:
        queue: dict[tuple, list] = {}
        for b in json.load(f).get("bodies") or []:
            queue.setdefault((b["method"], b["url"]), []).append(b["body"])
    for e in entries:
        req = e["request"]
        q = queue.get((req.get("method"), req.get("url")))
        if q and req.get("postData") is not None:
            req["postData"]["text"] = q.pop(0)
            req["postData"]["_encoding"] = "base64"
    return entries


def load_capture(path: str | list[str]) -> tuple[list[dict], list[dict]]:
    """HARs + frames de WebSocket gravados ao lado, tudo mascarado com o mesmo conjunto de segredos."""
    paths = [path] if isinstance(path, str) else list(path)
    raw = [e for p in paths for e in restore_binary_bodies(load_entries(p), p)]
    sockets = [s for p in paths for s in load_sockets(p)] + sockets_from_entries(raw)
    secrets = collect_secrets(raw) | ws_secrets(sockets)
    return [scrub(mask_entry(e), secrets) for e in raw], [mask_socket(s, secrets) for s in sockets]
